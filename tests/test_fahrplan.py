"""Abdeckungsquote im RMV-Gebiet: Soll-Fahrplan (GTFS) einlesen, Betreiber zuordnen, Quote je Kreis/Linie.

Testfahrplan absichtlich gemein: Byte-Order-Mark und Leerzeichen in Kopfzeilen, Anführungszeichen und Kommas
in Namen, Umlaute, Haltestellen ohne Kreisschlüssel, Halt ohne Einstieg, Ausnahmetage, Takt-Datei.
"""

import csv
import io
import sqlite3
import zipfile
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from rmv_monitor import cli, coverage_page, db, gtfs, metrics, operators
from rmv_monitor.config import Config
from rmv_monitor.db import RunResult
from tests.helpers import TZ, dep

TODAY = date(2026, 12, 21)  # Montag -> Stichtag Mittwoch 23.12.
AG_SWM = 'Stadtwerke "Marburg" GmbH'  # gemein: Anführungszeichen
AG_OEL = "Ölmühle, Verkehr & Co. KG"  # Komma, &, Rechtsform
AG_FERN = "DB Fernverkehr AG"
AG_NONE = "Niemand Bus"
FRA, GI, KS = "de:06412:10:1:2", "de:06531:7", "de:06611:1"  # Frankfurt, Gießen, Kassel (nicht RMV)
# Wie gtfs.de: eigene Kurz-IDs, Kreis nur über Koordinaten (Frankfurt Hbf, Gießen Bf, Kassel Hbf)
SHORT = {
    FRA: ("ecv0", "50.1071", "8.6625"),
    GI: ("1sm7", " 50.5797 ", "8.6617"),
    KS: ("2360", "51.3133", "9.4893"),
}


def _csv(rows: list[list[str]]) -> str:
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\n").writerows(rows)
    return buf.getvalue()


def make_feed(
    path: Path,
    *,
    dhid: bool = True,
    frequencies: bool = False,
    sorted_times: bool = True,
    short: bool = False,
) -> Path:
    stops = [[FRA, "Frankfurt"], [GI, "Gießen"], [KS, "Kassel"], ["123456", "ohne DHID"]]
    if not dhid:
        stops = [[str(i), f"Halt {i}"] for i in range(5)] + [[FRA, "Frankfurt"]]
    times = [
        # T1 werktags: FRA, GI, KS -> FRA und GI zählen, KS ist Endhalt (und nicht RMV)
        ["T1", "08:00:00", "08:00:00", FRA, "1", ""],
        ["T1", "08:10:00", "08:10:00", GI, "2", ""],
        ["T1", "08:20:00", "08:20:00", KS, "3", ""],
        # T2 werktags: FRA, GI(Endhalt) -> nur FRA
        ["T2", "09:00:00", "09:00:00", FRA, "1", "0"],
        ["T2", "09:10:00", "09:10:00", GI, "2", "0"],
        # T3 werktags: FRA ohne Einstieg, GI, FRA -> nur GI
        ["T3", "10:00:00", "10:00:00", FRA, "1", "1"],
        ["T3", "10:10:00", "10:10:00", GI, "2", ""],
        ["T3", "10:20:00", "10:20:00", FRA, "3", ""],
        # T4 nur samstags -> zählt nicht
        ["T4", "11:00:00", "11:00:00", FRA, "1", ""],
        ["T4", "11:10:00", "11:10:00", GI, "2", ""],
        # T5 Sonderverkehr am Stichtag (calendar_dates Typ 1): FRA, GI -> FRA
        ["T5", "12:00:00", "12:00:00", FRA, "1", ""],
        ["T5", "12:10:00", "12:10:00", GI, "2", ""],
        # T6 werktags, aber am Stichtag ausgefallen (Typ 2) -> zählt nicht
        ["T6", "13:00:00", "13:00:00", FRA, "1", ""],
        ["T6", "13:10:00", "13:10:00", GI, "2", ""],
        # T7 Fernverkehr: FRA, KS -> FRA
        ["T7", "14:00:00", "14:00:00", FRA, "1", ""],
        ["T7", "15:00:00", "15:00:00", KS, "2", ""],
        # T8 Betreiber ohne Entsprechung: GI, FRA -> GI
        ["T8", "16:00:00", "16:00:00", GI, "1", ""],
        ["T8", "16:10:00", "16:10:00", FRA, "2", ""],
    ]
    if not sorted_times:
        times = times[1:] + times[:1]
    stop_header = ["stop_id", "stop_name"]
    if short:  # gtfs.de: Kurz-IDs mit Koordinaten; gemein: leere Koordinaten, Komma statt Punkt
        stop_header = ["stop_id", "stop_name", "stop_lat", "stop_lon"]
        stops = [[i, n, la, lo] for i, la, lo in SHORT.values() for n in ['Halt, "gemein"']]
        stops += [["amui", "ohne Koordinaten", "", ""], ["eitg", "Komma", "50,1", "8,6"]]
        times = [[t[0], t[1], t[2], SHORT[t[3]][0], t[4], t[5]] for t in times]
    files = {
        # BOM und Leerzeichen in der Kopfzeile
        "agency.txt": "\ufeff"
        + _csv(
            [
                ["agency_id", " agency_name", "agency_url", "agency_timezone"],
                ["1", AG_SWM, "https://a", "Europe/Berlin"],
                ["2", AG_OEL, "https://b", "Europe/Berlin"],
                ["3", AG_FERN, "https://c", "Europe/Berlin"],
                ["4", AG_NONE, "https://d", "Europe/Berlin"],
            ]
        ),
        "stops.txt": _csv([stop_header, *stops]),
        "routes.txt": _csv(
            [
                ["route_id", "agency_id", "route_short_name", "route_long_name", "route_type"],
                ["R1", "1", "50", "", "3"],
                ["R2", "2", "", "Ölmühlen-Express", "3"],
                ["R3", "3", "ICE 11", "", "2"],
                ["R4", "4", "X 99", "", "3"],
            ]
        ),
        "trips.txt": _csv(
            [
                ["route_id", "service_id", "trip_id"],
                ["R1", "WD", "T1"],
                ["R1", "WD", "T2"],
                ["R2", "WD", "T3"],
                ["R1", "SA", "T4"],
                ["R2", "XMAS", "T5"],
                ["R1", "WD2", "T6"],
                ["R3", "WD", "T7"],
                ["R4", "WD", "T8"],
                ["R9", "WD", "T9"],  # Linie fehlt in routes.txt
            ]
        ),
        "calendar.txt": _csv(
            [
                [
                    "service_id",
                    "monday",
                    "tuesday",
                    "wednesday",
                    "thursday",
                    "friday",
                    "saturday",
                    "sunday",
                    "start_date",
                    "end_date",
                ],
                ["WD", "1", "1", "1", "1", "1", "0", "0", "20261201", "20270131"],
                ["WD2", "1", "1", "1", "1", "1", "0", "0", "20261201", "20270131"],
                ["SA", "0", "0", "0", "0", "0", "1", "0", "20261201", "20270131"],
            ]
        ),
        "calendar_dates.txt": _csv(
            [["service_id", "date", "exception_type"], ["XMAS", "20261223", "1"], ["WD2", "20261223", "2"]]
        ),
        "stop_times.txt": _csv(
            [["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence", "pickup_type"], *times]
        ),
    }
    if frequencies:
        files["frequencies.txt"] = _csv(
            [["trip_id", "start_time", "end_time", "headway_secs"], ["T1", "06:00:00", "20:00:00", "600"]]
        )
    with zipfile.ZipFile(path, "w") as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return path


def test_read_feed_counts_departures_seen_by_customers(tmp_path: Path) -> None:
    rows, info = gtfs.read_feed(make_feed(tmp_path / "f.zip"), TODAY)
    assert info.day == date(2026, 12, 23) and info.day.weekday() == gtfs.STICHTAG_WEEKDAY
    assert (info.valid_from, info.valid_to) == (date(2026, 12, 1), date(2027, 1, 31))
    assert (info.stops_total, info.stops_dhid, info.stops_area) == (4, 3, 2)
    got = {(v.agency, v.line, v.district): v.departures for v in rows}
    assert got == {
        (AG_SWM, "50", "06412"): 2,  # T1, T2
        (AG_SWM, "50", "06531"): 1,  # T1 (T2 endet in Gießen)
        (AG_OEL, "Ölmühlen-Express", "06531"): 1,  # T3 (FRA ohne Einstieg, letzter Halt FRA)
        (AG_OEL, "Ölmühlen-Express", "06412"): 1,  # T5 Sonderverkehr
        (AG_FERN, "ICE 11", "06412"): 1,
        (AG_NONE, "X 99", "06531"): 1,
    }
    assert info.departures == 7 == sum(got.values())
    assert rows == sorted(
        rows, key=lambda v: (v.agency.casefold(), v.line.casefold(), v.district, v.agency, v.line)
    )
    assert info.warnings == ()


def test_read_feed_without_dhid_uses_coordinates(tmp_path: Path) -> None:
    """gtfs.de (Server, 21.12.2026): 0 von 693902 IDs mit Kreisschlüssel -> Kreis über die Koordinaten."""
    want, _ = gtfs.read_feed(make_feed(tmp_path / "dhid.zip"), TODAY)
    rows, info = gtfs.read_feed(make_feed(tmp_path / "kurz.zip", short=True), TODAY)
    assert rows == want  # gleiche Zählung wie mit DHID
    assert (info.stops_total, info.stops_dhid, info.stops_coord) == (5, 0, 3)
    assert (info.stops_area, info.stops_area_coord) == (2, 2)  # Kassel liegt außerhalb
    _rows, info = gtfs.read_feed(tmp_path / "kurz.zip", TODAY, districts={"06531": "Gießen"})
    assert (info.stops_area, info.stops_area_coord) == (1, 1)  # Frankfurt fällt aus dem Filter


def test_dhid_wins_over_coordinates(tmp_path: Path) -> None:
    path = tmp_path / "f.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("agency.txt", "agency_id,agency_name\n1,A\n")
        # DHID Gießen, Koordinaten Frankfurt: die ID gilt; zweite Haltestelle nur mit Koordinaten (Hanau)
        zf.writestr("stops.txt", f"stop_id,stop_lat,stop_lon\n{GI},50.1071,8.6625\nhan1,50.1213,8.9293\n")
        zf.writestr("calendar.txt", "service_id,monday,start_date,end_date\nMO,1,20261201,20270131\n")
        zf.writestr("routes.txt", "route_id,agency_id,route_short_name\nR,1,7\n")
        zf.writestr("trips.txt", "route_id,service_id,trip_id\nR,MO,T\n")
        zf.writestr("stop_times.txt", f"trip_id,stop_id\nT,{GI}\nT,han1\nT,{GI}\n")
    rows, info = gtfs.read_feed(path, TODAY, day=date(2026, 12, 21))
    assert [(v.district, v.departures) for v in rows] == [("06415", 1), ("06531", 1)]
    assert (info.stops_dhid, info.stops_coord, info.stops_area_coord) == (1, 1, 1)


def test_pick_day() -> None:
    assert gtfs.pick_day(date(2026, 12, 1), date(2027, 1, 31), TODAY) == date(2026, 12, 23)
    assert gtfs.pick_day(date(2026, 12, 1), date(2027, 1, 31), date(2026, 12, 23)) == date(2026, 12, 23)
    assert gtfs.pick_day(date(2027, 1, 4), date(2027, 2, 1), TODAY) == date(2027, 1, 6)  # erst später gültig
    assert gtfs.pick_day(date(2026, 1, 1), date(2026, 2, 1), TODAY) == date(2026, 1, 7)  # veraltet
    assert gtfs.pick_day(date(2026, 12, 21), date(2026, 12, 22), TODAY) == date(2026, 12, 21)  # kein Mittwoch


def test_busiest_wednesday_avoids_holidays(tmp_path: Path) -> None:
    """Server 21.12.2026: Stichtag 23.12. (Ferien) hatte 733.691 Fahrten, 13.1. 793.352. Gewählt wird der
    Mittwoch mit den meisten Fahrten in den nächsten Wochen; Gleichstand -> der frühere."""
    path = tmp_path / "ferien.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("agency.txt", "agency_id,agency_name\n1,A\n")
        zf.writestr("stops.txt", f"stop_id,stop_lat,stop_lon\n{GI},,\n")
        zf.writestr(
            "calendar.txt",
            "service_id,wednesday,start_date,end_date\nWD,1,20261201,20270131\nSCHULE,1,20261201,20270131\n",
        )
        # Schulfahrten fallen in den Ferien aus (23.12., 30.12., 6.1.); am 13.1. eine Zusatzfahrt
        zf.writestr(
            "calendar_dates.txt",
            "service_id,date,exception_type\nSCHULE,20261223,2\nSCHULE,20261230,2\nSCHULE,20270106,2\n"
            "EXTRA,20270113,1\n",
        )
        zf.writestr("routes.txt", "route_id,agency_id,route_short_name\nR,1,7\n")
        zf.writestr(
            "trips.txt", "route_id,service_id,trip_id\nR,WD,T1\nR,SCHULE,T2\nR,SCHULE,T3\nR,EXTRA,T4\n"
        )
        zf.writestr(
            "stop_times.txt", "trip_id,stop_id\n" + "".join(f"T{i},{GI}\nT{i},x\n" for i in range(1, 5))
        )
    rows, info = gtfs.read_feed(path, TODAY)
    assert info.day == date(2027, 1, 13) and sum(v.departures for v in rows) == 4
    rows, info = gtfs.read_feed(
        path, date(2027, 1, 14)
    )  # danach nur noch 20. und 27.1.: gleich -> der frühere
    assert info.day == date(2027, 1, 20) and sum(v.departures for v in rows) == 3
    assert gtfs.read_feed(path, TODAY, day=date(2026, 12, 23))[1].day == date(2026, 12, 23)  # fest vorgegeben
    assert gtfs.candidate_days(date(2026, 12, 1), date(2027, 1, 31), TODAY) == [
        date(2026, 12, 23) + timedelta(weeks=i) for i in range(6)
    ]
    assert len(gtfs.candidate_days(date(2026, 1, 1), date(2028, 1, 1), TODAY)) == gtfs.STICHTAG_CANDIDATES
    assert gtfs.candidate_days(date(2026, 12, 21), date(2026, 12, 22), TODAY) == [date(2026, 12, 21)]


def test_explicit_day_and_district_filter(tmp_path: Path) -> None:
    feed = make_feed(tmp_path / "f.zip")
    rows, info = gtfs.read_feed(feed, TODAY, day=date(2026, 12, 26), districts={"06531": "Gießen"})  # Samstag
    assert info.day == date(2026, 12, 26) and info.stops_area == 1
    assert rows == []  # samstags nur T4: FRA liegt außerhalb des Filters, GI ist Endhalt
    rows, _ = gtfs.read_feed(feed, TODAY, districts={"06531": "Gießen"})
    assert {(v.agency, v.district) for v in rows} == {
        (AG_SWM, "06531"),
        (AG_OEL, "06531"),
        (AG_NONE, "06531"),
    }


def test_wrong_format_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(gtfs.FeedError, match="Kreisschlüssel"):
        gtfs.read_feed(make_feed(tmp_path / "f.zip", dhid=False), TODAY)
    bad = tmp_path / "kaputt.zip"
    bad.write_bytes(b"kein zip")
    with pytest.raises(gtfs.FeedError, match="nicht lesbar"):
        gtfs.read_feed(bad, TODAY)
    with pytest.raises(gtfs.FeedError, match="No such file"):
        gtfs.read_feed(tmp_path / "gibtsnicht.zip", TODAY)
    with zipfile.ZipFile(tmp_path / "leer.zip", "w") as zf:
        zf.writestr("agency.txt", "agency_id,agency_name\n")
    with pytest.raises(gtfs.FeedError, match=r"stops\.txt fehlt"):
        gtfs.read_feed(tmp_path / "leer.zip", TODAY)


def test_missing_file_and_bad_date(tmp_path: Path) -> None:
    path = tmp_path / "f.zip"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("agency.txt", "agency_id,agency_name\n1,A\n")
        zf.writestr("stops.txt", f"stop_id\n{FRA}\n")
        zf.writestr("calendar.txt", "service_id,start_date,end_date\nWD,2026-12-01,20270131\n")
    with pytest.raises(gtfs.FeedError, match="Datum"):
        gtfs.read_feed(path, TODAY)


def test_frequencies_warning(tmp_path: Path) -> None:
    _rows, info = gtfs.read_feed(make_feed(tmp_path / "f.zip", frequencies=True), TODAY)
    assert info.warnings and "frequencies" in info.warnings[0]


def test_district_of() -> None:
    assert gtfs.district_of("de:06412:10:1:2") == "06412"
    assert gtfs.district_of(" de:06412 ") == "06412"
    assert gtfs.district_of("de:0641:1") is None and gtfs.district_of("123") is None
    assert gtfs.district_of("de:064123:1") is None


def test_store_load_roundtrip_and_mapping_log(tmp_path: Path, conn: sqlite3.Connection) -> None:
    assert gtfs.load(conn) is None and gtfs.mapping(conn) == {}
    rows, info = gtfs.read_feed(make_feed(tmp_path / "f.zip"), TODAY)
    now = datetime(2026, 12, 21, 12, 0, tzinfo=TZ)
    gtfs.store(conn, rows, info, "test.zip", now)
    gtfs.store(conn, rows, info, "test.zip", now)  # ersetzt, verdoppelt nicht
    stored = gtfs.load(conn)
    assert stored is not None and stored.day == info.day and stored.source == "test.zip"
    assert sorted(stored.rows, key=lambda v: (v.agency, v.line, v.district)) == sorted(
        rows, key=lambda v: (v.agency, v.line, v.district)
    )
    assert gtfs.save_mapping(conn, {AG_NONE: "Echt; Bus' 1", AG_FERN: gtfs.IGNORE}, now) == 2
    assert gtfs.save_mapping(conn, {AG_NONE: "Echt; Bus' 1", AG_FERN: gtfs.IGNORE}, now) == 0  # unverändert
    assert gtfs.mapping(conn) == {AG_FERN: "", AG_NONE: "Echt; Bus' 1"}
    logged = conn.execute("SELECT COUNT(*) FROM settings_log WHERE key = ?", (gtfs.LOG_MAPPING,)).fetchone()[
        0
    ]
    assert logged == 1


def test_download_only_https(tmp_path: Path) -> None:
    with pytest.raises(gtfs.FeedError, match="https"):
        gtfs.download("http://example.invalid/x.zip", tmp_path / "x.zip")
    assert not (tmp_path / "x.zip").exists()


def test_cli_import_from_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "m.sqlite"
    monkeypatch.setenv("RMV_MONITOR_DB", str(path))
    feed = make_feed(tmp_path / "f.zip")
    assert cli.main(["fahrplan", "--datei", str(feed), "--stichtag", "2026-12-23"]) == 0
    assert feed.exists()  # eigene Datei wird nicht gelöscht
    with db.opened(path, readonly=True) as conn:
        stored = gtfs.load(conn)
    assert stored is not None and stored.day == date(2026, 12, 23) and len(stored.rows) == 6
    assert cli.main(["fahrplan", "--datei", str(make_feed(tmp_path / "g.zip", dhid=False))]) == 1
    with db.opened(path, readonly=True) as conn:
        assert len(gtfs.load(conn).rows) == 6  # type: ignore[union-attr]  # alter Stand bleibt


def test_cli_download_removes_temp_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "daten" / "m.sqlite"
    monkeypatch.setenv("RMV_MONITOR_DB", str(path))
    feed = make_feed(tmp_path / "quelle.zip")

    def fake_download(url: str, target: Path) -> int:
        assert url == gtfs.DEFAULT_URL
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(feed.read_bytes())
        return target.stat().st_size

    monkeypatch.setattr(gtfs, "download", fake_download)
    assert cli.main(["fahrplan"]) == 0
    assert not (path.parent / "fahrplan.zip").exists()


# --- Kennzahlen ---


def test_norm_operator_and_line() -> None:
    assert metrics.norm_operator('Stadtwerke "Marburg" GmbH') == metrics.norm_operator("Stadtwerke Marburg")
    assert metrics.norm_operator("Ölmühle, Verkehr & Co. KG") == "ölmühle verkehr und"
    assert metrics.norm_operator("RDG Gründau E. Laubach e.K.") == metrics.norm_operator(
        "RDG Gründau E. Laubach"
    )
    assert metrics.norm_operator("Stadtwerke Marburg") != metrics.norm_operator("Stadtwerke Marburg Bus")
    assert [
        metrics.norm_line(x) for x in ("Bus 50", "50", "BusGI-21", "GI-21", "S8", "RB 15", "ALT 378")
    ] == ["50", "50", "gi-21", "gi-21", "s8", "rb15", "378"]


def _states(conn: sqlite3.Connection, now: datetime) -> list[metrics.TripState]:
    deps = [
        dep(now + timedelta(minutes=5), line="Bus 50", operator="Stadtwerke Marburg", stop_id="1", trip="a"),
        dep(now + timedelta(minutes=6), line="Bus 51", operator="Stadtwerke Marburg", stop_id="1", trip="b"),
        dep(now + timedelta(minutes=7), line="Bus 1", operator="Versteckt AG", stop_id="1", trip="c"),
        dep(now + timedelta(minutes=8), line="Bus 1", operator="Echt; Bus' 1", stop_id="1", trip="d"),
    ]
    db.save_run(conn, RunResult("1", now, True, "net", deps))
    return metrics.trip_states(
        conn, now - timedelta(days=1), now + timedelta(days=1), 120, metrics.OpFilter()
    )


def test_feed_coverage_cross_check(tmp_path: Path, conn: sqlite3.Connection) -> None:
    now = datetime.now(TZ)
    rows, _ = gtfs.read_feed(make_feed(tmp_path / "f.zip"), TODAY)
    states = _states(conn, now)
    known = {s.operator for s in states}
    matches = metrics.match_agencies({v.agency for v in rows}, known, {AG_FERN: gtfs.IGNORE})
    assert matches[AG_SWM].operator == "Stadtwerke Marburg" and not matches[AG_SWM].manual
    assert matches[AG_FERN].ignored and matches[AG_NONE].operator is None
    cov = metrics.feed_coverage(rows, matches, states, frozenset(), gtfs.DISTRICTS)
    t = cov.total
    # SWM 3 gemessen, Linie 50 gesehen; Ölmühle 2 und Niemand 1 nicht gemessen; Fern 1 nicht gezählt
    assert (t.departures, t.op_covered, t.line_covered, cov.excluded) == (6, 3, 3, 1)
    assert t.op_share == pytest.approx(0.5)
    # Gegenrechnung: Summen über Kreise, Betreiber und Linien sind gleich, Teilmengen passen
    for parts in (cov.districts, [s for _m, s in cov.agencies]):
        assert sum(p.departures for p in parts) == t.departures
        assert sum(p.op_covered for p in parts) == t.op_covered
        assert sum(p.line_covered for p in parts) == t.line_covered
    assert sum(r.departures for r in cov.lines) == t.departures
    assert all(p.line_covered <= p.op_covered <= p.departures for p in cov.districts)
    assert [d.key for d in cov.districts] == list(gtfs.DISTRICTS)  # alle Kreise, auch ohne Abfahrten
    assert next(d for d in cov.districts if d.key == "06411").op_share is None
    assert next(m.agency for m, _s in cov.agencies) == AG_SWM  # meiste Abfahrten zuerst

    # von Hand zugeordnet: Niemand -> Betreiber, der gemessen wurde, aber Linie „X 99“ nicht gesehen
    manual = {AG_FERN: gtfs.IGNORE, AG_NONE: "Echt; Bus' 1"}
    matches = metrics.match_agencies({v.agency for v in rows}, known, manual)
    cov = metrics.feed_coverage(rows, matches, states, frozenset(), gtfs.DISTRICTS)
    assert (cov.total.op_covered, cov.total.line_covered) == (4, 3)

    # ausgeblendeter Betreiber fällt aus der Grundgesamtheit
    manual[AG_SWM] = "Versteckt AG"
    matches = metrics.match_agencies({v.agency for v in rows}, known, manual)
    cov = metrics.feed_coverage(rows, matches, states, frozenset({"Versteckt AG"}), gtfs.DISTRICTS)
    assert (cov.total.departures, cov.excluded) == (3, 4)


def test_page_tables_and_mapping(tmp_path: Path, conn: sqlite3.Connection) -> None:
    now = datetime.now(TZ)
    rows, _ = gtfs.read_feed(make_feed(tmp_path / "f.zip"), TODAY)
    states = _states(conn, now)
    matches = metrics.match_agencies({v.agency for v in rows}, {s.operator for s in states}, {})
    cov = metrics.feed_coverage(rows, matches, states, frozenset(), gtfs.DISTRICTS)
    dist = coverage_page.district_rows(cov)
    assert dist[0]["Landkreis / Stadt"] == "Landkreis Gießen" and dist[0]["Betreiber gemessen %"] == 33.3
    assert dist[-1]["Betreiber gemessen %"] is None  # Kreise ohne Abfahrten zuletzt
    ags = coverage_page.agency_rows(cov)
    assert [a["gemessen"] for a in ags] == ["nein", "nein", "nein", "ja"]
    assert ags[-1]["Zuordnung"] == "gleicher Name" and ags[0]["Zuordnung"] == "keine"

    auto = metrics.match_agencies([m.agency for m, _s in cov.agencies], {s.operator for s in states}, {})
    table = coverage_page.mapping_table(cov, {AG_FERN: gtfs.IGNORE, AG_NONE: "Echt; Bus' 1"}, auto)
    assert [r["Fahrplan-Betreiber"] for r in table][:1] == [AG_OEL]  # ohne Treffer und ohne Zuordnung zuerst
    assert {r["Fahrplan-Betreiber"]: r["automatisch erkannt"] for r in table}[AG_SWM] == "Stadtwerke Marburg"
    by = {r["Fahrplan-Betreiber"]: r["Zuordnung"] for r in table}
    assert (
        by[AG_FERN] == coverage_page.IGNORED
        and by[AG_NONE] == "Echt; Bus' 1"
        and by[AG_SWM] == coverage_page.AUTO
    )
    assert coverage_page.mapping_from_table(table) == {AG_FERN: "", AG_NONE: "Echt; Bus' 1"}


def _app_with_feed(cfg: Config, conn: sqlite3.Connection, tmp_path: Path):  # type: ignore[no-untyped-def]
    from tests.test_dashboard import _app

    now = datetime.now(TZ)
    rows, info = gtfs.read_feed(make_feed(tmp_path / "f.zip"), TODAY)
    gtfs.store(conn, rows, info, "test.zip", now)
    db.save_run(
        conn,
        RunResult(
            cfg.stops[0].id,
            now - timedelta(hours=1),
            True,
            "net",
            [
                dep(
                    now - timedelta(minutes=50),
                    line="Bus 50",
                    operator="Stadtwerke Marburg",
                    stop_id=cfg.stops[0].id,
                )
            ],
        ),
    )
    operators.hide(conn, "Versteckt AG", "", now)
    conn.commit()
    return _app("abdeckung")


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_page_rmv_tab(cfg: Config, conn: sqlite3.Connection, tmp_path: Path) -> None:
    at = _app_with_feed(cfg, conn, tmp_path)
    assert not at.exception, at.exception
    assert [t.label for t in at.tabs][:1] == ["RMV-Gebiet"]
    assert {t.label for t in at.tabs} >= {"Landkreise", "Fahrplan-Betreiber", "Linien", "Zuordnung"}
    values = {m.label: m.value for m in at.metric}
    assert values["Abfahrten/Tag laut Fahrplan"] == "7"
    assert values["Betreiber gemessen"] == "42,9 %"  # 3 von 7 (SWM gemessen)
    assert any("Stichtag 23.12.2026 (Werktag), eingelesen" in c.value for c in at.caption)


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_page_without_feed_shows_command() -> None:
    from tests.test_dashboard import _app

    at = _app("abdeckung")
    assert not at.exception, at.exception
    assert any("rmv-monitor fahrplan" in i.value for i in at.info)


def test_editor_key_changes_with_order_and_mapping() -> None:
    """Nachgestellt im Browser (21.12.): Nach dem Speichern änderte sich die Reihenfolge, die Bearbeitung von
    Zeile 1 landete beim nächsten Fahrplan-Betreiber. Die Tabelle muss frisch beginnen (neuer Schlüssel)."""
    rows = [{"Fahrplan-Betreiber": "A"}, {"Fahrplan-Betreiber": "B"}]
    key = coverage_page.editor_key(rows, {})
    assert key == coverage_page.editor_key([dict(r) for r in rows], {})  # gleich bei gleichem Stand
    assert key != coverage_page.editor_key(rows[::-1], {})  # andere Reihenfolge
    assert key != coverage_page.editor_key(rows, {"A": "X"})  # andere Zuordnung
