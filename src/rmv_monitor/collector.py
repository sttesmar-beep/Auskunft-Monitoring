"""Abfahrtstafeln der RMV-Web-App mit Headless Chromium abrufen.

Weg 1 (bevorzugt): JSON-Antworten des HAFAS-Servers mitschneiden. Die RMV-Auskunft (HAFAS Lyra)
                   fragt per POST an https://www.rmv.de/auskunft/gate (Stand 16.12.2026);
                   ältere HAFAS-Apps nutzen …/mgate.exe.
                   Erkannt wird am Inhalt (svcResL), nicht nur an der Adresse.
Weg 2 (Fallback):  sichtbaren Text der Tafel auswerten.

Erkenntnisse aus dem ersten Serverlauf (16.12.2026):
- Ein Cookie-Dialog erscheint; bestätigt wird mit „Auswahl bestätigen“ (nur erforderliche Cookies).
- Die Web-App registriert einen Service Worker, der die Badge-Schnittstelle nutzt. Headless-Chromium
  beendet die Seite daraufhin („Page crashed“). Service Worker werden deshalb blockiert.
- Bilder, Kartenkacheln, Schriften und Werbebanner braucht die Tafel nicht; sie werden blockiert.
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
from urllib.parse import urlsplit

from playwright.sync_api import (
    Browser,
    BrowserContext,
    Page,
    Playwright,
    Response,
    Route,
    sync_playwright,
)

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

# Für die Tafel nicht nötig: spart Speicher/CPU und schont die Server.
BLOCKED_RESOURCE_TYPES = frozenset({"image", "media", "font"})
BLOCKED_HOSTS = ("rmv.trm.digital", "tile.openstreetmap.org", "matomo")

MAX_ATTEMPTS = 2  # bei Absturz der Seite einmal mit frischer Seite neu versuchen


def is_hafas_url(url: str) -> bool:
    path = urlsplit(url).path
    return path.endswith("/gate") or "mgate" in path


def _block_ballast(route: Route) -> None:
    req = route.request
    host = urlsplit(req.url).hostname or ""
    if req.resource_type in BLOCKED_RESOURCE_TYPES or any(h in host for h in BLOCKED_HOSTS):
        route.abort()
    else:
        route.fallback()


def _methods(payload: Any) -> list[str]:
    if not isinstance(payload, dict):
        return []
    return [str(s.get("meth")) for s in payload.get("svcResL") or [] if isinstance(s, dict)]


@dataclass
class _Capture:
    responses: list[Response] = field(default_factory=list)
    requests: list[str] = field(default_factory=list)  # für den Debug-Modus: alle Datenabrufe
    _parsed: dict[int, Any] = field(default_factory=dict)

    def on_response(self, response: Response) -> None:
        kind = response.request.resource_type
        if kind in ("document", "xhr", "fetch", "script"):
            self.requests.append(f"{response.status} {kind:8} {response.request.method:4} {response.url}")
        if kind in ("xhr", "fetch") and is_hafas_url(response.url):
            self.responses.append(response)

    def _payload(self, r: Response) -> Any:
        key = id(r)
        if key not in self._parsed:
            try:
                self._parsed[key] = json.loads(r.text())
            except Exception as exc:  # Antwort nicht (mehr) lesbar oder kein JSON
                log.debug("HAFAS-Antwort nicht auswertbar (%s): %s", r.url, exc)
                self._parsed[key] = None
        return self._parsed[key]

    def payloads(self) -> list[Any]:
        return [
            p for p in (self._payload(r) for r in self.responses) if isinstance(p, dict) and "svcResL" in p
        ]

    def has_board(self) -> bool:
        return any(find_station_boards(p) for p in self.payloads())

    def hafas_summary(self) -> list[str]:
        out = []
        for r in self.responses:
            meths = _methods(self._payload(r))
            out.append(f"HAFAS {', '.join(meths) if meths else '(kein svcResL)'} <- {r.url}")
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


def _handle_consent(page: Page, capture: _Capture, wait_s: float) -> tuple[str | None, bool]:
    """Auf den (verzögert erscheinenden) Cookie-Dialog warten und ihn bestätigen.

    Liefert (Beschriftung des geklickten Knopfs, Tafel lag schon vor dem Klick vor).
    """
    deadline = time.monotonic() + wait_s
    while time.monotonic() < deadline:
        board_before = capture.has_board()
        label = _click_consent(page)
        if label:
            log.info("Cookie-Dialog bestätigt: %s", label)
            return label, board_before
        page.wait_for_timeout(200)
    return None, capture.has_board()


def _wait_for_board(page: Page, capture: _Capture, timeout_s: float) -> None:
    """Warten, bis eine StationBoard-Antwort da ist, dann kurz bis Ruhe im Netz."""
    deadline = time.monotonic() + timeout_s
    while not capture.has_board() and time.monotonic() < deadline:
        page.wait_for_timeout(250)
    if not capture.has_board():
        log.debug("keine StationBoard-Antwort innerhalb von %.0f s", timeout_s)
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
        started = time.monotonic()
        run_ts = self.clock()
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                result = self._attempt(stop, run_ts)
                return RunResult(
                    result.stop_id,
                    result.run_ts,
                    result.ok,
                    result.source,
                    result.departures,
                    result.error,
                    time.monotonic() - started,
                )
            except Exception as exc:
                first_line = (str(exc).strip().splitlines() or [type(exc).__name__])[0]
                if "crash" in first_line.lower() and attempt < MAX_ATTEMPTS:
                    log.warning("%s (%s): Seite abgestürzt, neuer Versuch", stop.name, stop.id)
                    continue
                log.warning("%s (%s): Abruf fehlgeschlagen: %s", stop.name, stop.id, first_line)
                return RunResult(
                    stop.id, run_ts, False, None, [], first_line[:500], time.monotonic() - started
                )
        raise AssertionError("unerreichbar")  # pragma: no cover

    def _attempt(self, stop: Stop, run_ts: datetime) -> RunResult:
        assert self._browser is not None, "Collector nur mit 'with' benutzen"
        url = self.cfg.collector.board_url.format(stop_id=stop.id)
        timeout_ms = self.cfg.collector.page_timeout_s * 1000
        context = self._browser.new_context(
            locale="de-DE", timezone_id=self.cfg.timezone, service_workers="block"
        )
        if self.context_hook:
            self.context_hook(context)
        context.route("**/*", _block_ballast)  # zuletzt registriert = zuerst geprüft
        capture = _Capture()
        page = context.new_page()
        page.on("response", capture.on_response)
        try:
            try:
                resp = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                if resp is not None and resp.status >= 400:
                    raise RuntimeError(f"HTTP {resp.status} beim Laden der Seite")
                label, board_before = _handle_consent(page, capture, self.cfg.collector.consent_wait_s)
                if label and not board_before:
                    # Die Tafel aus der URL lädt erst nach gespeicherter Einwilligung -> neu laden
                    page.reload(wait_until="domcontentloaded", timeout=timeout_ms)
                    if _click_consent(page):
                        log.warning("Cookie-Dialog erschien nach dem Neuladen erneut")
                _wait_for_board(page, capture, self.cfg.collector.page_timeout_s)
                page.wait_for_timeout(self.cfg.collector.settle_s * 1000)
            except Exception:
                if self.debug_dir:
                    try:
                        self._write_debug(stop, run_ts, page, capture, "")
                    except Exception:
                        log.debug("Debug-Ausgabe nach Fehler nicht möglich", exc_info=True)
                raise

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
                self._write_debug(stop, run_ts, page, capture, text)
            n_boards = sum(len(find_station_boards(p)) for p in payloads)
            log.info(
                "%s (%s): %d Abfahrten, Quelle %s, %d HAFAS-Antworten, davon %d StationBoard",
                stop.name,
                stop.id,
                len(departures),
                source,
                len(capture.responses),
                n_boards,
            )
            ok = bool(departures)
            return RunResult(
                stop.id,
                run_ts,
                ok,
                source if ok else None,
                departures,
                None if ok else "keine Abfahrten erkannt",
            )
        finally:
            context.close()

    def _write_debug(self, stop: Stop, run_ts: datetime, page: Page, capture: _Capture, text: str) -> None:
        assert self.debug_dir is not None
        self.debug_dir.mkdir(parents=True, exist_ok=True)
        base = self.debug_dir / f"{stop.id}_{run_ts:%Y%m%d_%H%M%S}"
        Path(f"{base}_net.json").write_text(
            json.dumps(capture.payloads(), ensure_ascii=False, indent=1), encoding="utf-8"
        )
        lines = [*capture.hafas_summary(), "", *capture.requests]
        Path(f"{base}_requests.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        Path(f"{base}_dom.txt").write_text(text or page.inner_text("body"), encoding="utf-8")
        Path(f"{base}_dom.html").write_text(page.content(), encoding="utf-8")
        page.screenshot(path=f"{base}.png", full_page=True)
        log.info("Debug-Dateien geschrieben: %s_*", base)
