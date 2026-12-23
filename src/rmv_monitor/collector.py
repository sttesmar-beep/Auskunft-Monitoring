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
- Die Haltestelle aus der Adresse (#!P|SQ!H|…) wird nicht ins Formular übernommen, es kommt keine Tafel.
  Darum sucht der Collector wie ein Fahrgast: Name eintippen, passenden Vorschlag wählen, „SUCHEN“.
- Im Cookie-Dialog erscheint „Alle bestätigen“ teils vor „Auswahl bestätigen“; geklickt wird nur Letzteres.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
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

# RMV-Auskunft (HAFAS Lyra): „Auswahl bestätigen“ ohne angehakte Zusatzkategorien = nur unbedingt
# erforderliche Cookies, keine Webanalyse (Entscheidung, siehe docs/entscheidungen.md).
CONSENT_BUTTON = "Auswahl bestätigen"
# Nur falls es den RMV-Knopf gar nicht gibt (z. B. neuer Dialog), mit Warnung im Protokoll.
# Nie dabei: „Alle bestätigen“, „Alle akzeptieren“ usw. (ein Test prüft das).
CONSENT_FALLBACKS = ("Nur erforderliche Cookies", "Nur notwendige Cookies", "Ablehnen")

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


def _methods(payload: Any, key: str = "svcResL") -> list[str]:
    if not isinstance(payload, dict):
        return []
    return [str(s.get("meth")) for s in payload.get(key) or [] if isinstance(s, dict)]


_LID_ID = re.compile(r"(?:^|@)L=([^@]+)@")


def _stop_id_from_loc(loc: dict[str, Any]) -> str | None:
    """HAFAS-ID aus einem Ortsobjekt: extId, sonst L=… aus der Ortskennung lid (A=1@O=…@L=…@)."""
    if loc.get("extId"):
        return str(loc["extId"])
    m = _LID_ID.search(str(loc.get("lid") or ""))
    return m.group(1) if m else None


def _json_or_text(text: str | None) -> Any:
    if text is None:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return text


def _request_board_ids(r: Response) -> list[str]:
    """HAFAS-IDs, für die diese Anfrage eine Abfahrtstafel (StationBoard) wollte."""
    req = _json_or_text(r.request.post_data)
    if not isinstance(req, dict):
        return []
    ids = []
    for svc in req.get("svcReqL") or []:
        if not isinstance(svc, dict) or svc.get("meth") != "StationBoard":
            continue
        loc = (svc.get("req") or {}).get("stbLoc") or {}
        found = _stop_id_from_loc(loc) if isinstance(loc, dict) else None
        if found:
            ids.append(found)
    return ids


@dataclass(frozen=True)
class BoardRequest:
    """Die StationBoard-Anfrage der Web-App, wie der Browser sie schickte, mit Antwort (für die Direktprobe:
    `rmv-monitor direktprobe`). Enthält Sitzungs-Cookies und Kennungen der Web-App: nie protokollieren."""

    url: str
    body: str
    headers: dict[str, str]
    cookies: dict[str, str]  # nur Cookies, die der Browser an diese Adresse schicken würde
    response: str | None


@dataclass
class _Capture:
    responses: list[Response] = field(default_factory=list)
    requests: list[str] = field(default_factory=list)  # für den Debug-Modus: alle Datenabrufe
    _parsed: dict[int, Any] = field(default_factory=dict)
    _raw_text: dict[int, str | None] = field(default_factory=dict)
    _start: int = 0

    def on_response(self, response: Response) -> None:
        kind = response.request.resource_type
        if kind in ("document", "xhr", "fetch", "script"):
            self.requests.append(f"{response.status} {kind:8} {response.request.method:4} {response.url}")
        if kind in ("xhr", "fetch") and is_hafas_url(response.url):
            self.responses.append(response)

    def _raw(self, r: Response) -> str | None:
        key = id(r)
        if key not in self._raw_text:
            try:
                self._raw_text[key] = r.text()
            except Exception as exc:  # Antwort nicht (mehr) lesbar
                log.debug("HAFAS-Antwort nicht lesbar (%s): %s", r.url, exc)
                self._raw_text[key] = None
        return self._raw_text[key]

    def _payload(self, r: Response) -> Any:
        key = id(r)
        if key not in self._parsed:
            parsed = _json_or_text(self._raw(r))
            self._parsed[key] = parsed if isinstance(parsed, dict | list) else None
        return self._parsed[key]

    def start_here(self) -> None:
        """Für die Auswertung nur Antworten ab jetzt (z. B. nicht eine liegengebliebene Tafel der vorigen
        Haltestelle); das Debug-Protokoll behält alle."""
        self._start = len(self.responses)

    @property
    def counted(self) -> list[Response]:
        return self.responses[self._start :]

    def payloads(self, stop_id: str | None = None) -> list[Any]:
        """HAFAS-Antworten; mit `stop_id` ohne Tafeln, die für eine andere Haltestelle angefragt wurden."""
        out = []
        for r in self.counted:
            if stop_id and (ids := _request_board_ids(r)) and stop_id not in ids:
                continue
            p = self._payload(r)
            if isinstance(p, dict) and "svcResL" in p:
                out.append(p)
        return out

    def has_board(self, stop_id: str | None = None) -> bool:
        return any(find_station_boards(p) for p in self.payloads(stop_id))

    def hafas_summary(self) -> list[str]:
        out = []
        for r in self.responses:
            meths = _methods(self._payload(r))
            asked = _methods(_json_or_text(r.request.post_data), "svcReqL")
            out.append(
                f"HAFAS {', '.join(meths) if meths else '(kein svcResL)'} <- {r.url}"
                f" (Anfrage: {', '.join(asked) or '?'})"
            )
        return out

    def board_stop_ids(self) -> list[str]:
        """HAFAS-IDs der Haltestellen, für die eine Tafel angefragt wurde (aus der StationBoard-Anfrage)."""
        ids: list[str] = []
        for r in self.counted:
            for found in _request_board_ids(r):
                if found not in ids:
                    ids.append(found)
        return ids

    def board_response(self, stop_id: str | None) -> Response | None:
        """Letzte gezählte Antwort auf eine StationBoard-Anfrage (für diese Haltestelle, falls angegeben)."""
        for r in reversed(self.counted):
            ids = _request_board_ids(r)
            if ids and (not stop_id or stop_id in ids):
                return r
        return None

    def gate_log(self) -> list[dict[str, Any]]:
        """Alle HAFAS-Anfragen und -Antworten im Rohformat (Debug), auch ohne svcResL."""
        return [
            {
                "url": r.url,
                "status": r.status,
                "request_methods": _methods(_json_or_text(r.request.post_data), "svcReqL"),
                "request": _json_or_text(r.request.post_data),
                "response": _json_or_text(self._raw(r)),
            }
            for r in self.responses
        ]


def _board_request(capture: _Capture, context: BrowserContext, stop_id: str | None) -> BoardRequest | None:
    r = capture.board_response(stop_id)
    if r is None:
        return None
    req = r.request
    return BoardRequest(
        url=req.url,
        body=req.post_data or "",
        headers=dict(req.all_headers()),
        cookies={c["name"]: c["value"] for c in context.cookies(req.url) if "name" in c and "value" in c},
        response=capture._raw(r),
    )


# „SUCHEN“ ist nach dem Vorschlag auf rmv.de manchmal kurz nicht bereit (Server 21.12.2026: 6 von 5728
# Messungen mit 2 s abgebrochen); darum etwas länger warten als bei den übrigen Klicks.
SEARCH_BUTTON_TIMEOUT_MS = 4000


def _click_button(page: Page, label: str) -> bool:
    """Sichtbaren Knopf mit genau dieser Beschriftung ins Bild scrollen und klicken."""
    btn = page.get_by_role("button", name=label, exact=True)
    try:
        if btn.count() and btn.first.is_visible():
            btn.first.scroll_into_view_if_needed(timeout=2000)
            btn.first.click(timeout=2000)
            return True
    except Exception as exc:
        log.debug("Knopf %r nicht klickbar: %s", label, exc)
    return False


def _click_consent(page: Page, fallbacks: bool = False) -> str | None:
    """„Auswahl bestätigen“ klicken; nur mit fallbacks=True auch Ersatzbeschriftungen."""
    if _click_button(page, CONSENT_BUTTON):
        return CONSENT_BUTTON
    if fallbacks:
        for label in CONSENT_FALLBACKS:
            if _click_button(page, label):
                log.warning("Cookie-Dialog ohne „%s“, stattdessen geklickt: %s", CONSENT_BUTTON, label)
                return label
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
    board_before = capture.has_board()
    label = _click_consent(page, fallbacks=True)
    if label is None and page.get_by_text("Cookie", exact=False).count():
        log.warning("Cookie-Dialog: Knopf „%s“ nicht gefunden, nichts geklickt", CONSENT_BUTTON)
    return label, board_before


def _wait_for_board(
    page: Page, capture: _Capture, timeout_s: float, idle: bool = True, stop_id: str | None = None
) -> bool:
    """Warten, bis eine StationBoard-Antwort da ist (mit `stop_id`: für diese Haltestelle), dann kurz bis
    Ruhe im Netz."""
    deadline = time.monotonic() + timeout_s
    while not capture.has_board(stop_id) and time.monotonic() < deadline:
        page.wait_for_timeout(250)
    found = capture.has_board(stop_id)
    if not found:
        log.debug("keine StationBoard-Antwort innerhalb von %.0f s", timeout_s)
    if idle:
        try:
            page.wait_for_load_state("networkidle", timeout=10_000)
        except Exception:
            log.debug("networkidle nicht erreicht, werte trotzdem aus")
    return found


def _norm(text: str) -> str:
    return " ".join(text.split()).casefold()


def _norm_lines(text: str) -> str:
    """Mehrzeiligen Vorschlag einzeilig für Protokoll und Fehlermeldung."""
    return " ".join(text.split())


def _search_stop(page: Page, stop: Stop, timeout_s: float) -> None:
    """Wie ein Fahrgast: Reiter „Abfahrten“, Name eintippen, passenden Vorschlag wählen, „SUCHEN“.

    Gewählt wird nur ein Vorschlag, der genau dem Namen aus der Konfiguration entspricht
    (Groß-/Kleinschreibung und Leerzeichen egal); sonst RuntimeError statt falscher Haltestelle.
    """
    log.info("%s (%s): keine Tafel aus der Adresse, suche über das Formular", stop.name, stop.id)
    tab = page.get_by_role("tab", name="Abfahrten", exact=True)
    if tab.count() and tab.first.is_visible():
        tab.first.click(timeout=2000)
    field_ = page.get_by_placeholder("Haltestelle/Ort", exact=True)
    if not field_.count():
        field_ = page.get_by_role("combobox", name="Haltestelle/Ort")
    if not field_.count():
        raise RuntimeError("Suchfeld „Haltestelle/Ort“ nicht gefunden")
    box = field_.first
    box.click(timeout=2000)
    box.fill("")
    box.press_sequentially(stop.name, delay=40)

    wanted = _norm(stop.name)
    options = page.get_by_role("option")
    deadline = time.monotonic() + timeout_s
    offered: list[str] = []
    while time.monotonic() < deadline:
        offered = options.all_inner_texts()
        # rmv.de zeigt je Vorschlag die Art („Haltestelle“, „Adresse“) über dem Namen: jede Zeile prüfen
        hit = next(
            (i for i, text in enumerate(offered) if any(_norm(line) == wanted for line in text.splitlines())),
            None,
        )
        if hit is not None:
            options.nth(hit).click(timeout=2000)
            log.info("Vorschlag gewählt: %s", _norm_lines(offered[hit]))
            break
        page.wait_for_timeout(250)
    else:
        shown = "; ".join(_norm_lines(o) for o in offered if o.strip())[:300] or "keine"
        raise RuntimeError(f"kein Vorschlag passt genau zu „{stop.name}“ (Vorschläge: {shown})")

    search = page.get_by_role("button", name=re.compile(r"^\s*suchen\s*$", re.IGNORECASE))
    if not search.count():
        raise RuntimeError("Knopf „SUCHEN“ nicht gefunden")
    search.first.scroll_into_view_if_needed(timeout=SEARCH_BUTTON_TIMEOUT_MS)
    search.first.click(timeout=SEARCH_BUTTON_TIMEOUT_MS)


class _Steps:
    """Dauer der Schritte einer Messung fürs Protokoll („Laden 1,2 s · Cookie 0,0 s · …“)."""

    def __init__(self) -> None:
        self._last = time.monotonic()
        self.parts: list[tuple[str, float]] = []

    def done(self, name: str) -> None:
        now = time.monotonic()
        self.parts.append((name, now - self._last))
        self._last = now

    def text(self) -> str:
        return " · ".join(f"{n} {d:.1f} s".replace(".", ",") for n, d in self.parts)


class Collector:
    """Misst Haltestellen mit einem eigenen Browser; jede Haltestelle in einer frischen Sitzung.

    Eine gemeinsame Sitzung für die ganze Runde (Cookie-Dialog nur einmal) brach auf der echten Seite ab
    der zweiten Haltestelle die Suche ab (Dez. 2026) – darum bewusst je Haltestelle neu.
    `start_lock` (bei mehreren gleichzeitigen Collectoren): Browserstart, Laden und Cookie-Dialog – die
    rechenintensiven Schritte – macht immer nur einer; Suche, Warten und Pause laufen gleichzeitig.
    """

    def __init__(
        self,
        cfg: Config,
        debug_dir: Path | None = None,
        context_hook: Callable[[BrowserContext], None] | None = None,
        clock: Callable[[], datetime] | None = None,
        start_lock: threading.Lock | None = None,
        keep_request: bool = False,
    ) -> None:
        self.cfg = cfg
        # Direktprobe: StationBoard-Anfrage der letzten Messung aufheben (im Messbetrieb aus)
        self.keep_request = keep_request
        self.last_request: BoardRequest | None = None
        self.debug_dir = debug_dir
        self.context_hook = context_hook  # Tests: Netzwerk umleiten
        self.clock = clock or (lambda: datetime.now(cfg.tz))
        self.start_lock = start_lock
        # Höchstens so lange auf die Startsperre warten (Laden, Neuladen, Cookie-Dialog des anderen Strangs);
        # danach mit Warnung trotzdem starten, damit ein hängender Strang nie die ganze Messung anhält.
        self.start_wait_s = 2 * cfg.collector.page_timeout_s + cfg.collector.consent_wait_s
        self._pw: Playwright | None = None
        self._browser: Browser | None = None

    def _acquire_start(self) -> bool:
        """Startsperre holen; True, wenn gehalten (dann später _release_start)."""
        if self.start_lock is None:
            return False
        if self.start_lock.acquire(timeout=self.start_wait_s):
            return True
        log.warning("Startsperre nach %.0f s nicht frei – starte trotzdem", self.start_wait_s)
        return False

    def _release_start(self, held: bool) -> None:
        if held and self.start_lock is not None:
            self.start_lock.release()

    def __enter__(self) -> Collector:
        held = self._acquire_start()
        try:
            self._pw = sync_playwright().start()
            try:
                self._browser = self._pw.chromium.launch(args=["--disable-dev-shm-usage"])
            except Exception:
                self._pw.stop()  # sonst blockiert der halb gestartete Playwright jeden weiteren Versuch
                self._pw = None
                raise
        finally:
            self._release_start(held)
        return self

    def __exit__(self, *exc: object) -> None:
        if self._browser:
            self._browser.close()
        if self._pw:
            self._pw.stop()

    def _new_context(self) -> BrowserContext:
        assert self._browser is not None, "Collector nur mit 'with' benutzen"
        context = self._browser.new_context(
            locale="de-DE", timezone_id=self.cfg.timezone, service_workers="block"
        )
        if self.context_hook:
            self.context_hook(context)
        context.route("**/*", _block_ballast)  # zuletzt registriert = zuerst geprüft
        return context

    def collect(self, stop: Stop) -> RunResult:
        started = time.monotonic()
        run_ts = self.clock()
        for attempt in range(1, MAX_ATTEMPTS + 1):
            try:
                result = self._attempt(stop, run_ts)
                return replace(result, duration_s=time.monotonic() - started)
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
        url = self.cfg.collector.board_url.format(stop_id=stop.id)
        timeout_ms = self.cfg.collector.page_timeout_s * 1000
        steps = _Steps()
        capture = _Capture()
        starting = self._acquire_start()  # bis nach dem Cookie-Dialog; spätestens im finally wieder frei
        try:
            context = self._new_context()
        except BaseException:
            self._release_start(starting)
            raise
        try:
            page = context.new_page()
            page.on("response", capture.on_response)
            try:
                resp = page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                if resp is not None and resp.status >= 400:
                    raise RuntimeError(f"HTTP {resp.status} beim Laden der Seite")
                steps.done("Laden")
                cc = self.cfg.collector
                label, board_before = _handle_consent(page, capture, cc.consent_wait_s)
                if label and not board_before and cc.direct_wait_s > 0:
                    # Die Tafel aus der URL lädt teils erst nach gespeicherter Einwilligung -> neu laden
                    page.reload(wait_until="domcontentloaded", timeout=timeout_ms)
                    if _click_consent(page):
                        log.warning("Cookie-Dialog erschien nach dem Neuladen erneut")
                steps.done("Cookie")
                self._release_start(starting)  # der nächste Strang darf starten
                starting = False
                search_error = None
                board_wait = cc.page_timeout_s
                direct = cc.direct_wait_s > 0 and _wait_for_board(
                    page, capture, cc.direct_wait_s, idle=False, stop_id=stop.id or None
                )
                if not direct:
                    capture.start_here()  # nur Antworten auf die eigene Suche zählen, nicht die vorige Tafel
                    try:
                        _search_stop(page, stop, cc.page_timeout_s)
                    except Exception as exc:
                        search_error = (str(exc).strip().splitlines() or [type(exc).__name__])[0]
                        if "crash" in search_error.lower():
                            raise
                        log.warning("%s (%s): Suche fehlgeschlagen: %s", stop.name, stop.id, search_error)
                        board_wait = 0  # es kommt keine Tafel mehr, gleich mit dem Rückfall auswerten
                    steps.done("Suche")
                _wait_for_board(page, capture, board_wait)
                steps.done("Tafel")
                page.wait_for_timeout(self.cfg.collector.settle_s * 1000)
                steps.done("Nachlauf")
            except Exception:
                if self.debug_dir:
                    try:
                        self._write_debug(stop, run_ts, page, capture, "")
                    except Exception:
                        log.debug("Debug-Ausgabe nach Fehler nicht möglich", exc_info=True)
                raise

            board_ids = capture.board_stop_ids()
            if board_ids and stop.id and stop.id not in board_ids:
                log.warning(
                    "%s: Tafel kam für HAFAS-ID %s, konfiguriert ist ID %s – Name oder ID prüfen",
                    stop.name,
                    ", ".join(board_ids),
                    stop.id,
                )
            elif board_ids and not stop.id:
                log.info("%s: neue Haltestelle, RMV meldet HAFAS-ID %s", stop.name, ", ".join(board_ids))
            elif board_ids:
                log.info("%s: HAFAS-ID %s passt zur Konfiguration", stop.name, stop.id)
            # Kamen Tafeln für mehrere Haltestellen, zählt nur die gesuchte (Schutz gegen liegengebliebene
            # Antworten der vorigen Haltestelle). Meldet RMV nur eine andere ID, bleibt es wie bisher.
            if self.keep_request:
                self.last_request = _board_request(
                    capture, context, stop.id if stop.id in board_ids else None
                )
            payloads = capture.payloads(stop.id if stop.id in board_ids else None)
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
                "%s (%s): %d Abfahrten, Quelle %s, %d HAFAS-Antworten, davon %d StationBoard; Zeiten: %s",
                stop.name,
                stop.id,
                len(departures),
                source,
                len(capture.responses),
                n_boards,
                steps.text(),
            )
            ok = bool(departures)
            return RunResult(
                stop.id,
                run_ts,
                ok,
                source if ok else None,
                departures,
                None if ok else (search_error or "keine Abfahrten erkannt")[:500],
                board_stop_ids=tuple(board_ids),
            )
        finally:
            self._release_start(starting)
            try:
                context.close()
            except Exception:
                log.debug("Browsersitzung ließ sich nicht schließen", exc_info=True)

    def _write_debug(self, stop: Stop, run_ts: datetime, page: Page, capture: _Capture, text: str) -> None:
        assert self.debug_dir is not None
        self.debug_dir.mkdir(parents=True, exist_ok=True)
        base = self.debug_dir / f"{stop.id or 'neu'}_{run_ts:%Y%m%d_%H%M%S}"
        Path(f"{base}_net.json").write_text(
            json.dumps(capture.payloads(), ensure_ascii=False, indent=1), encoding="utf-8"
        )
        Path(f"{base}_gate.json").write_text(
            json.dumps(capture.gate_log(), ensure_ascii=False, indent=1), encoding="utf-8"
        )
        lines = [*capture.hafas_summary(), "", *capture.requests]
        Path(f"{base}_requests.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
        Path(f"{base}_dom.txt").write_text(text or page.inner_text("body"), encoding="utf-8")
        Path(f"{base}_dom.html").write_text(page.content(), encoding="utf-8")
        page.screenshot(path=f"{base}.png", full_page=True)
        log.info("Debug-Dateien geschrieben: %s_*", base)
