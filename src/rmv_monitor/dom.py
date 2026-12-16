"""Fallback: Abfahrten aus dem sichtbaren Text der Abfahrtstafel lesen.

Anfällig für Layout-Änderungen und mit echten Seiten **noch nicht verifiziert**. Der bevorzugte Weg ist der
Netzwerk-Mitschnitt (hafas.py). Erwartetes Muster je Abfahrt (aus der manuellen Prüfung):

    10:33            <- Sollzeit
    10:35            <- optionale Prognose (fehlt = keine Echtzeit)
    Bus X34          <- Linie
    Gießen Bahnhof   <- Ziel
    Ab: Gießen Friedrichstraße   <- optional, Abfahrtsort
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from rmv_monitor.models import Departure

_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
_FROM_RE = re.compile(r"^Ab:\s*(.+)$")
_CANCEL_RE = re.compile(r"(fällt aus|Ausfall|entfällt)", re.IGNORECASE)
_LINE_RE = re.compile(
    r"^(Bus|Tram|STR|U|S|RB|RE|ICE|IC|EC|IR|AST|ALT|Ruftaxi|Fähre|Schiff|SEV|X|N|MEX|VIA)\b|^[A-Z]{0,3}\d{1,4}[a-zA-Z]?$"
)


def _to_datetime(hhmm: str, now: datetime) -> datetime:
    m = _TIME_RE.match(hhmm)
    assert m is not None
    t = now.replace(hour=int(m.group(1)) % 24, minute=int(m.group(2)), second=0, microsecond=0)
    if t < now - timedelta(hours=6):  # Abfahrt nach Mitternacht
        t += timedelta(days=1)
    return t


def parse_board_text(
    text: str, stop_id: str, now: datetime, tz: ZoneInfo, default_from: str = ""
) -> list[Departure]:
    now = now.astimezone(tz)
    lines = [" ".join(raw.split()) for raw in text.splitlines()]
    lines = [ln for ln in lines if ln]
    out: list[Departure] = []
    i = 0
    while i < len(lines):
        if not _TIME_RE.match(lines[i]):
            i += 1
            continue
        planned = _to_datetime(lines[i], now)
        i += 1
        realtime: datetime | None = None
        if i < len(lines) and _TIME_RE.match(lines[i]):
            realtime = _to_datetime(lines[i], now)
            if realtime < planned - timedelta(hours=12):
                realtime += timedelta(days=1)
            i += 1
        block: list[str] = []
        while i < len(lines) and not _TIME_RE.match(lines[i]):
            block.append(lines[i])
            i += 1
        line_name = next((b for b in block if _LINE_RE.match(b)), "")
        if not line_name:  # kein Abfahrtsblock (z. B. Störungshinweis mit Uhrzeit)
            continue
        rest = [b for b in block if b != line_name]
        from_stop = default_from
        direction = ""
        cancelled = False
        for b in rest:
            fm = _FROM_RE.match(b)
            if fm:
                from_stop = fm.group(1).strip()
            elif _CANCEL_RE.search(b):
                cancelled = True
            elif not direction:
                direction = b
        out.append(
            Departure(
                stop_id=stop_id,
                from_stop=from_stop,
                line=line_name,
                direction=direction,
                operator="",
                planned=planned,
                realtime=None if cancelled else realtime,
                cancelled=cancelled,
                source="dom",
                trip_id=f"dom:{line_name}|{direction}|{planned.isoformat()}",
            )
        )
    return out
