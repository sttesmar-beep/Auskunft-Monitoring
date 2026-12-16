import json
from datetime import date, datetime

from rmv_monitor.hafas import find_station_boards, parse_hafas_time, parse_payloads
from rmv_monitor.models import dedupe
from tests.helpers import DATA_DIR, TZ, assert_snapshot, departure_dict


def _payload() -> dict[str, object]:
    return json.loads((DATA_DIR / "stationboard.json").read_text(encoding="utf-8"))  # type: ignore[no-any-return]


def test_parse_stationboard_snapshot() -> None:
    deps = parse_payloads([_payload()], "936433", TZ)
    assert_snapshot("hafas_stationboard", [departure_dict(d) for d in deps])


def test_fields() -> None:
    deps = {d.trip_id: d for d in parse_payloads([_payload()], "936433", TZ)}
    x34 = deps["1|111|0|80|16122026"]
    assert x34.line == "Bus X34" and x34.realtime is None and not x34.cancelled
    assert x34.direction == "Wetzlar Bahnhof"  # Leerzeichen normalisiert
    assert x34.operator == 'Regionalverkehr "Mittelhessen" GmbH & Co. KG'
    rb = deps["1|222|0|80|16122026"]
    assert rb.delay_min == 2
    bus1 = deps["1|333|0|80|16122026"]
    assert bus1.from_stop == "Gießen Friedrichstraße" and bus1.delay_min == 0
    cancelled = deps["1|444|0|80|16122026"]
    assert cancelled.cancelled and cancelled.realtime is None
    night = deps["1|555|0|80|16122026"]
    assert night.planned == datetime(2026, 12, 17, 0, 15, tzinfo=TZ) and night.delay_min == 3
    unknown = deps["1|666|0|80|16122026"]
    assert unknown.line == "?" and unknown.operator == "" and unknown.from_stop == ""
    assert unknown.realtime == datetime(2026, 12, 17, 0, 1, tzinfo=TZ)  # 24:01 -> nächster Tag
    assert len(deps) == 6  # Eintrag ohne gültiges Datum übersprungen


def test_hafas_time_edge_cases() -> None:
    d = date(2026, 3, 29)  # Zeitumstellung
    assert parse_hafas_time(d, "", TZ) is None
    assert parse_hafas_time(d, None, TZ) is None
    assert parse_hafas_time(d, "12:30", TZ) is None
    assert parse_hafas_time(d, "126000", TZ) is None
    assert parse_hafas_time(d, "000000", TZ) == datetime(2026, 3, 29, 0, 0, tzinfo=TZ)
    assert parse_hafas_time(d, "02235900", TZ) == datetime(2026, 3, 31, 23, 59, tzinfo=TZ)


def test_robust_against_garbage() -> None:
    assert find_station_boards(None) == []
    assert find_station_boards({"svcResL": [{"meth": "StationBoard", "err": "H890"}]}) == []
    assert parse_payloads(["text", 3, {"svcResL": None}], "1", TZ) == []
    broken = {"svcResL": [{"meth": "StationBoard", "res": {"jnyL": [None, {"stbStop": None}]}}]}
    assert parse_payloads([broken], "1", TZ) == []


def test_dedupe_prefers_realtime() -> None:
    p = _payload()
    deps = parse_payloads([p, p], "936433", TZ)
    assert len(dedupe(deps)) == len(deps) // 2
