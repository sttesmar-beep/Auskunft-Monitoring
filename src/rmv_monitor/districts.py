"""Kreisgrenzen des RMV-Gebiets: Haltestelle (Koordinaten) -> Kreisschlüssel.

Gebraucht, wenn die Fahrplandatei keine DHID („de:06412:…“) als Haltestellen-ID hat (gtfs.de vergibt eigene
Kurz-IDs). Grenzen: `data/districts_rmv.json`, vereinfacht aus den amtlichen Verwaltungsgrenzen VG250 des BKG
(© GeoBasis-DE / BKG, Datenlizenz Deutschland – Namensnennung – 2.0), erzeugt mit `tools/kreisgrenzen.py`.

Punkt in Fläche nach der Gerade-ungerade-Regel über alle Ringe eines Kreises (Löcher und Exklaven ohne
Sonderfall). Schnell genug für ganz Deutschland, weil die Kanten nach Breitenstreifen einsortiert sind.
Nur Standardbibliothek.
"""

from __future__ import annotations

import json
from functools import cache
from pathlib import Path

DATA_FILE = Path(__file__).with_name("data") / "districts_rmv.json"
BAND_DEG = 0.01  # Breitenstreifen für den Kantenindex (~1 km)

Ring = list[tuple[float, float]]  # (Länge, Breite)
Edge = tuple[float, float, float, float]


class DistrictLocator:
    """Ordnet Koordinaten (WGS84) einem Kreis zu; None außerhalb aller Kreise."""

    def __init__(self, districts: dict[str, list[Ring]], band: float = BAND_DEG) -> None:
        self.band = band
        self._areas: list[tuple[str, tuple[float, float, float, float], dict[int, list[Edge]]]] = []
        for code in sorted(districts):
            rings = [r for r in districts[code] if len(r) >= 3]
            if not rings:
                continue
            xs = [p[0] for r in rings for p in r]
            ys = [p[1] for r in rings for p in r]
            bands: dict[int, list[Edge]] = {}
            for ring in rings:
                for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1], strict=True):
                    if y1 == y2:
                        continue  # waagerechte Kante schneidet den Strahl nie
                    for b in range(int(min(y1, y2) // band), int(max(y1, y2) // band) + 1):
                        bands.setdefault(b, []).append((x1, y1, x2, y2))
            self._areas.append((code, (min(xs), min(ys), max(xs), max(ys)), bands))
        if self._areas:
            self.bbox = (
                min(a[1][0] for a in self._areas),
                min(a[1][1] for a in self._areas),
                max(a[1][2] for a in self._areas),
                max(a[1][3] for a in self._areas),
            )
        else:
            self.bbox = (0.0, 0.0, -1.0, -1.0)

    def locate(self, lon: float, lat: float) -> str | None:
        x0, y0, x1, y1 = self.bbox
        if not (x0 <= lon <= x1 and y0 <= lat <= y1):
            return None
        key = int(lat // self.band)
        for code, (ax0, ay0, ax1, ay1), bands in self._areas:
            if not (ax0 <= lon <= ax1 and ay0 <= lat <= ay1):
                continue
            inside = False
            for ex1, ey1, ex2, ey2 in bands.get(key, ()):
                if (ey1 > lat) != (ey2 > lat) and lon < ex1 + (lat - ey1) * (ex2 - ex1) / (ey2 - ey1):
                    inside = not inside
            if inside:
                return code
        return None


def parse(data: dict[str, object]) -> dict[str, list[Ring]]:
    """Kreise aus dem Format von tools/kreisgrenzen.py: {"districts": {code: {"rings": [[[x, y], …]]}}}."""
    raw = data.get("districts")
    if not isinstance(raw, dict):
        raise ValueError("Kreisgrenzen: Schlüssel 'districts' fehlt")
    out: dict[str, list[Ring]] = {}
    for code, entry in raw.items():
        rings = entry.get("rings") if isinstance(entry, dict) else None
        if not isinstance(rings, list):
            raise ValueError(f"Kreisgrenzen: Kreis {code} ohne 'rings'")
        out[str(code)] = [[(float(p[0]), float(p[1])) for p in ring] for ring in rings]
    return out


@cache
def default_locator() -> DistrictLocator:
    """Locator aus der mitgelieferten Datei (einmal je Prozess geladen)."""
    return DistrictLocator(parse(json.loads(DATA_FILE.read_text(encoding="utf-8"))))


def parse_coord(lat: str, lon: str) -> tuple[float, float] | None:
    """(Länge, Breite) aus GTFS-Feldern; None bei leer, unlesbar, außerhalb des Wertebereichs oder 0/0."""
    try:
        y, x = float(lat), float(lon)
    except ValueError:
        return None
    if not (-90.0 <= y <= 90.0 and -180.0 <= x <= 180.0) or (x == 0.0 and y == 0.0):
        return None
    return x, y
