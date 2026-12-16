import json
from datetime import date, datetime

from rmv_monitor.hafas import find_station_boards, parse_hafas_time, parse_payloads
from rmv_monitor.models import Departure, dedupe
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


# Echte Antwort der RMV-Auskunft, Gießen Bahnhof, 16.12.2026 14:07 (collect --debug auf dem Server).
# Nur die StationBoard-Antwort; die Kartendaten derselben Messung sind weggelassen.
def _real() -> list[Departure]:
    payload = json.loads((DATA_DIR / "stationboard_echt.json").read_text(encoding="utf-8"))
    return parse_payloads([payload], "3011016", TZ)


def test_real_stationboard_snapshot() -> None:
    assert_snapshot("hafas_stationboard_echt", [departure_dict(d) for d in _real()])


def test_real_stationboard_counts() -> None:
    """Gegenrechnung mit dem Serverprotokoll: 41 Abfahrten, 30 mit Echtzeit, 1 Ausfall."""
    deps = _real()
    assert len(deps) == 41
    assert sum(d.realtime is not None for d in deps) == 30
    assert [(d.line, d.planned.strftime("%H:%M")) for d in deps if d.cancelled] == [("RB41", "14:24")]
    # Ringlinie Bus 11 (Wetzlar -> Gießen -> Wetzlar): dieselbe Fahrt (jid) hält zweimal an der
    # Friedrichstraße, 14:06 und 14:27. Beide Abfahrten zählen; der Schlüssel enthält die Sollzeit.
    assert len({d.trip_id for d in deps}) == 40
    assert len({d.dedup_key for d in deps}) == 41
    assert len(dedupe(deps)) == 41
    assert {d.from_stop for d in deps} == {
        "Gießen Bahnhof",
        "Gießen Friedrichstraße",
        "Gießen Parkhaus Lahnstraße",
    }
    assert len({d.operator for d in deps}) == 9 and "" not in {d.operator for d in deps}


def test_real_stationboard_fields() -> None:
    by_key = {(d.line, d.planned.strftime("%H:%M"), d.direction): d for d in _real()}
    bus378 = by_key[("Bus 378", "14:11", "Gießen Bahnhof")]
    assert bus378.delay_min == 12 and bus378.from_stop == "Gießen Parkhaus Lahnstraße"
    assert bus378.operator == "WEFRA-Bus GbR"
    rb41 = by_key[("RB41", "14:24", "Frankfurt (Main) Hauptbahnhof")]
    assert rb41.cancelled and rb41.realtime is None
    assert rb41.operator == "Hessische Landesbahn GmbH"
    # dProgType PROGNOSED, aber ohne dTimeR: Die App zeigt keine Prognose -> zählt als ohne Echtzeit
    rb42 = by_key[("RB42", "14:24", "Frankfurt (Main) Hauptbahnhof")]
    assert rb42.realtime is None and not rb42.cancelled
    assert by_key[("Bus 11", "14:06", "Gießen Johanneskirche")].delay_min == 4
