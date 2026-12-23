"""Direkte Abfrage der RMV-Auskunft ohne Browser (Mischbetrieb, Entscheidung vom 23.12.2026).

Die Web-App schickt für eine Abfahrtstafel eine StationBoard-Anfrage (JSON) an …/auskunft/gate. Die
Machbarkeitsprobe (`rmv-monitor direktprobe`, 23.12.2026) zeigte: dieselbe Anfrage ohne Browser liefert
dieselbe Tafel in 0,2 s statt rund 18 s. Darum misst der Collector im Mischbetrieb:

1. eine Stichprobe von Haltestellen wie bisher im Browser (Endkundensicht) und hebt dabei die Anfrage der
   Web-App als **Vorlage** auf (nur im Speicher, nie gespeichert oder protokolliert: sie enthält die Kennung
   der Web-App),
2. prüft die Vorlage an genau diesen Haltestellen (selbst gebaute Anfrage = Tafel aus dem Browser?),
3. fragt alle übrigen Haltestellen direkt ab: Vorlage mit anderer Haltestelle, aktueller Zeit, neuer
   Zufallszahl `rnd` und neuer Correlation-ID.

Was hier nicht klappt, misst der Aufrufer im Browser nach (Rückfall, siehe scheduler.run_cycle).
"""

from __future__ import annotations

import copy
import json
import logging
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo

from rmv_monitor import probe
from rmv_monitor.collector import BoardRequest
from rmv_monitor.config import Stop
from rmv_monitor.db import RunResult
from rmv_monitor.hafas import find_station_boards, parse_payloads
from rmv_monitor.models import Departure, dedupe
from rmv_monitor.probe import Sender, compare, hafas_errors, replay_headers

log = logging.getLogger(__name__)

SOURCE = "direct"  # runs.source / departures.source der direkt gemessenen Haltestellen
TIMEOUT_S = 20.0
MATCH_TOLERANCE = 2  # Fahrten, die zwischen Browser und direkter Abfrage am Rand der Tafel fehlen dürfen
_DATE_RE = re.compile(r"^\d{8}$")
_TIME_RE = re.compile(r"^\d{6}$")


class DirectError(Exception):
    """Direkte Abfrage ohne verwertbare Tafel; Text ohne Kennung (darf ins Protokoll)."""


@dataclass(frozen=True)
class Template:
    """Vorlage aus der Anfrage der Web-App. `repr` zeigt keine Werte (Kennung)."""

    url: str
    body: dict[str, Any]
    headers: dict[str, str]
    source_stop: str

    def __repr__(self) -> str:
        return f"Template(Haltestelle {self.source_stop}, {urlsplit(self.url).path})"


def _board_svc(body: dict[str, Any]) -> dict[str, Any] | None:
    svcs = [s for s in body.get("svcReqL") or [] if isinstance(s, dict) and s.get("meth") == "StationBoard"]
    if len(svcs) != 1 or len(body["svcReqL"]) != 1 or not isinstance(svcs[0].get("req"), dict):
        return None
    return svcs[0]


def template_from(req: BoardRequest | None, stop_id: str) -> Template | None:
    """Vorlage aus der mitgeschnittenen Anfrage; None, wenn sie nicht passt (kein https, kein JSON, nicht
    genau eine StationBoard-Abfrage mit Haltestelle)."""
    if req is None or urlsplit(req.url).scheme != "https":
        return None
    try:
        body = json.loads(req.body)
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    svc = _board_svc(body)
    if svc is None or not isinstance(svc["req"].get("stbLoc"), dict):
        return None
    # Cookies schickt die Web-App für /gate nicht (Probe vom 23.12.2026); falls doch, gelten sie nur für
    # diese Sitzung -> nicht übernehmen
    return Template(req.url, body, replay_headers(req, with_cookies=False), stop_id)


def build(t: Template, stop_id: str, now: datetime) -> tuple[str, bytes, dict[str, str]]:
    """Anfrage für eine andere Haltestelle: Haltestelle, Datum/Uhrzeit (falls die Web-App sie mitschickt),
    `rnd` und Correlation-ID neu; alles andere wie von der Web-App."""
    body = copy.deepcopy(t.body)
    svc = _board_svc(body)
    assert svc is not None  # template_from hat geprüft
    req = svc["req"]
    old = req["stbLoc"]
    loc: dict[str, Any] = {"lid": f"A=1@L={stop_id}@"}
    if "type" in old:
        loc["type"] = old["type"]
    req["stbLoc"] = loc
    if _DATE_RE.match(str(req.get("date", ""))):
        req["date"] = now.strftime("%Y%m%d")
    if _TIME_RE.match(str(req.get("time", ""))):
        req["time"] = now.strftime("%H%M%S")
    parts = urlsplit(t.url)
    query = [
        (k, str(int(time.time() * 1000)) if k == "rnd" else v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
    ]
    url = urlunsplit(parts._replace(query=urlencode(query)))
    headers = dict(t.headers)
    for k in headers:
        if k.lower() == "x-correlation-id":
            headers[k] = str(uuid.uuid4())
    return url, json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8"), headers


def board(text: str, stop_id: str, tz: ZoneInfo) -> list[Departure]:
    """Abfahrten aus der Antwort; DirectError, wenn keine Tafel darin ist (leere Tafel ist eine Tafel)."""
    try:
        data = json.loads(text)
    except ValueError:
        raise DirectError("keine JSON-Antwort") from None
    if not isinstance(data, dict) or not find_station_boards(data):
        errs = hafas_errors(text)
        raise DirectError(f"keine Tafel ({', '.join(errs) or 'ohne Fehlercode'})")
    return [replace(d, source=SOURCE) for d in dedupe(parse_payloads([data], stop_id, tz))]


@dataclass
class DirectClient:
    template: Template
    tz: ZoneInfo
    send: Sender | None = None  # None = probe.https_post (nur https)
    clock: Callable[[], datetime] | None = None

    def fetch(self, stop: Stop) -> list[Departure]:
        """Tafel einer Haltestelle; DirectError bei Ablehnung, Fehler oder ohne Tafel."""
        now = self.clock() if self.clock else datetime.now(self.tz)
        url, body, headers = build(self.template, stop.id, now)
        try:
            status, text = (self.send or probe.https_post)(url, body, headers, TIMEOUT_S)
        except Exception as exc:
            first = (str(exc).strip().splitlines() or [type(exc).__name__])[0]
            raise DirectError(f"keine Antwort ({type(exc).__name__}: {first[:150]})") from None
        if status >= 400:
            raise DirectError(f"HTTP {status}")
        return board(text, stop.id, self.tz)

    def collect(self, stop: Stop) -> RunResult:
        """Wie Collector.collect, aber ohne Browser; DirectError weiterreichen (Aufrufer misst nach)."""
        run_ts = self.clock() if self.clock else datetime.now(self.tz)
        started = time.monotonic()
        deps = self.fetch(stop)
        ok = bool(deps)
        return RunResult(
            stop.id,
            run_ts,
            ok,
            SOURCE if ok else None,
            deps,
            None if ok else "keine Abfahrten erkannt",
            time.monotonic() - started,
            board_stop_ids=(stop.id,),
        )

    def check(self, stop: Stop, browser: list[Departure]) -> str | None:
        """Vorlage an einer im Browser gemessenen Haltestelle prüfen; None = gleiche Tafel, sonst Grund."""
        try:
            direct = self.fetch(stop)
        except DirectError as exc:
            return f"{stop.name}: {exc}"
        c = compare(browser, direct)
        if c.similar(MATCH_TOLERANCE):
            return None
        return (
            f"{stop.name}: Tafel weicht ab (Browser {c.browser}, direkt {c.direct}, gemeinsam {c.common}, "
            f"Echtzeit nur auf einer Seite {len(c.rt_differs)}, Ausfall verschieden {c.cancelled_differs})"
        )
