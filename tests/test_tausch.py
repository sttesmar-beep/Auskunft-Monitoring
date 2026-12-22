"""Haltestellen tauschen: Optimieren prüft Betreiber und Linien, gemeinsam weglassbar, Vorschläge neuer
Haltestellen aus dem Fahrplan und Tauschpaare.

Gegenproben: eigene Linie = nicht ersetzbar, gegenseitige Abdeckung, schrittweise Vorschläge ohne doppelte
Linien, Kreisfilter, schon abgefragte Haltestellen, Fahrplan ohne Namen (vor Schema 11 eingelesen).
"""

import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from rmv_monitor import coverage_page, db, gtfs, metrics, stops
from rmv_monitor.config import Config
from rmv_monitor.db import RunResult
from tests.helpers import TZ, dep
from tests.test_fahrplan import AG_FERN, AG_OEL, AG_SWM, TODAY, make_feed
from tests.test_linien import FRA_LAT, FRA_LON, GI_LAT, GI_LON, NOW, _state

DA, OF = "06411", "06413"


def _sl(lon: float, lat: float, agency: str, line: str) -> gtfs.StopLine:
    return gtfs.StopLine(lon, lat, agency, line)


def _sn(lon: float, lat: float, name: str, district: str = DA) -> gtfs.StopName:
    return gtfs.StopName(lon, lat, name, district)


# Zwei Steige „Luisenplatz“ (zusammen 3 Linien), „Schloss“ (2, eine davon auch am Luisenplatz),
# „Ärztehaus“ in Offenbach (1), „Ziel“ mit nur gesehenen Linien.
STOP_LINES = [
    _sl(1.0, 1.0, "HEAG", "L"),
    _sl(1.0, 1.0, "HEAG", "4"),
    _sl(1.1, 1.0, "HEAG", "5"),  # zweiter Steig
    _sl(2.0, 2.0, "HEAG", "5"),
    _sl(2.0, 2.0, "DADINA", "K55"),
    _sl(3.0, 3.0, "OVB", "101"),
    _sl(4.0, 4.0, "HEAG", "gesehen"),
    _sl(9.0, 9.0, "HEAG", "4"),  # ohne Namen: zählt nicht
]
STOP_NAMES = [
    _sn(1.0, 1.0, "Darmstadt Luisenplatz"),
    _sn(1.1, 1.0, "Darmstadt Luisenplatz"),
    _sn(2.0, 2.0, 'Schloss "Süd"; 50%'),
    _sn(3.0, 3.0, "Ärztehaus", OF),
    _sn(4.0, 4.0, "Ziel"),
]
UNSEEN = {
    ("HEAG", "L"): 300,
    ("HEAG", "4"): 200,
    ("HEAG", "5"): 100,
    ("DADINA", "K55"): 50,
    ("OVB", "101"): 900,
}


def test_suggest_stops_step_by_step() -> None:
    out = metrics.suggest_stops(STOP_LINES, STOP_NAMES, UNSEEN)
    assert [(s.name, len(s.new_lines), s.departures) for s in out] == [
        ("Darmstadt Luisenplatz", 3, 600),  # beide Steige zusammen
        ("Ärztehaus", 1, 900),  # gleich viele neue Linien wie Schloss (nur K55): mehr Abfahrten zuerst
        ('Schloss "Süd"; 50%', 1, 50),  # Linie 5 bringt schon der Luisenplatz
    ]
    assert out[0].new_lines == (("HEAG", "L"), ("HEAG", "4"), ("HEAG", "5"))  # meiste Abfahrten zuerst
    assert out[0].district == DA and out[1].district == OF
    every = [k for s in out for k in s.new_lines]
    assert len(every) == len(set(every))  # keine Linie doppelt


def test_suggest_stops_filters() -> None:
    only_da = metrics.suggest_stops(STOP_LINES, STOP_NAMES, UNSEEN, district=DA)
    assert [s.name for s in only_da] == ["Darmstadt Luisenplatz", 'Schloss "Süd"; 50%']
    skip = metrics.suggest_stops(STOP_LINES, STOP_NAMES, UNSEEN, skip_names=["  darmstadt LUISENPLATZ "])
    assert skip[0].name == 'Schloss "Süd"; 50%' and len(skip[0].new_lines) == 2
    assert len(metrics.suggest_stops(STOP_LINES, STOP_NAMES, UNSEEN, limit=1)) == 1
    comma = metrics.suggest_stops(STOP_LINES, STOP_NAMES, UNSEEN, skip_names=["Darmstadt, Luisenplatz"])
    assert "Darmstadt Luisenplatz" not in [s.name for s in comma]  # Satzzeichen egal
    near = metrics.suggest_stops(STOP_LINES, STOP_NAMES, UNSEEN, skip_places=[(1.05, 1.0)])
    assert "Darmstadt Luisenplatz" not in [s.name for s in near]  # gemessener Ort in der Mitte der Steige
    assert [
        s.name for s in metrics.suggest_stops(STOP_LINES, STOP_NAMES, UNSEEN, skip_places=[(5.0, 5.0)])
    ] == [s.name for s in metrics.suggest_stops(STOP_LINES, STOP_NAMES, UNSEEN)]
    assert metrics.suggest_stops(STOP_LINES, STOP_NAMES, {}) == []
    assert metrics.suggest_stops(STOP_LINES, [], UNSEEN) == []  # Fahrplan vor Schema 11: keine Namen


def test_suggest_stops_tie_by_name() -> None:
    lines = [_sl(1, 1, "A", "1"), _sl(2, 2, "A", "2")]
    names = [_sn(1, 1, "Zeil"), _sn(2, 2, "Ärztehaus")]
    out = metrics.suggest_stops(lines, names, {("A", "1"): 5, ("A", "2"): 5})
    assert [s.name for s in out] == ["Ärztehaus", "Zeil"]  # Gleichstand: nach Name (Ä wie A)


def test_spare_stops_with_lines() -> None:
    states = [
        _state("50", "VGF", "A"),
        _state("51", "VGF", "A"),
        _state("50", "VGF", "B"),
        _state("Bus 51", "VGF", "C"),  # „Bus 51“ = „51“
        _state("60", "VGF", "D"),  # eigene Linie 60
    ]
    assert metrics.spare_stops(states, ["B", "C", "D", "A", "leer"]) == ["B", "C"]
    assert metrics.spare_stops(states, ["A", "B", "C"]) == ["A"]  # danach haben B und C je eine Linie allein
    rows = {r.stop_id: r for r in metrics.stop_coverage(states, 1, ["A", "B", "C", "D"])}
    table = {r["Haltestelle"]: r["Bewertung"] for r in coverage_page.stop_rows(list(rows.values()), {}, {})}
    assert table["D"] == coverage_page.SHARED  # Betreiber auch anderswo, aber eigene Linie
    assert table["A"] == coverage_page.REPLACEABLE


def test_feed_keeps_stop_names(tmp_path: Path, conn: sqlite3.Connection) -> None:
    rows, info = gtfs.read_feed(make_feed(tmp_path / "k.zip", short=True), TODAY)
    assert info.stop_names == (
        gtfs.StopName(GI_LON, GI_LAT, 'Halt, "gemein"', "06531"),
        gtfs.StopName(FRA_LON, FRA_LAT, 'Halt, "gemein"', "06412"),
    )
    assert {(n.lon, n.lat) for n in info.stop_names} == {(s.lon, s.lat) for s in info.stop_lines}
    gtfs.store(conn, rows, info, "test", NOW)
    stored = gtfs.load(conn)
    assert stored is not None and stored.stop_names == sorted(info.stop_names)
    gtfs.store(conn, rows, replace(info, stop_names=()), "test", NOW)
    assert gtfs.load(conn).stop_names == []  # type: ignore[union-attr]  # ersetzt, nicht angehängt


def test_load_before_schema_11(tmp_path: Path) -> None:
    path = tmp_path / "alt.sqlite"
    old = sqlite3.connect(path)
    for v in range(1, 11):
        old.executescript(db._MIGRATIONS[v])
    old.execute("PRAGMA user_version = 10")
    old.execute("INSERT INTO gtfs_meta VALUES ('day', '2027-01-13'), ('imported_ts', '2026-12-21T10:00:00Z')")
    old.commit()
    old.row_factory = sqlite3.Row
    stored = gtfs.load(old)  # nur lesend, altes Schema (Prüfung beim Update)
    assert stored is not None and stored.stop_names == []
    old.close()
    with db.opened(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
        cols = [r[1] for r in conn.execute("PRAGMA table_info(gtfs_stop_names)")]
        assert cols == ["lon", "lat", "name", "district"]


def test_suggestion_and_swap_rows() -> None:
    sugg = metrics.suggest_stops(STOP_LINES, STOP_NAMES, UNSEEN)
    rows = coverage_page.suggestion_rows(sugg)
    assert rows[0] == {
        "Nr.": 1,
        "Haltestelle (Fahrplan)": "Darmstadt Luisenplatz",
        "Kreis": "Darmstadt",
        "erstmals gemessen": "–",
        "stärkt (dünn)": "–",
        "neue Linien": 3,
        "Linien": "L (HEAG), 4 (HEAG), 5 (HEAG)",
        "Abfahrten/Tag dieser Linien": 600,
    }
    swap = coverage_page.swap_rows(["Alt A", "Alt B"], sugg[:1], {"a": 12.5}, ["a", "b"])
    assert swap == [
        {
            "weglassen": "Alt A",
            "Ø Messdauer s": 12.5,
            "verliert": "0 Betreiber, 0 Linien",
            "dafür neu": "Darmstadt Luisenplatz",
            "Kreis": "Darmstadt",
            "gewinnt": "+3 Linien",
        }
    ]  # nur so viele Paare, wie es Vorschläge gibt
    one = coverage_page.swap_rows(["X"], sugg[2:], {}, ["x"])
    assert one[0]["gewinnt"] == "+1 Linie" and one[0]["Ø Messdauer s"] is None


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_page_optimize_with_suggestions(tmp_path: Path, conn: sqlite3.Connection) -> None:
    from tests.test_dashboard import _app

    rows, info = gtfs.read_feed(make_feed(tmp_path / "k.zip", short=True), TODAY)
    gtfs.store(conn, rows, info, "test", datetime.now(NOW.tzinfo))
    conn.commit()
    at = _app("abdeckung")
    assert not at.exception, at.exception
    text = " ".join(m.value for m in at.markdown)
    assert "4. Neue Haltestelle" in text and "5. Tauschpaare" in text
    frames = [f.value for f in at.dataframe]
    sugg = next(f for f in frames if "Haltestelle (Fahrplan)" in f.columns)
    assert set(sugg["Haltestelle (Fahrplan)"]) == {'Halt, "gemein"'}
    lines = " ".join(sugg["Linien"])
    for agency in (AG_SWM, AG_OEL, AG_FERN):
        assert f"({agency})" in lines
    assert {"erstmals gemessen", "stärkt (dünn)"} <= set(sugg.columns)
    assert at.radio(key="cov_suggest_order").value == coverage_page.BY_DATA  # Standard
    at.radio(key="cov_suggest_order").set_value(coverage_page.BY_LINES).run()
    assert not at.exception, at.exception
    at.selectbox(key="cov_suggest_district").set_value("06531").run()  # nur Gießen
    assert not at.exception, at.exception
    sugg = next(f.value for f in at.dataframe if "Haltestelle (Fahrplan)" in f.value.columns)
    assert set(sugg["Kreis"]) == {gtfs.DISTRICTS["06531"]}


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_page_optimize_without_names(tmp_path: Path, conn: sqlite3.Connection) -> None:
    from tests.test_dashboard import _app

    rows, info = gtfs.read_feed(make_feed(tmp_path / "k.zip", short=True), TODAY)
    gtfs.store(conn, rows, replace(info, stop_names=()), "test", datetime.now(NOW.tzinfo))
    conn.commit()
    at = _app("abdeckung")
    assert not at.exception, at.exception
    assert any("Fahrplan (neu) einlesen" in i.value for i in at.info)


@pytest.mark.parametrize(
    ("raw", "clean"),
    [
        ("NGießen", "Gießen"),
        ("VLich", "Lich"),
        ("Alsfeld Krankenhaus Nxxx", "Alsfeld Krankenhaus"),
        (
            "Gießen Alter Friedhof Vsteinbach",
            "Gießen Alter Friedhof Vsteinbach",
        ),  # nicht von „Nord“ zu trennen
        ("Ahrdt (null) Nxxx", "Ahrdt"),
        ("Nidda Bahnhof", "Nidda Bahnhof"),  # echtes N am Anfang bleibt
        ("Vilbel Nord", "Vilbel Nord"),  # „Nord“: Großbuchstabe danach, kein Richtungskürzel
        ("NVV", "NVV"),
        ("Frankfurt(Main)Hbf", "Frankfurt(Main)Hbf"),
        ("  ", ""),
    ],
)
def test_clean_stop_name(raw: str, clean: str) -> None:
    assert metrics.clean_stop_name(raw) == clean


def test_suggest_stops_counts_platforms_nearby() -> None:
    lat = 50.0
    near = lat + 150 / 110_540  # 150 m nördlich: gehört zur selben Tafel
    far = lat + 400 / 110_540  # 400 m: eigene Haltestelle
    lines = [_sl(8.0, lat, "DB", "RB1"), _sl(8.0, near, "VGF", "30"), _sl(8.0, far, "VGF", "31")]
    names = [_sn(8.0, lat, "Bahnhof"), _sn(8.0, near, "NBahnhof Bussteig 2"), _sn(8.0, far, "Weit weg")]
    unseen = {("DB", "RB1"): 10, ("VGF", "30"): 50, ("VGF", "31"): 5}
    out = metrics.suggest_stops(lines, names, unseen)
    assert [(s.name, s.new_lines) for s in out] == [
        ("Bahnhof", (("VGF", "30"), ("DB", "RB1"))),  # Steig in 150 m zählt mit; Gleichstand mit dem Steig
        ("Weit weg", (("VGF", "31"),)),
    ]
    narrow = metrics.suggest_stops(lines, names, unseen, radius_m=100)
    assert [s.name for s in narrow] == ["Bahnhof Bussteig 2", "Bahnhof", "Weit weg"]  # Name bereinigt


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_page_skips_measured_places(tmp_path: Path, cfg: Config, conn: sqlite3.Connection) -> None:
    """Gemessener Abfahrtsort an der Stelle von Gießen: dort nichts vorschlagen (auch bei anderem Namen)."""
    from tests.test_dashboard import _app

    now = datetime.now(TZ)
    rows, info = gtfs.read_feed(make_feed(tmp_path / "k.zip", short=True), TODAY)
    gtfs.store(conn, rows, info, "test", now)
    d = replace(
        dep(now + timedelta(minutes=5), line="Z 999", stop_id=cfg.stops[0].id), lon=GI_LON, lat=GI_LAT
    )
    db.save_run(conn, RunResult(cfg.stops[0].id, now, True, "net", [d]))
    conn.commit()
    at = _app("abdeckung")
    sugg = next(f.value for f in at.dataframe if "Haltestelle (Fahrplan)" in f.value.columns)
    assert gtfs.DISTRICTS["06531"] not in set(sugg["Kreis"])  # Gießen fehlt, Frankfurt bleibt
    assert gtfs.DISTRICTS["06412"] in set(sugg["Kreis"])


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_page_suggests_place_of_deleted_stop(tmp_path: Path, cfg: Config, conn: sqlite3.Connection) -> None:
    """Gelöschte Haltestelle in Gießen wird nicht mehr gemessen: dort wieder etwas vorschlagen."""
    from tests.test_dashboard import _app

    now = datetime.now(TZ)
    rows, info = gtfs.read_feed(make_feed(tmp_path / "k.zip", short=True), TODAY)
    gtfs.store(conn, rows, info, "test", now)
    d = replace(dep(now + timedelta(minutes=5), line="Z 999", stop_id="3008881"), lon=GI_LON, lat=GI_LAT)
    db.save_run(conn, RunResult("3008881", now, True, "net", [d]))
    gone = stops.add_stop(conn, "Gießen alt", now)
    stops.set_hafas_id(conn, gone.rowid, "3008881", now)
    stops.delete_stop(conn, gone.rowid, now)
    conn.commit()
    at = _app("abdeckung")
    assert not at.exception, at.exception
    sugg = next(f.value for f in at.dataframe if "Haltestelle (Fahrplan)" in f.value.columns)
    assert gtfs.DISTRICTS["06531"] in set(sugg["Kreis"])


# --- Reihenfolge „gültige Daten“: erst nie gemessene, dann dünne Betreiber/ITCS, dann Linien ---


def _sld(lon: float, lat: float, agency: str, line: str, deps: int) -> gtfs.StopLine:
    return gtfs.StopLine(lon, lat, agency, line, deps)


GOAL_LINES = [
    *(_sld(1.0, 1.0, "HEAG", str(i), 50) for i in range(1, 6)),  # Großknoten: 5 neue Linien, Betreiber ok
    _sld(2.0, 2.0, "FG", "R1", 8),  # nie gemessen, rms-RBL
    _sld(3.0, 3.0, "SWG", "M1", 40),  # an 1 Haltestelle gemessen (dünn), Linie schon gesehen
    _sld(4.0, 4.0, "Neu", "E1", 5),  # nie gemessen, ohne rms-RBL
    _sld(5.0, 5.0, "SWG", "M1", 40),  # zweiter Ort für SWG: nach „Mitte“ nicht mehr dünn
]
GOAL_NAMES = [
    _sn(1.0, 1.0, "Großknoten"),
    _sn(2.0, 2.0, "Rand"),
    _sn(3.0, 3.0, "Mitte"),
    _sn(4.0, 4.0, "Ecke"),
    _sn(5.0, 5.0, "Zweite Mitte"),
]
GOAL_UNSEEN = {**{("HEAG", str(i)): 100 for i in range(1, 6)}, ("FG", "R1"): 20, ("Neu", "E1"): 10}
GOALS = metrics.SuggestGoals(
    targets={
        **{("HEAG", str(i)): ("HEAG",) for i in range(1, 6)},
        ("FG", "R1"): ("Frieda Gass", "ITCS Nord"),
        ("SWG", "M1"): ("SWG",),
        ("Neu", "E1"): ("Neu & Co",),
    },
    gaps={
        "Frieda Gass": metrics.Gap(0, 0.0, True),
        "ITCS Nord": metrics.Gap(0, 0.0, True),
        "SWG": metrics.Gap(1, 100.0, False),
        "Neu & Co": metrics.Gap(0, 0.0, False),
    },
)


def test_suggest_by_valid_data() -> None:
    out = metrics.suggest_stops(GOAL_LINES, GOAL_NAMES, GOAL_UNSEEN, goals=GOALS)
    assert [s.name for s in out] == ["Rand", "Ecke", "Mitte", "Großknoten"]
    rand, ecke, mitte, knoten = out
    assert rand.new_targets == ("Frieda Gass", "ITCS Nord") and rand.thin_targets == ()
    assert ecke.new_targets == ("Neu & Co",)
    assert mitte.new_targets == () and mitte.thin_targets == ("SWG",) and mitte.new_lines == ()
    assert knoten.new_targets == knoten.thin_targets == () and len(knoten.new_lines) == 5
    # „Zweite Mitte“ fehlt: SWG hat nach „Mitte“ 2 Haltestellen und 140 Fahrten/Tag, nichts Neues mehr
    plain = metrics.suggest_stops(GOAL_LINES, GOAL_NAMES, GOAL_UNSEEN)  # Reihenfolge „neue Linien“
    assert [s.name for s in plain] == ["Großknoten", "Rand", "Ecke"]
    assert all(s.new_targets == s.thin_targets == () for s in plain)


def test_suggest_rms_before_count() -> None:
    """Ein nie gemessener Betreiber mit rms-RBL schlägt drei ohne; in der Liste steht rms-RBL vorn."""
    lines = [
        _sld(1.0, 1.0, "A", "1", 5),
        _sld(1.0, 1.0, "B", "1", 5),
        _sld(1.0, 1.0, "C", "1", 5),
        _sld(2.0, 2.0, "Z", "1", 5),
    ]
    names = [_sn(1.0, 1.0, "Drei ohne"), _sn(2.0, 2.0, "Einer mit")]
    goals = metrics.SuggestGoals(
        {
            ("A", "1"): ("Anna",),
            ("B", "1"): ("Berta",),
            ("C", "1"): ("Cäsar",),
            ("Z", "1"): ("Zeta", "Alpha"),
        },
        {
            "Anna": metrics.Gap(0, 0.0, False),
            "Berta": metrics.Gap(0, 0.0, False),
            "Cäsar": metrics.Gap(0, 0.0, False),
            "Zeta": metrics.Gap(0, 0.0, True),
            "Alpha": metrics.Gap(0, 0.0, False),
        },
    )
    out = metrics.suggest_stops(lines, names, {}, goals=goals)
    assert [s.name for s in out] == ["Einer mit", "Drei ohne"]
    assert out[0].new_targets == ("Zeta", "Alpha")  # rms-RBL zuerst, dann nach Name
    assert out[1].new_targets == ("Anna", "Berta", "Cäsar")


def test_suggest_thin_by_trips_until_threshold() -> None:
    """Dünn wegen weniger Fahrten: zählt, bis die Abfahrten laut Fahrplan die Schwelle erreichen."""
    lines = [_sld(float(i), 1.0, "K", "1", 12) for i in range(1, 5)]
    names = [_sn(float(i), 1.0, f"Ort {i}") for i in range(1, 5)]
    goals = metrics.SuggestGoals({("K", "1"): ("Klein",)}, {"Klein": metrics.Gap(3, 10.0, False)}, 2, 30.0)
    out = metrics.suggest_stops(lines, names, {}, goals=goals)
    assert [s.name for s in out] == ["Ort 1", "Ort 2"]  # 10 -> 22 -> 34 Fahrten/Tag: danach ok
    assert all(s.thin_targets == ("Klein",) for s in out)


def test_gain_text() -> None:
    s = metrics.StopSuggestion("X", DA, (("A", "1"),), 5, ("Frieda Gass", "ITCS Nord"), ("SWG",))
    assert coverage_page.gain_text(s) == "2 erstmals, stärkt 1, +1 Linie"
    assert coverage_page.gain_text(metrics.StopSuggestion("Y", DA, (), 0)) == "–"


def _row(key: str, stops: int, per_day: float) -> metrics.CoverageRow:
    return metrics.CoverageRow(
        key, tuple(f"s{i}" for i in range(stops)), metrics.summarize(key, []), per_day, 0, None
    )


def test_suggest_goals_from_feed() -> None:
    from rmv_monitor import operators

    stroh = "Stroh Bus-Verkehrs GmbH, Offenbach"  # Komma im Namen bleibt ein Betreiber

    def line(agency: str, ln: str, op: str | None) -> metrics.LineCoverage:
        return metrics.LineCoverage(agency, ln, op, 10, False, False)

    cov = metrics.FeedCoverage(
        total=metrics.FeedShare("RMV-Gebiet", 0, 0, 0),
        districts=[],
        agencies=[],
        lines=[
            line("traffiQ", "U4", "traffiQ"),  # wiedergefunden (line_ops: VGF) geht vor der Zuordnung
            line("HEAG", "L", "HEAG"),
            line("X", "9", None),  # ohne Entsprechung: kein Ziel
            line("Hid", "1", None),  # nur ausgeblendeter Betreiber
            line("Stroh", "30", stroh),
        ],
        excluded=0,
    )
    stored = gtfs.Stored([], TODAY, NOW, "test", (), [])
    feed = coverage_page.FeedData(
        stored,
        {},
        set(),
        {("traffiQ", "U4"): frozenset({"VGF"}), ("Hid", "1"): frozenset({"Versteckt"})},
        cov,
    )
    view = operators.OperatorView(
        hidden=frozenset({"Versteckt"}),
        systems={"VGF": ("Nord",), "HEAG": ("Süd",), stroh: ("Nord",), "Versteckt": ("Süd",)},
        rms={"Nord": True, "Süd": False},
    )
    goals = coverage_page.suggest_goals(
        feed,
        [_row("VGF", 1, 100.0), _row("HEAG", 3, 200.0)],
        [_row("Nord", 1, 100.0), _row("Süd", 3, 200.0)],
        view,
        view.hidden,
        2,
        30.0,
    )
    assert goals.targets == {
        ("traffiQ", "U4"): ("VGF", "ITCS Nord"),
        ("HEAG", "L"): ("HEAG", "ITCS Süd"),
        ("Stroh", "30"): (stroh, "ITCS Nord"),
    }
    assert goals.gaps == {
        "VGF": metrics.Gap(1, 100.0, True),
        "ITCS Nord": metrics.Gap(1, 100.0, True),
        stroh: metrics.Gap(0, 0.0, True),
    }
    assert (goals.min_stops, goals.min_per_day) == (2, 30.0)


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_page_order_switch(tmp_path: Path, conn: sqlite3.Connection) -> None:
    """Zugeordneter, nie gemessener Betreiber steht unter „erstmals gemessen“ – nur bei „gültige Daten“."""
    from tests.test_dashboard import _app

    rows, info = gtfs.read_feed(make_feed(tmp_path / "k.zip", short=True), TODAY)
    now = datetime.now(NOW.tzinfo)
    gtfs.store(conn, rows, info, "test", now)
    gtfs.save_mapping(conn, {AG_FERN: "Fern & Co"}, now)
    conn.commit()
    at = _app("abdeckung")
    assert not at.exception, at.exception

    def table() -> list[str]:
        sugg = next(f.value for f in at.dataframe if "Haltestelle (Fahrplan)" in f.value.columns)
        return list(sugg["erstmals gemessen"])

    assert table()[0] == "Fern & Co" and table()[1:] == ["–"] * (len(table()) - 1)
    at.radio(key="cov_suggest_order").set_value(coverage_page.BY_LINES).run()
    assert not at.exception, at.exception
    assert set(table()) == {"–"}


def test_suggest_default_top_50() -> None:
    lines = [_sl(float(i), 1.0, "A", str(i)) for i in range(60)]
    names = [_sn(float(i), 1.0, f"Ort {i:02d}") for i in range(60)]
    out = metrics.suggest_stops(lines, names, {("A", str(i)): i for i in range(60)})
    assert metrics.SUGGEST_LIMIT == 50 and len(out) == 50
    assert out[0].name == "Ort 59"  # meiste Abfahrten zuerst (je eine neue Linie)


def _naive(
    lines: list[gtfs.StopLine],
    names: list[gtfs.StopName],
    unseen: dict[tuple[str, str], int],
    goals: metrics.SuggestGoals,
) -> list[str]:
    """Vergleichsrechnung: jeden Schritt alle Orte neu bewerten (so war es vor dem Heap)."""
    at: dict[str, dict[tuple[str, str], int]] = {}
    for n in names:
        at[n.name] = {}
        for sl in lines:
            if (sl.lon, sl.lat) == (n.lon, n.lat):
                at[n.name][(sl.agency, sl.line)] = at[n.name].get((sl.agency, sl.line), 0) + sl.departures
    stops = {k: g.stops for k, g in goals.gaps.items()}
    day = {k: g.per_day for k, g in goals.gaps.items()}
    taken: set[tuple[str, str]] = set()
    out: list[str] = []
    left = sorted(at, key=metrics.name_key)
    while left:
        best = None
        for name in left:
            new = {k for k in at[name] if k in unseen} - taken
            hit: dict[str, int] = {}
            for k, d in at[name].items():
                for t in goals.targets.get(k, ()):
                    if t in stops and (stops[t] < goals.min_stops or day[t] < goals.min_per_day):
                        hit[t] = hit.get(t, 0) + d
            fresh = [t for t in hit if stops[t] == 0]
            weak = [t for t in hit if stops[t] > 0]
            rank = (
                sum(goals.gaps[t].rms for t in fresh),
                len(fresh),
                sum(goals.gaps[t].rms for t in weak),
                len(weak),
                len(new),
                sum(unseen[k] for k in new),
            )
            if (new or hit) and (best is None or rank > best[0]):
                best = (rank, name, new, hit)
        if best is None:
            break
        _r, name, new, hit = best
        out.append(name)
        left.remove(name)
        taken |= new
        for t, d in hit.items():
            stops[t] += 1
            day[t] += d
    return out


def test_suggest_same_as_naive() -> None:
    """Gegenprobe Heap: gleich wie alle Orte je Schritt neu bewerten (Zufallsdaten, fester Startwert)."""
    import random

    rnd = random.Random(42)
    ops = [f"Op {c}" for c in "ABCDEFGH"]
    lines: list[gtfs.StopLine] = []
    names: list[gtfs.StopName] = []
    unseen: dict[tuple[str, str], int] = {}
    targets: dict[tuple[str, str], tuple[str, ...]] = {}
    for i in range(80):
        names.append(_sn(float(i), 1.0, f"Ort {i:02d}"))
        for _ in range(rnd.randint(1, 4)):
            op = rnd.choice(ops)
            key = (op, str(rnd.randint(1, 30)))
            lines.append(_sld(float(i), 1.0, *key, rnd.randint(1, 40)))
            targets[key] = (op, f"ITCS {ops.index(op) % 3}")
            if rnd.random() < 0.6:
                unseen[key] = rnd.randint(1, 500)
    gaps = {op: metrics.Gap(rnd.randint(0, 2), float(rnd.randint(0, 60)), rnd.random() < 0.4) for op in ops}
    gaps |= {f"ITCS {i}": metrics.Gap(rnd.randint(0, 1), 10.0, i == 0) for i in range(3)}
    goals = metrics.SuggestGoals(targets, gaps)
    out = metrics.suggest_stops(lines, names, unseen, limit=100, radius_m=1.0, goals=goals)
    assert [s.name for s in out] == _naive(lines, names, unseen, goals)
    assert len(out) > 10
