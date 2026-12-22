"""Dashboard: automatisch aktualisieren (nur Ansichtsseiten) und Monitor-Adresse …?monitor=1."""

import os
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from rmv_monitor import dashboard, db
from rmv_monitor.config import Config
from rmv_monitor.db import RunResult
from tests.helpers import TZ, dep, go
from tests.test_dashboard import _app


@pytest.mark.parametrize(
    ("choice", "monitor", "expected"),
    [
        (None, False, 120),
        ("1 min", False, 60),
        ("5 min", True, 300),
        ("aus", False, 0),
        ("aus", True, 120),  # Monitor-Betrieb: nie aus
        ("unbekannt", False, 120),
    ],
)
def test_refresh_seconds(choice: str | None, monitor: bool, expected: int) -> None:
    assert dashboard.refresh_seconds(choice, monitor) == expected


def _stand(at: object) -> list[str]:
    return [c.value for c in at.caption if c.value.startswith("Stand ")]  # type: ignore[attr-defined]


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
@pytest.mark.parametrize("page", ["uebersicht", "betreiber-wabe", "itcs"])
def test_view_pages_refresh_by_default(page: str) -> None:
    at = _app(page)
    assert not at.exception, at.exception
    assert len(_stand(at)) == 1 and _stand(at)[0].endswith("aktualisiert alle 2 min")
    assert at.sidebar.selectbox(key="refresh").value == "2 min"


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
@pytest.mark.parametrize("page", ["haltestellen", "betreiber", "alarme"])
def test_management_pages_never_refresh(page: str) -> None:
    """Verwaltungsseiten: halb ausgefüllte Eingaben dürfen nicht verloren gehen."""
    at = _app(page)
    assert not at.exception, at.exception
    assert _stand(at) == [] and not any(s.key == "refresh" for s in at.sidebar.selectbox)


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_refresh_off_kept_across_pages_but_not_in_monitor_mode() -> None:
    at = _app()
    at.sidebar.selectbox(key="refresh").set_value("aus").run()
    assert _stand(at) and "aktualisiert" not in _stand(at)[0]
    go(at, "ITCS")
    assert not at.exception, at.exception
    assert at.sidebar.selectbox(key="refresh").value == "aus" and "aktualisiert" not in _stand(at)[0]
    at.query_params["monitor"] = "1"
    at.run()
    assert _stand(at)[0].endswith("aktualisiert alle 2 min")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _save(conn: sqlite3.Connection, stop_id: str) -> None:
    now = datetime.now(TZ)
    rows = [dep(now + timedelta(minutes=5 + i), stop_id=stop_id, trip=f"{stop_id}-{i}") for i in range(3)]
    # vor 11 min gemessen: liegt immer vor dem 10-min-Stand der Seite (cache.stand), kommt aber erst nach dem
    # Seitenaufruf in die Datenbank – die Seite muss sie beim nächsten Selbst-Aktualisieren zeigen
    db.save_run(conn, RunResult(stop_id, now - timedelta(minutes=11), True, "net", rows))


def test_page_refreshes_itself_in_browser(tmp_path: Path, cfg: Config, conn: sqlite3.Connection) -> None:
    """Im echten Browser mit echtem Server: neue Messdaten erscheinen ohne Klick, Filter bleiben, im
    Monitor-Betrieb ist die Seitenleiste eingeklappt. Abstand für den Test auf 3 s verkürzt."""
    sync_api = pytest.importorskip("playwright.sync_api")
    app = Path(__file__).parent / "daten" / "dashboard_schnell.py"
    port = _free_port()
    env = {k: v for k, v in os.environ.items() if k not in ("HTTPS_PROXY", "HTTP_PROXY")}
    server = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "streamlit",
            "run",
            str(app),
            f"--server.port={port}",
            "--server.address=127.0.0.1",
            "--server.headless=true",
            "--server.fileWatcherType=none",
            "--browser.gatherUsageStats=false",
        ],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        for _ in range(120):
            try:
                with urllib.request.urlopen(f"{base}/_stcore/health", timeout=1) as r:
                    if r.status == 200:
                        break
            except OSError:
                time.sleep(0.25)
        else:
            pytest.fail("Streamlit startet nicht")
        with sync_api.sync_playwright() as p:
            try:
                browser = p.chromium.launch()
            except Exception as exc:  # pragma: no cover - nur ohne Browser
                if "Executable doesn't exist" in str(exc):
                    pytest.skip("Chromium für Playwright nicht installiert")
                raise
            page = browser.new_page()
            page.goto(f"{base}/?seite=uebersicht")
            page.get_by_text("Daten aus 0 Haltestellen").wait_for(timeout=60000)
            page.locator("[data-testid=stSidebar] label").filter(has_text="Auswahl").first.click()
            page.get_by_text("Abgefragte Haltestellen").wait_for(timeout=20000)
            _save(conn, cfg.stops[0].id)  # neue Messung, ohne dass jemand klickt
            page.get_by_text("Daten aus 1 Haltestellen").wait_for(timeout=20000)
            assert page.get_by_text("Abgefragte Haltestellen").is_visible()  # Filter blieb
            assert page.locator("[data-testid=stException]").count() == 0

            page.goto(f"{base}/?seite=betreiber-wabe&monitor=1")
            page.get_by_text("Echtzeit je Betreiber").wait_for(timeout=60000)
            assert page.locator("[data-testid=stSidebar]").get_attribute("data-collapsed") == "true"
            assert "monitor=1" in page.url and "seite=betreiber-wabe" in page.url
            browser.close()
    finally:
        server.terminate()
        server.wait(timeout=20)
