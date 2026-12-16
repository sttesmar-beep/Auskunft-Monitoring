"""Abfahrtstafeln der RMV-Web-App mit Headless Chromium abrufen.

Weg 1 (bevorzugt): JSON-Antworten des HAFAS-Servers (mgate, StationBoard) mitschneiden.
Weg 2 (Fallback):  sichtbaren Text der Tafel auswerten.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from playwright.sync_api import Browser, BrowserContext, Page, Playwright, Response, sync_playwright

from rmv_monitor.config import Config, Stop
from rmv_monitor.db import RunResult
from rmv_monitor.dom import parse_board_text
from rmv_monitor.hafas import find_station_boards, parse_payloads
from rmv_monitor.models import dedupe

log = logging.getLogger(__name__)

# Reihenfolge = Vorrang. RMV-Auskunft (HAFAS Lyra): „Auswahl bestätigen“ ohne angehakte Zusatzkategorien
# = nur unbedingt erforderliche Cookies, keine Webanalyse. Die übrigen Beschriftungen sind Rückfälle.
CONSENT_BUTTONS = (
    "Auswahl bestätigen",
    "Alle bestätigen",
    "Alle akzeptieren",
    "Akzeptieren",
    "Zustimmen",
    "Einverstanden",
    "Alle Cookies akzeptieren",
)


@dataclass
class _Capture:
    responses: list[Response] = field(default_factory=list)
    requests: list[str] = field(default_factory=list)  # für den Debug-Modus: alle Datenabrufe

    def on_response(self, response: Response) -> None:
        kind = response.request.resource_type
        if kind in ("document", "xhr", "fetch", "script"):
            self.requests.append(f"{response.status} {kind:8} {response.request.method:4} {response.url}")
        if "mgate" in response.url and kind in ("xhr", "fetch"):
            self.responses.append(response)

    def payloads(self) -> list[Any]:
        out: list[Any] = []
        for r in self.responses:
            try:
                out.append(json.loads(r.text()))
            except Exception as exc:  # Antwort nicht (mehr) lesbar oder kein JSON
                log.debug("mgate-Antwort nicht auswertbar (%s): %s", r.url, exc)
        return out


def _click_consent(page: Page) -> str | None:
    """Sichtbaren Einwilligungsknopf (nach Vorrang) klicken; liefert die Beschriftung oder None."""
    for label in CONSENT_BUTTONS:
        btn = page.get_by_role("button", name=label, exact=True)
        try:
            if btn.count() and btn.first.is_visible():
                btn.first.click(timeout=2000)
                return label
        except Exception as exc:
            log.debug("Einwilligungsknopf %r nicht klickbar: %s", label, exc)
    return None


def _handle_consent(page: Page, capture: _Capture, wait_s: float) -> str | None:
    """Auf den (verzögert erscheinenden) Cookie-Dialog warten und ihn bestätigen.

    Kommt vorher schon eine mgate-Antwort, gibt es keinen blockierenden Dialog.
    """
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        label = _click_consent(page)
        if label:
            log.info("Cookie-Dialog bestätigt: %s", label)
            return label
        if capture.responses:
            return None
        page.wait_for_timeout(200)
    return None


def _wait_for_board(page: Page, capture: _Capture, timeout_s: float) -> None:
    """Warten, bis die Tafel Daten geladen hat (mgate-Antwort), dann bis Ruhe im Netz."""
    deadline = time.monotonic() + timeout_s
    while not capture.responses and time.monotonic() < deadline:
        page.wait_for_timeout(250)
    if not capture.responses:
        log.debug("keine mgate-Antwort innerhalb von %.0f s", timeout_s)
    try:
        page.wait_for_load_state("networkidle", timeout=10_000)
    except Exception:
        log.debug("networkidle nicht erreicht, werte trotzdem aus")


class Collector:
    def __init__(
        self,
        cfg: Config,
        debug_dir: Path | None = None,
        context_hook: Callable[[BrowserContext], None] | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.cfg = cfg
        self.debug_dir = debug_dir
        self.context_hook = context_hook  # Tests: Netzwerk umleiten
        self.clock = clock or (lambda: datetime.now(cfg.tz))
        self._pw: Playwright | None = None
        self._browser: Browser | None = None

    def __enter__(self) -> Collector:
        self._pw = sync_playwright().start()
        try:
            self._browser = self._pw.chromium.launch(args=["--disable-dev-shm-usage"])
        except Exception:
            self._pw.stop()  # sonst blockiert der halb gestartete Playwright jeden weiteren Versuch
            self._pw = None
            raise
        return self

    def __exit__(self, *exc: object) -> None:
        if self._browser:
            self._browser.close()
        if self._pw:
            self._pw.stop()

    def collect(self, stop: Stop) -> RunResult:
        assert self._browser is not None, "Collector nur mit 'with' benutzen"
        started = time.monotonic()
        run_ts = self.clock()
        url = self.cfg.collector.board_url.format(stop_id=stop.id)
        timeout_ms = self.cfg.collector.page_timeout_s * 1000
        context = self._browser.new_context(locale="de-DE", timezone_id=self.cfg.timezone)
        if self.context_hook:
            self.context_hook(context)
        capture = _Capture()
        page = context.new_page()
        page.on("response", capture.on_response)
        try:
            resp = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
            if resp is not None and resp.status >= 400:
                raise RuntimeError(f"HTTP {resp.status} beim Laden der Seite")
            if _handle_consent(page, capture, self.cfg.collector.consent_wait_s):
                # Die Tafel aus der URL lädt erst nach gespeicherter Einwilligung -> neu laden
                capture.responses.clear()
                page.reload(wait_until="domcontentloaded", timeout=timeout_ms)
                if _click_consent(page):  # Dialog trotz Einwilligung erneut? Dann nochmals bestätigen
                    log.warning("Cookie-Dialog erschien nach dem Neuladen erneut")
            _wait_for_board(page, capture, self.cfg.collector.page_timeout_s)
            page.wait_for_timeout(self.cfg.collector.settle_s * 1000)

            payloads = capture.payloads()
            departures = parse_payloads(payloads, stop.id, self.cfg.tz)
            source = "net"
            text = ""
            if not departures:
                text = page.inner_text("body", timeout=timeout_ms)
                departures = parse_board_text(text, stop.id, run_ts, self.cfg.tz, default_from=stop.name)
                source = "dom"
            departures = dedupe(departures)
            if self.debug_dir:
                self._write_debug(stop, run_ts, page, payloads, text, capture.requests)
            n_boards = sum(len(find_station_boards(p)) for p in payloads)
            log.info(
                "%s (%s): %d Abfahrten, Quelle %s, %d StationBoard-Antworten",
                stop.name,
                stop.id,
                len(departures),
                source,
                n_boards,
            )
            ok = bool(departures)
            error = None if ok else "keine Abfahrten erkannt"
            return RunResult(
                stop.id, run_ts, ok, source if ok else None, departures, error, time.monotonic() - started
            )
        except Exception as exc:
            log.warning("%s (%s): Abruf fehlgeschlagen: %s", stop.name, stop.id, exc)
            if self.debug_dir:
                try:
                    self._write_debug(stop, run_ts, page, capture.payloads(), "", capture.requests)
                except Exception:
                    log.debug("Debug-Ausgabe nach Fehler nicht möglich", exc_info=True)
            first_line = (str(exc).strip().splitlines() or [type(exc).__name__])[0]
            return RunResult(stop.id, run_ts, False, None, [], first_line[:500], time.monotonic() - started)
        finally:
            context.close()

    def _write_debug(
        self,
        stop: Stop,
        run_ts: datetime,
        page: Page,
        payloads: list[Any],
        text: str,
        requests: list[str],
    ) -> None:
        assert self.debug_dir is not None
        self.debug_dir.mkdir(parents=True, exist_ok=True)
        base = self.debug_dir / f"{stop.id}_{run_ts:%Y%m%d_%H%M%S}"
        Path(f"{base}_net.json").write_text(
            json.dumps(payloads, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        Path(f"{base}_requests.txt").write_text("\n".join(requests) + "\n", encoding="utf-8")
        Path(f"{base}_dom.txt").write_text(text or page.inner_text("body"), encoding="utf-8")
        Path(f"{base}_dom.html").write_text(page.content(), encoding="utf-8")
        page.screenshot(path=f"{base}.png", full_page=True)
        log.info("Debug-Dateien geschrieben: %s_*", base)
