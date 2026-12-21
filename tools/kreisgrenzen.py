#!/usr/bin/env python3
"""Kreisgrenzen des RMV-Gebiets aus den amtlichen Verwaltungsgrenzen (BKG VG250) erzeugen.

Einmalig bzw. bei Gebietsänderungen von Hand (nicht auf dem Server nötig, Ergebnis liegt im Repository):

  1. Kreise in WGS84 als GeoJSON beim BKG-Downloaddienst holen (frei, ohne Anmeldung):
     curl -o /tmp/vg250_krs.json 'https://sgx.geodatenzentrum.de/wfs_vg250?service=WFS&version=2.0.0&request=GetFeature&typeNames=vg250:vg250_krs&srsName=EPSG:4326&outputFormat=application/json'
  2. python3 tools/kreisgrenzen.py /tmp/vg250_krs.json src/rmv_monitor/data/districts_rmv.json

Übernommen werden die Kreise aus gtfs.DISTRICTS (Schlüssel = ersten 5 Stellen von ARS/AGS), nur Landflächen
(GF = 4), vereinfacht nach Douglas-Peucker (Abweichung höchstens TOLERANCE_DEG, rund 10 m).
Lizenz der Daten: Datenlizenz Deutschland – Namensnennung – 2.0, Quellenvermerk „© GeoBasis-DE / BKG“.
Nur Standardbibliothek.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from rmv_monitor.gtfs import DISTRICTS

TOLERANCE_DEG = 0.0001
LAND = 4  # GF (Geofaktor) 4 = Landfläche mit Struktur
SOURCE = "Verwaltungsgebiete 1:250 000 (VG250), © GeoBasis-DE / BKG"
LICENSE = "Datenlizenz Deutschland – Namensnennung – Version 2.0 (https://www.govdata.de/dl-de/by-2-0)"

Point = tuple[float, float]


def _simplify(points: list[Point], tol: float) -> list[Point]:
    """Douglas-Peucker ohne Rekursion; erster und letzter Punkt bleiben."""
    if len(points) < 3:
        return points
    keep = [False] * len(points)
    keep[0] = keep[-1] = True
    stack = [(0, len(points) - 1)]
    while stack:
        a, b = stack.pop()
        (ax, ay), (bx, by) = points[a], points[b]
        dx, dy = bx - ax, by - ay
        norm = (dx * dx + dy * dy) ** 0.5
        best, idx = 0.0, -1
        for i in range(a + 1, b):
            px, py = points[i]
            d = (
                abs(dy * (px - ax) - dx * (py - ay)) / norm
                if norm
                else ((px - ax) ** 2 + (py - ay) ** 2) ** 0.5
            )
            if d > best:
                best, idx = d, i
        if idx >= 0 and best > tol:
            keep[idx] = True
            stack += [(a, idx), (idx, b)]
    return [p for p, k in zip(points, keep, strict=True) if k]


def simplify_ring(ring: list[Point], tol: float) -> list[Point]:
    """Geschlossenen Ring vereinfachen (an zwei entfernten Punkten geteilt); ohne Schlusspunkt."""
    pts = [(round(x, 6), round(y, 6)) for x, y in ring]
    if len(pts) > 1 and pts[0] == pts[-1]:
        pts = pts[:-1]
    if len(pts) < 4:
        return pts
    far = max(range(len(pts)), key=lambda i: (pts[i][0] - pts[0][0]) ** 2 + (pts[i][1] - pts[0][1]) ** 2)
    first = _simplify(pts[: far + 1], tol)
    second = _simplify([*pts[far:], pts[0]], tol)
    return [(round(x, 5), round(y, 5)) for x, y in first[:-1] + second[:-1]]


def _polygons(geometry: dict[str, Any]) -> list[Any]:
    kind, coords = geometry.get("type"), geometry.get("coordinates")
    if kind == "Polygon":
        return [coords]
    if kind == "MultiPolygon":
        return list(coords or [])
    raise ValueError(f"Geometrie {kind!r} nicht unterstützt")


def build(geojson: dict[str, Any], tol: float = TOLERANCE_DEG) -> dict[str, Any]:
    features = geojson.get("features")
    if not isinstance(features, list):
        raise ValueError("Keine GeoJSON-FeatureCollection")
    found: dict[str, list[list[Point]]] = {}
    names: dict[str, str] = {}
    for f in features:
        props = f.get("properties") or {}
        code = str(props.get("ARS") or props.get("AGS") or props.get("ars") or props.get("ags") or "")[:5]
        gf = props.get("GF", props.get("gf"))
        if code not in DISTRICTS or (gf is not None and int(gf) != LAND):
            continue
        names[code] = str(props.get("GEN") or props.get("gen") or "")
        for poly in _polygons(f["geometry"]):
            for ring in poly:
                small = simplify_ring([(float(p[0]), float(p[1])) for p in ring], tol)
                if len(small) >= 3:
                    found.setdefault(code, []).append(small)
    missing = sorted(set(DISTRICTS) - set(found))
    if missing:
        raise ValueError(f"Kreise fehlen in der Quelle: {', '.join(missing)}")
    return {
        "source": SOURCE,
        "license": LICENSE,
        "tolerance_deg": tol,
        "districts": {
            code: {
                "name": names[code] or DISTRICTS[code],
                "rings": [[list(p) for p in r] for r in found[code]],
            }
            for code in sorted(found)
        },
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("quelle", type=Path, help="GeoJSON der Kreise (WGS84)")
    ap.add_argument("ziel", type=Path, help="z. B. src/rmv_monitor/data/districts_rmv.json")
    ap.add_argument("--toleranz", type=float, default=TOLERANCE_DEG, help="Vereinfachung in Grad")
    args = ap.parse_args(argv)
    out = build(json.loads(args.quelle.read_text(encoding="utf-8")), args.toleranz)
    args.ziel.parent.mkdir(parents=True, exist_ok=True)
    args.ziel.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")) + "\n", encoding="utf-8")
    found: dict[str, Any] = out["districts"]
    n = sum(len(r) for d in found.values() for r in d["rings"])
    print(f"{len(found)} Kreise, {n} Punkte -> {args.ziel}")  # noqa: T201 (Werkzeug)
    return 0


if __name__ == "__main__":
    sys.exit(main())
