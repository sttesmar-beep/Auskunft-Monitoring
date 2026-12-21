"""Linien im Fahrplan wiederfinden (Liniennummer + Haltestellenlage) und DLID aus der Auskunft sammeln.

Anlass (21.12.2026): „Linien gesehen“ 1,3 %, weil gtfs.de Aufgabenträger (traffiQ, RMV …) statt Betreibern
nennt und die Zuordnung über den Betreibernamen deshalb kaum greift.
"""

import json
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from rmv_monitor import coverage_page, db, gtfs, hafas, metrics
from rmv_monitor.db import RunResult
from tests.helpers import DATA_DIR, TZ, dep
from tests.test_fahrplan import AG_FERN, AG_NONE, AG_OEL, AG_SWM, TODAY, make_feed

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=TZ)
FRA_LON, FRA_LAT = 8.6625, 50.1071  # Frankfurt Hbf
GI_LON, GI_LAT = 8.6617, 50.5797  # Gießen Bf


def _state(line: str, operator: str, stop_id: str = "A", from_stop: str = "Ort") -> metrics.TripState:
    return metrics.TripState(
        trip_id=f"{line}|{operator}",
        from_stop=from_stop,
        planned=NOW,
        stop_id=stop_id,
        line=line,
        direction="Ziel",
        operator=operator,
        has_rt=True,
        cancelled=False,
        max_abs_delay=0,
        source="net",
    )


def _north(lat: float, meters: float) -> float:
    return lat + meters / 110_540.0


# --- Auskunft: Lage und DLID ---


def test_hafas_reads_coordinates_and_dlid_from_real_answer() -> None:
    payload = json.loads((DATA_DIR / "stationboard_echt.json").read_text(encoding="utf-8"))
    deps = hafas.parse_payloads([payload], "X", TZ)
    assert deps and all(d.lon is not None and d.lat is not None for d in deps)
    assert all(7.5 < d.lon < 10.5 and 49.0 < d.lat < 51.5 for d in deps if d.lon and d.lat)
    with_id = [d for d in deps if d.line_id]
    assert len(with_id) >= len(deps) // 2
    assert any(d.line_id.startswith("de:rmv:") for d in with_id)
    rb37 = {d.line_id for d in deps if d.line == "RB37"}
    assert rb37 == {"de:rmv:00004300:"}


@pytest.mark.parametrize(
    ("crd", "want"),
    [
        ({"x": 8665520, "y": 50578220}, (8.66552, 50.57822)),
        ({"x": "8665520", "y": 50578220}, (None, None)),  # Text statt Zahl
        ({"x": True, "y": 50578220}, (None, None)),
        ({"x": 0, "y": 0}, (None, None)),  # Platzhalter
        ({"x": 181_000_000, "y": 50578220}, (None, None)),
        ({"y": 50578220}, (None, None)),
        ("kaputt", (None, None)),
        (None, (None, None)),
    ],
)
def test_hafas_coordinates_nasty(crd: object, want: tuple[float | None, float | None]) -> None:
    assert hafas._coord({"crd": crd} if crd is not None else {}) == want


def test_save_run_keeps_places_and_line_ids(conn: sqlite3.Connection) -> None:
    t = NOW + timedelta(minutes=5)
    a = dep(t, line="Bus 50", operator="VGF", from_stop='Platz "Am Ü"; 50%')
    b = dep(t, line="Bus 50", operator="VGF", from_stop="ohne Lage", trip="x")
    run = RunResult(
        "936433",
        NOW,
        True,
        "net",
        [
            replace(a, line_id="de:rmv:00000050:", lon=FRA_LON, lat=FRA_LAT),
            b,  # ohne Lage, ohne DLID: nichts gespeichert
        ],
    )
    db.save_run(conn, run)
    later = replace(a, line_id="de:rmv:00000051:", lon=GI_LON, lat=GI_LAT)
    db.save_run(conn, RunResult("936433", NOW + timedelta(minutes=10), True, "net", [later]))
    assert db.load_places(conn) == {("936433", 'Platz "Am Ü"; 50%'): (GI_LON, GI_LAT)}  # neueste Lage gilt
    assert db.load_line_ids(conn) == {("VGF", "Bus 50"): ["de:rmv:00000050:", "de:rmv:00000051:"]}


def test_load_before_schema_9_is_empty() -> None:
    old = sqlite3.connect(":memory:")
    assert db.load_places(old) == {} and db.load_line_ids(old) == {}


# --- Fahrplan: welche Linie hält wo ---


def test_feed_keeps_lines_per_stop(tmp_path: Path) -> None:
    _rows, info = gtfs.read_feed(make_feed(tmp_path / "k.zip", short=True), TODAY)
    assert info.stop_lines == (
        gtfs.StopLine(GI_LON, GI_LAT, AG_NONE, "X 99", 1),  # T8
        gtfs.StopLine(GI_LON, GI_LAT, AG_SWM, "50", 1),  # T1; T2 endet in GI (Ankunft)
        gtfs.StopLine(GI_LON, GI_LAT, AG_OEL, "Ölmühlen-Express", 1),  # T3
        gtfs.StopLine(FRA_LON, FRA_LAT, AG_FERN, "ICE 11", 1),  # T7
        gtfs.StopLine(FRA_LON, FRA_LAT, AG_SWM, "50", 2),  # T1, T2 (Abfahrten am Stichtag je Lage)
        gtfs.StopLine(FRA_LON, FRA_LAT, AG_OEL, "Ölmühlen-Express", 1),  # T5; T3 ohne Einstieg zählt nicht
    )
    _rows, info = gtfs.read_feed(make_feed(tmp_path / "d.zip"), TODAY)
    assert info.stop_lines == ()  # DHID ohne Koordinaten: nichts zum Wiederfinden


def test_store_and_load_stop_lines(tmp_path: Path, conn: sqlite3.Connection) -> None:
    rows, info = gtfs.read_feed(make_feed(tmp_path / "k.zip", short=True), TODAY)
    gtfs.store(conn, rows, info, "test", NOW)
    stored = gtfs.load(conn)
    assert stored is not None and stored.stop_lines == sorted(info.stop_lines)
    gtfs.store(conn, rows, replace(info, stop_lines=()), "test", NOW)
    assert gtfs.load(conn).stop_lines == []  # type: ignore[union-attr]  # ersetzt, nicht angehängt


# --- Abgleich ---


def test_line_operators_by_number_and_distance() -> None:
    places = {
        ("A", "Hbf"): (FRA_LON, _north(FRA_LAT, 250)),  # 250 m vom Fahrplan-Halt
        ("B", "weit"): (FRA_LON, _north(FRA_LAT, 400)),  # zu weit
        ("C", "Gießen"): (GI_LON, GI_LAT),
        ("D", "schräg"): (FRA_LON + 250 / 71_400, _north(FRA_LAT, 250)),  # je 250 m nach Nord und Ost: 354 m
        ("E", "Nebenhalt"): (FRA_LON, _north(FRA_LAT, -100)),
    }
    stop_lines = [
        gtfs.StopLine(FRA_LON, FRA_LAT, "traffiQ", "50"),
        gtfs.StopLine(FRA_LON, FRA_LAT, "traffiQ", "51"),
        gtfs.StopLine(FRA_LON, FRA_LAT, "traffiQ", "U4"),
        gtfs.StopLine(GI_LON, GI_LAT, "SW GI-direkt", "50"),  # gleiche Nummer, andere Stadt
        gtfs.StopLine(GI_LON, GI_LAT, "VGO", "GI-21"),
    ]
    states = [
        _state("Bus 50", "VGF", "A", "Hbf"),
        _state("Bus 50", "ICB", "E", "Nebenhalt"),  # zweiter Betreiber derselben Linie, anderer Ort
        _state("Bus 51", "VGF", "D", "schräg"),  # 354 m: nicht wiedergefunden
        _state("Bus 51", "VGF", "B", "weit"),  # 400 m: nicht wiedergefunden
        _state("U 4", "VGF", "A", "Hbf"),
        _state("BusGI-21", "VGO Gießen", "C", "Gießen"),
        _state("Bus 99", "VGF", "A", "Hbf"),  # gibt es dort nicht
        _state("Bus 50", "VGF", "Z", "unbekannte Lage"),
        _state("Bus 50", "", "C", "Gießen"),  # ohne Betreiber
    ]
    got = metrics.line_operators(states, places, stop_lines)
    assert got == {
        ("VGO", "GI-21"): frozenset({"VGO Gießen"}),
        ("traffiQ", "50"): frozenset({"ICB", "VGF"}),
        ("traffiQ", "U4"): frozenset({"VGF"}),
    }
    assert list(got) == sorted(got)
    assert metrics.line_operators([], places, stop_lines) == {}
    assert metrics.line_operators(states, {}, stop_lines) == {}


def test_coverage_counts_whole_line_and_derives_operator() -> None:
    volume = [
        gtfs.Volume("traffiQ", "50", "06412", 100),
        gtfs.Volume("traffiQ", "50", "06438", 20),  # dieselbe Linie im Nachbarkreis zählt mit
        gtfs.Volume("traffiQ", "51", "06412", 80),  # nicht gesehen
        gtfs.Volume("VGO", "GI-21", "06531", 40),
        gtfs.Volume("VGO", "GI-22", "06531", 10),  # VGO eindeutig -> Betreiber gemessen
    ]
    line_ops = {
        ("traffiQ", "50"): frozenset({"VGF", "ICB"}),
        ("VGO", "GI-21"): frozenset({"VGO Gießen"}),
    }
    states = [_state("Bus 50", "VGF"), _state("Bus 50", "ICB"), _state("BusGI-21", "VGO Gießen")]
    matches = metrics.match_agencies(
        ["traffiQ", "VGO"], {"VGF", "ICB", "VGO Gießen"}, {}, gtfs.IGNORE, line_ops
    )
    assert matches["traffiQ"].operator is None and matches["traffiQ"].via_lines == ("ICB", "VGF")
    assert matches["VGO"].operator == "VGO Gießen" and matches["VGO"].via_lines == ("VGO Gießen",)
    cov = metrics.feed_coverage(volume, matches, states, frozenset(), gtfs.DISTRICTS, line_ops)
    assert (cov.total.departures, cov.total.line_covered, cov.total.op_covered) == (250, 160, 170)
    lines = {(r.agency, r.line): r for r in cov.lines}
    assert lines[("traffiQ", "50")].operator == "ICB, VGF" and lines[("traffiQ", "50")].seen
    assert not lines[("traffiQ", "51")].measured  # Betreiber unbekannt (traffiQ hat mehrere)
    assert lines[("VGO", "GI-22")].measured and not lines[("VGO", "GI-22")].seen
    # ohne Abgleich wie bisher: nichts erkannt
    old = metrics.feed_coverage(
        volume, metrics.match_agencies(["traffiQ", "VGO"], {"VGF"}, {}), states, frozenset(), gtfs.DISTRICTS
    )
    assert old.total.line_covered == old.total.op_covered == 0


def test_manual_mapping_still_wins() -> None:
    line_ops = {("RMV", "X40"): frozenset({"ALV Vogelsberg"})}
    m = metrics.match_agencies(["RMV"], set(), {"RMV": gtfs.IGNORE}, gtfs.IGNORE, line_ops)["RMV"]
    assert m.ignored and m.operator is None and m.via_lines == ("ALV Vogelsberg",)
    cov = metrics.feed_coverage(
        [gtfs.Volume("RMV", "X40", "06535", 30)], {"RMV": m}, [], frozenset(), gtfs.DISTRICTS, line_ops
    )
    assert cov.excluded == 30 and cov.total.departures == 0


def test_page_texts_for_matches() -> None:
    def m(op: str | None, via: tuple[str, ...] = (), manual: bool = False) -> metrics.AgencyMatch:
        return metrics.AgencyMatch("SW GI-direkt", op, manual, False, via)

    assert coverage_page._how(m("MIT.BUS", ("MIT.BUS",))) == "über Linien"
    assert coverage_page._how(m("SW GI direkt GmbH")) == "gleicher Name"
    assert coverage_page._how(m("X", manual=True)) == "von Hand"
    assert coverage_page._how(m(None, ("A", "B"))) == "mehrere (über Linien)"
    assert coverage_page._how(m(None)) == "keine"
    assert coverage_page._auto_text(m(None, ("A", "B"))) == "mehrere: A, B"
    assert coverage_page._auto_text(None) == coverage_page._auto_text(m(None)) == "–"


def test_migration_from_schema_8(tmp_path: Path) -> None:
    path = tmp_path / "alt.sqlite"
    old = sqlite3.connect(path)
    for v in range(1, 9):
        old.executescript(db._MIGRATIONS[v])
    old.execute("PRAGMA user_version = 8")
    old.commit()
    old.close()
    with db.opened(path) as conn:
        assert db.has_table(conn, "places") and db.has_table(conn, "gtfs_stop_lines")
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION >= 9


# --- ausgeblendete Betreiber (Fehler aus der Prüfung am 21.12.2026) ---


def test_hidden_operator_lines_leave_the_base() -> None:
    """Linien, die nur ausgeblendete Betreiber fahren, zählen nicht zur Grundgesamtheit – auch wenn der
    Aufgabenträger (traffiQ) Linien mehrerer Betreiber bündelt. Vorher: 200 Abfahrten, 100 gesehen, 0 nicht
    gezählt, weil der Abgleich nur die angezeigten Fahrten kannte."""
    places = {("A", "Ort"): (FRA_LON, FRA_LAT)}
    stop_lines = [
        gtfs.StopLine(FRA_LON, FRA_LAT, "traffiQ", "50"),
        gtfs.StopLine(FRA_LON, FRA_LAT, "traffiQ", "61"),
    ]
    volume = [
        gtfs.Volume("traffiQ", "50", "06412", 100),
        gtfs.Volume("traffiQ", "61", "06412", 100),
        gtfs.Volume("traffiQ", "62", "06412", 10),  # nirgends gesehen: bleibt drin
    ]
    hidden = frozenset({"Randbetrieb"})
    everything = [
        _state("Bus 50", "VGF"),
        _state("Bus 61", "Randbetrieb"),
        _state("Bus 62", "Randbetrieb", "B"),
    ]
    shown = [s for s in everything if s.operator not in hidden]
    line_ops = metrics.line_operators(everything, places, stop_lines)  # Abgleich über alle Fahrten
    matches = metrics.match_agencies(["traffiQ"], {"VGF", "Randbetrieb"}, {}, gtfs.IGNORE, line_ops)
    cov = metrics.feed_coverage(volume, matches, shown, hidden, gtfs.DISTRICTS, line_ops)
    assert (cov.total.departures, cov.total.line_covered, cov.excluded) == (110, 100, 100)
    # gemischt (ein Betreiber sichtbar) zählt weiter, ausgeblendete einbeziehen = alles zählt
    mixed = {("traffiQ", "61"): frozenset({"Randbetrieb", "VGF"})}
    cov = metrics.feed_coverage(volume[1:2], matches, shown, hidden, gtfs.DISTRICTS, mixed)
    assert (cov.total.departures, cov.total.line_covered, cov.excluded) == (100, 100, 0)
    cov = metrics.feed_coverage(volume, matches, everything, frozenset(), gtfs.DISTRICTS, line_ops)
    assert (cov.total.departures, cov.total.line_covered, cov.excluded) == (210, 200, 0)


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_page_leaves_out_lines_of_hidden_operators(cfg, conn: sqlite3.Connection, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    from rmv_monitor import operators
    from tests.test_dashboard import _app

    now = datetime.now(TZ)
    rows, info = gtfs.read_feed(make_feed(tmp_path / "k.zip", short=True), TODAY)
    gtfs.store(conn, rows, info, "test.zip", now)
    t = now - timedelta(minutes=50)
    deps = [
        replace(dep(t, line="Bus 50", operator="SWM", stop_id=cfg.stops[0].id), lon=GI_LON, lat=GI_LAT),
        replace(
            dep(t, line="Ölmühlen-Express", operator="Versteckt AG", stop_id=cfg.stops[0].id, trip="o"),
            lon=GI_LON,
            lat=GI_LAT,
        ),
    ]
    db.save_run(conn, RunResult(cfg.stops[0].id, now - timedelta(hours=1), True, "net", deps))
    operators.hide(conn, "Versteckt AG", "", now)
    conn.commit()
    at = _app("abdeckung")
    assert not at.exception, at.exception
    oel = sum(r.departures for r in rows if r.agency == AG_OEL)
    assert oel > 0
    assert any(f"Nicht gezählt: {oel} Abfahrten" in c.value for c in at.caption), [
        c.value for c in at.caption
    ]
