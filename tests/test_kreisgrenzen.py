"""Kreisgrenzen des RMV-Gebiets: Punkt in Fläche, mitgelieferte BKG-Datei, Erzeugungswerkzeug."""

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

from rmv_monitor import districts, gtfs

ROOT = Path(__file__).resolve().parents[1]


def _square(x0: float, y0: float, x1: float, y1: float) -> list[tuple[float, float]]:
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]


def test_locator_holes_exclaves_and_bands() -> None:
    loc = districts.DistrictLocator(
        {
            "A": [_square(0, 0, 10, 10), _square(4, 4, 6, 6), _square(20, 20, 22, 22)],  # Loch + Exklave
            "B": [_square(4, 4, 6, 6)],  # liegt im Loch von A
            "C": [],  # ohne Fläche: wird ignoriert
            "D": [[(0.0, 0.0), (1.0, 1.0)]],  # kein Ring
        },
        band=1.0,
    )
    assert loc.locate(1, 1) == "A"
    assert loc.locate(5, 5) == "B"
    assert loc.locate(21, 21) == "A"
    assert loc.locate(2, 3.0) == "A"  # genau auf einer Streifengrenze
    assert loc.locate(9.999, 9.999) == "A"
    assert loc.locate(15, 15) is None  # im Rahmen, außerhalb der Flächen
    assert loc.locate(-1, 5) is None and loc.locate(5, 99) is None
    assert districts.DistrictLocator({}).locate(0, 0) is None


@pytest.mark.parametrize(
    ("lat", "lon", "want"),
    [
        ("50.1", "8.6", (8.6, 50.1)),
        (" 50.1 ", "8.6", (8.6, 50.1)),
        ("", "", None),
        ("50,1", "8,6", None),  # Komma: kein GTFS-Format
        ("abc", "8.6", None),
        ("nan", "8.6", None),
        ("inf", "8.6", None),
        ("91", "8.6", None),
        ("50", "181", None),
        ("0", "0", None),  # Platzhalter „Nullinsel“
        ("0.0", "8.6", (8.6, 0.0)),
    ],
)
def test_parse_coord(lat: str, lon: str, want: tuple[float, float] | None) -> None:
    assert districts.parse_coord(lat, lon) == want


@pytest.mark.parametrize(
    ("place", "lon", "lat", "code"),
    [
        ("Frankfurt Hbf", 8.6625, 50.1071, "06412"),
        ("Offenbach Marktplatz", 8.7655, 50.1047, "06413"),
        ("Hanau Marktplatz", 8.9293, 50.1213, "06415"),  # kreisfrei seit 2026
        ("Gelnhausen", 9.1870, 50.2020, "06435"),
        ("Wiesbaden Hbf", 8.2437, 50.0705, "06414"),
        ("Mainz-Kastel (gehört zu Wiesbaden)", 8.2800, 50.0080, "06414"),
        ("Darmstadt", 8.6512, 49.8728, "06411"),
        ("Langen", 8.6680, 49.9890, "06438"),
        ("Bad Homburg", 8.6182, 50.2265, "06434"),
        ("Bensheim", 8.6227, 49.6809, "06431"),
        ("Gießen Bf", 8.6617, 50.5797, "06531"),
        ("Limburg", 8.0620, 50.3840, "06533"),
        ("Fulda", 9.6838, 50.5544, "06631"),
        ("Mainz Hbf (nicht RMV)", 8.2584, 50.0011, None),
        ("Aschaffenburg (Bayern)", 9.1450, 49.9740, None),
        ("Heidelberg", 8.6700, 49.4000, None),
        ("Kassel (NVV)", 9.4893, 51.3133, None),
        ("Berlin", 13.3690, 52.5250, None),
    ],
)
def test_default_locator_real_places(place: str, lon: float, lat: float, code: str | None) -> None:
    assert districts.default_locator().locate(lon, lat) == code, place


def test_data_file_matches_districts_and_names_source() -> None:
    data = json.loads(districts.DATA_FILE.read_text(encoding="utf-8"))
    assert sorted(data["districts"]) == sorted(gtfs.DISTRICTS)  # Liste und Grenzen gehören zusammen
    assert "GeoBasis-DE / BKG" in data["source"] and "dl-de/by-2-0" in data["license"]
    assert all(len(ring) >= 3 for d in data["districts"].values() for ring in d["rings"])


def test_parse_rejects_bad_files() -> None:
    with pytest.raises(ValueError, match="districts"):
        districts.parse({})
    with pytest.raises(ValueError, match="06412"):
        districts.parse({"districts": {"06412": {"name": "x"}}})


@pytest.fixture(scope="module")
def tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location("kreisgrenzen", ROOT / "tools" / "kreisgrenzen.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["kreisgrenzen"] = mod
    spec.loader.exec_module(mod)
    return mod


def _feature(ars: str, ring: list[list[float]], gf: int = 4, name: str = "") -> dict[str, object]:
    return {
        "type": "Feature",
        "properties": {"ars": ars, "gf": gf, "gen": name},
        "geometry": {"type": "MultiPolygon", "coordinates": [[ring]]},
    }


def test_tool_builds_file_from_geojson(tool: ModuleType, tmp_path: Path) -> None:
    features = []
    for i, code in enumerate(sorted(gtfs.DISTRICTS)):
        # Quadrat mit vielen Punkten fast auf einer Geraden und Schlusspunkt
        x = float(i)
        side = [[x + k / 10, 0.00002 * (k % 2)] for k in range(10)]  # Zacken < Toleranz: fallen weg
        ring = [*side, [x + 1, 0.0], [x + 1, 1.0], [x, 1.0], [x, 0.0]]
        features.append(_feature(code, ring, name=f"Kreis {i} – Ä'\""))
    features.append(_feature("06412", [[50, 50], [51, 50], [51, 51], [50, 50]], gf=2))  # Wasser: weg
    features.append(_feature("09162", [[60, 60], [61, 60], [61, 61], [60, 60]]))  # München: weg
    src = tmp_path / "krs.json"
    src.write_text(json.dumps({"type": "FeatureCollection", "features": features}), encoding="utf-8")
    out = tmp_path / "out" / "districts.json"
    assert tool.main([str(src), str(out)]) == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert sorted(data["districts"]) == sorted(gtfs.DISTRICTS)
    first = data["districts"][sorted(gtfs.DISTRICTS)[0]]
    assert first["rings"] == [[[0, 0], [1, 0], [1, 1], [0, 1]]] and first["name"] == "Kreis 0 – Ä'\""
    loc = districts.DistrictLocator(districts.parse(data))
    assert loc.locate(0.5, 0.5) == sorted(gtfs.DISTRICTS)[0] and loc.locate(50.5, 50.2) is None


def test_tool_rejects_incomplete_source(tool: ModuleType) -> None:
    with pytest.raises(ValueError, match="fehlen"):
        tool.build({"features": [_feature("06412", [[0, 0], [1, 0], [1, 1], [0, 0]])]})
    with pytest.raises(ValueError, match="FeatureCollection"):
        tool.build({"type": "x"})
