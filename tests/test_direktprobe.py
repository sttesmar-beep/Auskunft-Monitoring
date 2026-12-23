"""Machbarkeitsprobe „direkte Abfrage“ (probe.py, `rmv-monitor direktprobe`, Collector(keep_request=True)).

Gegenproben: echte RMV-Antwort vom 16.12.2026, abgelehnte und fehlerhafte Antworten, keine Antwort, Echtzeit
nur auf einer Seite; nie mehr als eine direkte Anfrage; Kennungen und Cookies nie im Protokoll; nur https.
"""

from __future__ import annotations

import argparse
import json
import logging
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, ClassVar

import pytest
from playwright.sync_api import BrowserContext

from rmv_monitor import cli, config, probe
from rmv_monitor.collector import BoardRequest, Collector
from rmv_monitor.config import Config, Stop
from rmv_monitor.db import RunResult
from tests.helpers import DATA_DIR, TZ

SECRET_AID = "aid-Geheim-4711"
SECRET_COOKIE = "sitzung-Geheim-0815"
ECHT = (DATA_DIR / "stationboard_echt.json").read_text(encoding="utf-8")
STOP_ID = "936433"
BODY = json.dumps(
    {
        "ver": "1.59",
        "lang": "deu",
        "auth": {"type": "AID", "aid": SECRET_AID},
        "client": {"id": "RMV", "type": "WEB", "name": "webapp"},
        "svcReqL": [{"meth": "StationBoard", "req": {"stbLoc": {"lid": f"A=1@L={STOP_ID}@"}}}],
    }
)


def _req(response: str | None = ECHT, url: str = "https://www.rmv.de/auskunft/gate?rnd=1766") -> BoardRequest:
    return BoardRequest(
        url=url,
        body=BODY,
        headers={
            "content-type": "application/json",
            "user-agent": "Mozilla/5.0 HeadlessChrome",
            "origin": "https://www.rmv.de",
            "host": "www.rmv.de",
            "content-length": "123",
            "accept-encoding": "gzip, br",
            "cookie": f"s={SECRET_COOKIE}",
            ":method": "POST",
        },
        cookies={"s": SECRET_COOKIE, "consent": "nur-erforderlich"},
        response=response,
    )


class Sender:
    """Nachgestellter Server: zählt Aufrufe, merkt sich die Anfrage."""

    def __init__(self, status: int = 200, text: str = ECHT, fail: Exception | None = None) -> None:
        self.status, self.text, self.fail = status, text, fail
        self.calls: list[tuple[str, bytes, dict[str, str], float]] = []

    def __call__(self, url: str, body: bytes, headers: dict[str, str], timeout: float) -> tuple[int, str]:
        self.calls.append((url, body, headers, timeout))
        if self.fail:
            raise self.fail
        return self.status, self.text


def _mutate(fn: Callable[[dict[str, Any]], None]) -> str:
    data = json.loads(ECHT)
    fn(data)
    return json.dumps(data)


def _journeys(data: dict[str, Any]) -> list[dict[str, Any]]:
    for svc in data["svcResL"]:
        if svc.get("meth") == "StationBoard":
            return list(svc["res"]["jnyL"])
    raise AssertionError("keine Tafel in den Testdaten")


def test_same_board_is_feasible() -> None:
    send = Sender()
    res = probe.run_probe(_req(), STOP_ID, TZ, send=send)
    assert res.ok and "dieselbe Tafel" in res.verdict, res.lines
    assert len(send.calls) == 1  # genau eine direkte Anfrage
    url, body, headers, timeout = send.calls[0]
    assert headers == probe.replay_headers(_req())  # Browser-Kopfzeilen samt Cookies
    assert url == _req().url and json.loads(body) == json.loads(BODY) and timeout == probe.TIMEOUT_S
    n = len(probe.departures(ECHT, STOP_ID, TZ))
    assert n > 5 and any(f"Browser {n}, direkt {n}, gemeinsam {n}" in line for line in res.lines)


def test_rt_only_in_browser_is_a_difference() -> None:
    def drop_rt(data: dict[str, Any]) -> None:
        for j in _journeys(data):
            if j["stbStop"].get("dTimeR"):
                del j["stbStop"]["dTimeR"]
                return
        raise AssertionError("keine Fahrt mit Prognose in den Testdaten")

    res = probe.run_probe(_req(), STOP_ID, TZ, send=Sender(text=_mutate(drop_rt)))
    assert not res.ok and "andere Tafel" in res.verdict
    assert any("Echtzeit nur auf einer Seite 1" in line for line in res.lines), res.lines


def test_changed_forecast_alone_is_still_the_same_board() -> None:
    """Zwischen Browser und direktem Abruf vergehen Sekunden: eine neue Prognose ist kein Unterschied."""

    def shift(data: dict[str, Any]) -> None:
        for j in _journeys(data):
            t = j["stbStop"].get("dTimeR")
            if t:
                j["stbStop"]["dTimeR"] = t[:-4] + ("59" if t[-4:-2] != "59" else "58") + t[-2:]
                return

    res = probe.run_probe(_req(), STOP_ID, TZ, send=Sender(text=_mutate(shift)))
    assert res.ok, res.lines
    assert any("Prognose verschieden 1" in line for line in res.lines)


def test_missing_trip_is_a_difference() -> None:
    def drop(data: dict[str, Any]) -> None:
        for svc in data["svcResL"]:
            if svc.get("meth") == "StationBoard":
                svc["res"]["jnyL"] = svc["res"]["jnyL"][1:]

    res = probe.run_probe(_req(), STOP_ID, TZ, send=Sender(text=_mutate(drop)))
    assert not res.ok and "andere Tafel" in res.verdict


@pytest.mark.parametrize(
    ("sender", "verdict"),
    [
        (Sender(status=403, text="<html>Forbidden</html>"), "abgelehnt (HTTP 403)"),
        (Sender(text='{"err": "AUTH", "errTxt": "no auth"}'), "ohne Tafel (AUTH)"),
        (
            Sender(text='{"err": "OK", "svcResL": [{"meth": "StationBoard", "err": "CGI_READ_FAILED"}]}'),
            "ohne Tafel (StationBoard: CGI_READ_FAILED)",
        ),
        (Sender(text=""), "ohne Tafel (keine JSON-Antwort)"),
        (Sender(fail=TimeoutError("timed out")), "nicht möglich (keine Antwort)"),
    ],
)
def test_rejections_are_reported(sender: Sender, verdict: str) -> None:
    res = probe.run_probe(_req(), STOP_ID, TZ, send=sender)
    assert not res.ok and verdict in res.verdict, (res.verdict, res.lines)
    assert len(sender.calls) == 1  # auch bei Fehler kein zweiter Versuch


def test_no_secret_values_in_output() -> None:
    res = probe.run_probe(_req(), STOP_ID, TZ, send=Sender())
    text = "\n".join([res.verdict, *res.lines])
    assert SECRET_AID not in text and SECRET_COOKIE not in text
    assert "Kennung (auth): Felder aid, type, Typ AID" in text
    assert "Parameter in der Adresse: rnd" in text and "1766" not in text
    assert "Cookies: consent, s" in text
    assert "Felder der Anfrage: auth, client, lang, svcReqL, ver" in text


def test_replay_headers() -> None:
    h = probe.replay_headers(_req())
    assert set(h) == {"content-type", "user-agent", "origin", "Cookie"}
    assert h["Cookie"] == f"consent=nur-erforderlich; s={SECRET_COOKIE}"
    assert "Cookie" not in probe.replay_headers(_req(), with_cookies=False)


def test_only_https() -> None:
    with pytest.raises(ValueError, match="nur https"):
        probe.https_post("http://www.rmv.de/auskunft/gate", b"{}", {}, 1)
    with pytest.raises(ValueError, match="nur https"):
        probe.https_post("file:///etc/passwd", b"{}", {}, 1)


def test_browser_without_board_response() -> None:
    res = probe.run_probe(_req(response=None), STOP_ID, TZ, send=Sender())
    assert any(line.startswith("Browser: 0 Abfahrten") for line in res.lines)
    assert not res.ok  # nichts zu vergleichen


# --- Befehl `rmv-monitor direktprobe` ---


class FakeCollector:
    request: BoardRequest | None = None
    stops: ClassVar[list[Stop]] = []

    def __init__(self, cfg: Config, keep_request: bool = False) -> None:
        assert keep_request
        self.last_request: BoardRequest | None = None

    def __enter__(self) -> FakeCollector:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def collect(self, stop: Stop) -> RunResult:
        FakeCollector.stops.append(stop)
        self.last_request = FakeCollector.request
        return RunResult(stop.id, datetime(2026, 12, 23, 10, tzinfo=TZ), True, "net", [])


def _cmd(monkeypatch: pytest.MonkeyPatch, sender: Sender, stop: str | None = None) -> int:
    monkeypatch.setattr(probe, "https_post", sender)
    FakeCollector.stops = []
    return cli.cmd_direktprobe(argparse.Namespace(haltestelle=stop), collector_factory=FakeCollector)


def test_command_feasible_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    FakeCollector.request = _req()
    db_file = config.db_path()
    before = db_file.stat().st_mtime_ns if db_file.exists() else None
    caplog.set_level(logging.INFO)
    sender = Sender()
    assert _cmd(monkeypatch, sender) == 0
    assert len(sender.calls) == 1
    text = caplog.text
    assert "Ergebnis: direkte Abfrage liefert dieselbe Tafel" in text
    assert SECRET_AID not in text and SECRET_COOKIE not in text
    assert (db_file.stat().st_mtime_ns if db_file.exists() else None) == before  # nichts gespeichert


def test_command_rejected_and_no_request(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    FakeCollector.request = _req()
    assert _cmd(monkeypatch, Sender(status=403)) == 1
    assert "abgelehnt (HTTP 403)" in caplog.text
    FakeCollector.request = None
    sender = Sender()
    assert _cmd(monkeypatch, sender) == 1
    assert sender.calls == [] and "keine StationBoard-Anfrage" in caplog.text


def test_command_browser_does_not_start(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    class Broken(FakeCollector):
        def __enter__(self) -> FakeCollector:
            raise RuntimeError("Executable doesn't exist at /ms-playwright/chromium\n╔═══ lang ═══╗")

    sender = Sender()
    monkeypatch.setattr(probe, "https_post", sender)
    code = cli.cmd_direktprobe(argparse.Namespace(haltestelle=None), collector_factory=Broken)
    assert code == 1 and sender.calls == []
    assert "Browser nicht gestartet (RuntimeError: Executable doesn't exist" in caplog.text
    assert "lang" not in caplog.text  # nur die erste Zeile


def test_command_picks_stop(monkeypatch: pytest.MonkeyPatch, cfg: Config) -> None:
    FakeCollector.request = _req()
    stops = [s for s in cfg.stops if s.id]
    if not stops:
        pytest.skip("Testkonfiguration ohne Haltestelle mit ID")
    assert _cmd(monkeypatch, Sender(), stops[-1].name.upper()) == 0
    assert FakeCollector.stops == [stops[-1]]
    assert _cmd(monkeypatch, Sender(), "gibt es nicht") == 2


def test_probe_stop_selection() -> None:
    cfg = Config(stops=(Stop("", "Neu"), Stop("1", "Gießen Bahnhof"), Stop("2", "Wetzlar 'Ö'")))
    assert cli.probe_stop(cfg, None) == Stop("1", "Gießen Bahnhof")
    assert cli.probe_stop(cfg, "2") == Stop("2", "Wetzlar 'Ö'")
    assert cli.probe_stop(cfg, " gießen bahnhof ") == Stop("1", "Gießen Bahnhof")
    assert cli.probe_stop(cfg, "Neu") is None  # ohne HAFAS-ID nicht prüfbar
    assert cli.probe_stop(Config(stops=()), None) is None


# --- Collector hebt die echte Anfrage auf (nachgestellte Seite im Browser) ---


def test_collector_keeps_board_request(cfg: Config) -> None:
    from dataclasses import replace

    from tests.test_collector_browser import SEARCH_HTML, _hook

    fast = replace(
        cfg,
        collector=replace(cfg.collector, settle_s=0.2, page_timeout_s=8, consent_wait_s=3, direct_wait_s=1),
    )
    body = (DATA_DIR / "stationboard.json").read_text(encoding="utf-8")
    inner = _hook(200, body, html=SEARCH_HTML)

    def hook(ctx: BrowserContext) -> None:
        inner(ctx)
        ctx.add_cookies([{"name": "s", "value": SECRET_COOKIE, "url": "https://www.rmv.de"}])

    clock = lambda: datetime(2026, 12, 16, 10, 20, tzinfo=TZ)  # noqa: E731
    try:
        with Collector(fast, context_hook=hook, clock=clock, keep_request=True) as c:
            res = c.collect(Stop("936433", "Gießen Bahnhof"))
            req = c.last_request
        with Collector(fast, context_hook=hook, clock=clock) as c:
            c.collect(Stop("936433", "Gießen Bahnhof"))
            assert c.last_request is None  # im Messbetrieb wird nichts aufgehoben
    except Exception as exc:  # pragma: no cover - nur ohne Browser
        if "Executable doesn't exist" in str(exc):
            pytest.skip("Chromium für Playwright nicht installiert")
        raise
    assert res.ok and req is not None
    assert "/auskunft/gate?rnd=" in req.url
    assert json.loads(req.body)["svcReqL"][0]["meth"] == "StationBoard"
    assert req.cookies.get("s") == SECRET_COOKIE
    assert json.loads(req.response or "") == json.loads(body)
    assert req.headers.get("content-type", "").startswith("text/plain")  # wie fetch() ohne Angabe
