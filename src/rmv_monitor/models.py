"""Datenmodell einer beobachteten Abfahrt."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class Departure:
    stop_id: str  # abgefragte Haltestelle (HAFAS-ID)
    from_stop: str  # tatsächlicher Abfahrtsort („Ab: …“)
    line: str
    direction: str
    operator: str
    planned: datetime  # Sollzeit, zeitzonenbewusst
    realtime: datetime | None  # Prognose; None = keine Echtzeit
    cancelled: bool
    source: str  # "net" oder "dom"
    trip_id: str
    line_id: str = ""  # DLID der Linie aus der Auskunft (z. B. „de:rmv:00004300:“), sonst leer
    lon: float | None = None  # Lage des Abfahrtsorts (WGS84), falls die Auskunft sie liefert
    lat: float | None = None

    @property
    def delay_min(self) -> int | None:
        if self.realtime is None:
            return None
        return round((self.realtime - self.planned).total_seconds() / 60)

    @property
    def dedup_key(self) -> tuple[str, str, str]:
        return (self.trip_id, self.from_stop, self.planned.isoformat())


def dedupe(departures: list[Departure]) -> list[Departure]:
    """Doppelte Abfahrten (z. B. aus mehreren StationBoard-Antworten) zusammenführen.

    Bei Dubletten gewinnt der Eintrag mit Prognose bzw. mit Ausfall-Kennzeichen.
    """
    best: dict[tuple[str, str, str], Departure] = {}
    for d in departures:
        cur = best.get(d.dedup_key)
        if cur is None or (d.realtime is not None, d.cancelled) > (cur.realtime is not None, cur.cancelled):
            best[d.dedup_key] = d
    return sorted(best.values(), key=lambda d: (d.planned, d.line, d.direction, d.from_stop, d.trip_id))
