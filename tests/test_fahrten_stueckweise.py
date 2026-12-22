"""Fahrten stückweise (je Stunde der Messung) = Fahrten aus einer Abfrage – exakt, auch mit Betreiberfilter.

Referenz ist die frühere Abfrage über den ganzen Zeitraum (hier wörtlich festgehalten). Testdaten gemein:
mehrere Betreiber je Fahrt, Umlaute/Sonderzeichen, leere Verspätung, Ausfall und Echtzeit gemischt, Messungen
genau auf Stundengrenzen, fester Zufallsstartwert.
"""

import random
import sqlite3
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from rmv_monitor import db, metrics

_REFERENCE_SQL = """
    SELECT trip_id, from_stop, planned,
           MIN(stop_id) AS stop_id, MAX(line) AS line, MAX(direction) AS direction,
           MAX(operator) AS operator,
           MAX(cancelled) AS cancelled,
           MAX(CASE WHEN realtime IS NOT NULL AND cancelled = 0 THEN 1 ELSE 0 END) AS has_rt,
           MAX(CASE WHEN realtime IS NOT NULL AND cancelled = 0 THEN ABS(delay_min) END) AS max_abs_delay,
           MIN(source) AS source
    FROM departures
    WHERE run_ts >= ? AND run_ts < ? AND lead_min >= 0 AND lead_min <= ?
      AND operator NOT IN (SELECT value FROM json_each(?))
      AND (? IS NULL OR operator IN (SELECT value FROM json_each(?)))
    GROUP BY trip_id, from_stop, planned
    ORDER BY planned, trip_id, from_stop
"""
T0 = datetime(2026, 12, 20, 22, 0, tzinfo=UTC)  # über Mitternacht und Tagesgrenze
OPS = ["SWG", 'Über\'Land "Bus"', "ÄÖÜ 50%_;", "vgf", "VGF", ""]
FILTERS = [
    metrics.OpFilter(),
    metrics.OpFilter(exclude=frozenset({"SWG"})),
    metrics.OpFilter(include=frozenset({"ÄÖÜ 50%_;", "vgf"})),
    metrics.OpFilter(exclude=frozenset({"vgf"}), include=frozenset({"vgf", "VGF", ""})),
]


def _fill(conn: sqlite3.Connection, seed: int = 7, one_operator: bool = False) -> None:
    """`one_operator`: je Fahrt immer derselbe Betreiber (wie in echten Daten), sonst wild gemischt."""
    rnd = random.Random(seed)
    for run_id, minute in enumerate(range(0, 6 * 60, 5), start=1):  # 6 h, je 5 min, auch genau auf :00
        run_ts = T0 + timedelta(minutes=minute)
        conn.execute(
            "INSERT INTO runs (id, run_ts, stop_id, source, ok, n_departures, error, duration_s) "
            "VALUES (?, ?, 'x', 'net', 1, 0, NULL, 1)",
            (run_id, db.to_db_ts(run_ts)),
        )
        for k in range(12):
            planned = (run_ts + timedelta(minutes=rnd.randint(-5, 70))).replace(second=0)
            delay = rnd.choice([None, 0, 2, -3, 15])
            has_rt = rnd.random() < 0.6
            conn.execute(
                "INSERT INTO departures (run_id, run_ts, stop_id, from_stop, line, direction, operator, "
                "planned, realtime, cancelled, delay_min, source, trip_id, lead_min) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run_id,
                    db.to_db_ts(run_ts),
                    rnd.choice(["936433", "3011016", "1"]),
                    rnd.choice(["Gießen Bf", "Gießen Bf Gleis 2", "A_%'"]),
                    rnd.choice(["Bus 1", "Bus 10", "RB 40", "ä"]),
                    rnd.choice(["Klinikum", "Zentrum", ""]),
                    OPS[k % 7 % len(OPS)] if one_operator else rnd.choice(OPS),
                    db.to_db_ts(planned),
                    db.to_db_ts(planned) if has_rt else None,
                    int(rnd.random() < 0.1),
                    delay,
                    rnd.choice(["net", "dom"]),
                    f"T{k % 7}-{planned:%H%M}",  # gleiche Fahrt in mehreren Messungen und Stunden
                    (planned - run_ts).total_seconds() / 60,
                ),
            )
    conn.commit()


def _reference(
    conn: sqlite3.Connection, since: datetime, until: datetime, ops: metrics.OpFilter
) -> list[tuple[Any, ...]]:
    rows = conn.execute(
        _REFERENCE_SQL, (db.to_db_ts(since), db.to_db_ts(until), 60, *ops.params())
    ).fetchall()
    return [
        (
            r["trip_id"],
            r["from_stop"],
            db.from_db_ts(r["planned"]),
            r["stop_id"],
            r["line"],
            r["direction"],
            r["operator"],
            bool(r["has_rt"]),
            bool(r["cancelled"]),
            r["max_abs_delay"],
            r["source"],
        )
        for r in rows
    ]


def _plain(states: list[metrics.TripState]) -> list[tuple[Any, ...]]:
    return [
        (
            s.trip_id,
            s.from_stop,
            s.planned,
            s.stop_id,
            s.line,
            s.direction,
            s.operator,
            s.has_rt,
            s.cancelled,
            s.max_abs_delay,
            s.source,
        )
        for s in states
    ]


@pytest.mark.parametrize("ops", FILTERS)
def test_trip_states_equals_reference(conn: sqlite3.Connection, ops: metrics.OpFilter) -> None:
    _fill(conn)
    since, until = T0 + timedelta(minutes=7), T0 + timedelta(hours=5, minutes=3)
    expected = _reference(conn, since, until, ops)
    assert len(expected) > 100
    assert _plain(metrics.trip_states(conn, since, until, 60, ops)) == expected


@pytest.mark.parametrize("ops", FILTERS)
def test_parts_merge_to_reference(conn: sqlite3.Connection, ops: metrics.OpFilter) -> None:
    """Stunden ohne Filter, Filter erst beim Zusammensetzen – wie im Dashboard (cache.trip_states)."""
    _fill(conn)
    since, until = T0 + timedelta(minutes=7), T0 + timedelta(hours=5, minutes=3)
    cuts = [since, *(T0 + timedelta(hours=h) for h in range(1, 6)), until]
    parts = [metrics.trip_part(conn, a, b, 60, metrics.OpFilter()) for a, b in pairwise(cuts)]
    assert _plain(metrics.merge_trips(parts, ops)) == _reference(conn, since, until, ops)


def test_random_cuts_and_order_of_parts(conn: sqlite3.Connection) -> None:
    _fill(conn, seed=11)
    rnd = random.Random(3)
    since, until = T0, T0 + timedelta(hours=6)
    expected = _reference(conn, since, until, metrics.OpFilter())
    for _ in range(5):
        inner = sorted(rnd.sample(range(1, 360), 6))
        cuts = [since, *(T0 + timedelta(minutes=m) for m in inner), until]
        parts = [metrics.trip_part(conn, a, b, 60, metrics.OpFilter()) for a, b in pairwise(cuts)]
        rnd.shuffle(parts)
        assert _plain(metrics.merge_trips(parts, metrics.OpFilter())) == expected


def test_empty_parts(conn: sqlite3.Connection) -> None:
    empty = metrics.trip_part(conn, T0, T0 + timedelta(hours=1), 60, metrics.OpFilter())
    assert len(empty) == 0
    assert metrics.merge_trips([empty, empty], metrics.OpFilter()) == []


def test_texts_are_shared(conn: sqlite3.Connection) -> None:
    """Wenig Speicher: gleiche Texte und Sollzeiten sind ein Objekt, Fahrten ohne eigenes Wörterbuch."""
    from rmv_monitor import cache

    _fill(conn)
    everything = metrics.OpFilter()
    parts = [
        metrics.trip_part(conn, a, b, 60, everything) for a, b, _ in cache.hours(T0, T0 + timedelta(hours=6))
    ]
    states = metrics.merge_trips(parts, everything)
    by_line: dict[str, set[int]] = {}
    for s in states:
        by_line.setdefault(s.line, set()).add(id(s.line))
    assert all(len(ids) == 1 for ids in by_line.values())
    same_time = [s for s in states if s.planned == states[0].planned]
    assert len({id(s.planned) for s in same_time}) == 1
    assert not hasattr(states[0], "__dict__")


# --- Zwischenspeicher je Stunde (cache.trip_states) ---


def test_hours_split_at_full_hours() -> None:
    from rmv_monitor import cache

    since, until = T0 + timedelta(minutes=50), T0 + timedelta(hours=3, minutes=10)
    pieces = cache.hours(since, until)
    assert [(a.minute, b.minute, whole) for a, b, whole in pieces] == [
        (50, 0, False),
        (0, 0, True),
        (0, 0, True),
        (0, 10, False),
    ]
    assert pieces[0][0] == since and pieces[-1][1] == until
    assert cache.hours(T0, T0 + timedelta(hours=1)) == [(T0, T0 + timedelta(hours=1), True)]
    assert cache.hours(T0, T0) == []
    berlin = T0.astimezone(ZoneInfo("Europe/Berlin"))  # Ortszeit: gleiche Stunden wie UTC
    assert cache.hours(berlin, berlin + timedelta(hours=1)) == [(T0, T0 + timedelta(hours=1), True)]


@pytest.mark.parametrize("one_operator", [False, True])
@pytest.mark.parametrize("ops", FILTERS)
def test_cached_equals_direct_with_filters(
    conn: sqlite3.Connection, ops: metrics.OpFilter, one_operator: bool
) -> None:
    """Gemischte Betreiber je Fahrt: Filter beim Zusammensetzen; ein Betreiber: Filter auf fertige Stunden."""
    from rmv_monitor import cache

    cache.clear()
    _fill(conn, one_operator=one_operator)
    at = T0 + timedelta(hours=6, minutes=10)
    for since in (T0 + timedelta(minutes=7), T0):
        got = cache.trip_states(conn, cache.token(conn, at), since, at, 60, ops)
        assert _plain(got) == _reference(conn, since, at, ops)


def test_whole_hours_once_and_late_runs(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    """Ganze Stunden nur einmal rechnen; nachträglich gespeicherter Lauf (Messrunde wird erst am Ende
    gespeichert) macht genau seine Stunde neu."""
    from rmv_monitor import cache

    cache.clear()
    _fill(conn)
    calls: list[tuple[datetime, datetime]] = []
    real = metrics.trip_part

    def counted(
        c: sqlite3.Connection, a: datetime, b: datetime, h: int, o: metrics.OpFilter
    ) -> metrics.TripPart:
        calls.append((a, b))
        return real(c, a, b, h, o)

    monkeypatch.setattr(metrics, "trip_part", counted)
    ops = metrics.OpFilter()
    at = T0 + timedelta(hours=5, minutes=10)
    cache.trip_states(conn, cache.token(conn, at), T0 + timedelta(minutes=10), at, 60, ops)
    assert len(calls) == 6  # Rand 00:10–01:00, 4 ganze Stunden, Rand 05:00–05:10
    calls.clear()
    later = at + timedelta(minutes=10)
    cache.trip_states(conn, cache.token(conn, later), T0 + timedelta(minutes=20), later, 60, ops)
    assert len(calls) == 2  # nur die Ränder, ganze Stunden aus dem Speicher

    # Nachtrag in der dritten Stunde (T0 + 2 h), gespeichert nach den späteren Läufen
    late = T0 + timedelta(hours=2, minutes=31)
    conn.execute(
        "INSERT INTO runs (run_ts, stop_id, source, ok, n_departures, error, duration_s) "
        "VALUES (?, 'x', 'net', 1, 1, NULL, 1)",
        (db.to_db_ts(late),),
    )
    conn.execute(
        "INSERT INTO departures (run_id, run_ts, stop_id, from_stop, line, direction, operator, planned, "
        "realtime, cancelled, delay_min, source, trip_id, lead_min) "
        "VALUES ((SELECT MAX(id) FROM runs), ?, '1', 'Nachtrag', 'Bus 99', 'Ziel', 'SWG', ?, NULL, 0, NULL, "
        "'net', 'spät', 5)",
        (db.to_db_ts(late), db.to_db_ts(late + timedelta(minutes=5))),
    )
    conn.commit()
    calls.clear()
    last = later + timedelta(minutes=10)
    got = cache.trip_states(conn, cache.token(conn, last), T0 + timedelta(minutes=30), last, 60, ops)
    hour3 = (T0 + timedelta(hours=2), T0 + timedelta(hours=3))
    assert [(a, b) for a, b in calls if (b - a) == timedelta(hours=1)] == [hour3]
    assert _plain(got) == _reference(conn, T0 + timedelta(minutes=30), last, ops)
    assert any(s.trip_id == "spät" for s in got)

    # alte Daten gelöscht: Stunde ändert ihr Kennzeichen, Ergebnis stimmt
    conn.execute(
        "DELETE FROM departures WHERE run_ts < ?", (db.to_db_ts(T0 + timedelta(hours=1, minutes=30)),)
    )
    conn.execute("DELETE FROM runs WHERE run_ts < ?", (db.to_db_ts(T0 + timedelta(hours=1, minutes=30)),))
    conn.commit()
    got = cache.trip_states(conn, cache.token(conn, last), T0 + timedelta(minutes=30), last, 60, ops)
    assert _plain(got) == _reference(conn, T0 + timedelta(minutes=30), last, ops)


# --- Auswahllisten stundenweise (cache.hourly_union) und letzte Messung je Haltestelle ---


def test_hourly_union_equals_direct(conn: sqlite3.Connection) -> None:
    """Gesehene Betreiber/Linien wie eine Abfrage ohne Obergrenze, auch nach Nachtrag in alter Stunde."""
    from functools import partial

    from rmv_monitor import cache, operators

    cache.clear()
    _fill(conn)
    since, at = T0 + timedelta(minutes=13), T0 + timedelta(hours=4, minutes=20)  # danach noch Messungen
    seen = partial(operators.seen_operators, conn)
    pairs = partial(metrics.line_pairs, conn)
    assert sorted(cache.hourly_union(conn, "seen", since, at, seen)) == operators.seen_operators(conn, since)
    assert cache.hourly_union(conn, "pairs", since, at, pairs) == metrics.line_pairs(conn, since)
    conn.execute(  # neuer Betreiber nachträglich in der zweiten Stunde
        "INSERT INTO runs (run_ts, stop_id, source, ok, n_departures, error, duration_s) "
        "VALUES (?, 'x', 'net', 1, 1, NULL, 1)",
        (db.to_db_ts(T0 + timedelta(hours=1, minutes=1)),),
    )
    conn.execute(
        "INSERT INTO departures (run_id, run_ts, stop_id, from_stop, line, direction, operator, planned, "
        "realtime, cancelled, delay_min, source, trip_id, lead_min) "
        "VALUES ((SELECT MAX(id) FROM runs), ?, '1', 'A', 'Neu 7', 'Z', 'Neu \"GmbH\" 50%', ?, "
        "NULL, 0, NULL, 'net', 'neu', 5)",
        (db.to_db_ts(T0 + timedelta(hours=1, minutes=1)), db.to_db_ts(T0 + timedelta(hours=1, minutes=6))),
    )
    conn.commit()
    got = sorted(cache.hourly_union(conn, "seen", since, at, seen))
    assert got == operators.seen_operators(conn, since) and 'Neu "GmbH" 50%' in got
    assert ("Neu 7", 'Neu "GmbH" 50%') in cache.hourly_union(conn, "pairs", since, at, pairs)
    assert metrics.line_choices(metrics.line_pairs(conn, since), metrics.OpFilter()) == metrics.known_lines(
        conn, since
    )


def test_last_run_times_like_recent_runs(conn: sqlite3.Connection) -> None:
    _fill(conn)
    since = T0 + timedelta(hours=1)
    expected = {r.stop_id: r.run_ts for r in metrics.recent_runs(conn, since)}
    assert metrics.last_run_times(conn, since) == expected
    assert metrics.last_run_times(conn, T0 + timedelta(days=9)) == {}


def test_hour_queries_use_bounded_index(conn: sqlite3.Connection) -> None:
    """Stundenabfragen lesen nur ihre Stunde: Index mit Ober- und Untergrenze (sonst bei Kaltstart je Stunde
    bis zum Tabellenende – gemessen 105 s statt 2 s)."""
    from rmv_monitor import operators

    seen: list[str] = []
    conn.set_trace_callback(seen.append)
    a, b = T0, T0 + timedelta(hours=1)
    operators.seen_operators(conn, a, b)
    metrics.line_pairs(conn, a, b)
    metrics.trip_part(conn, a, b, 60, metrics.OpFilter())
    conn.set_trace_callback(None)
    assert len(seen) == 3
    for sql in seen:
        plan = " ".join(r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql))
        assert "run_ts>? AND run_ts<?" in plan, (sql, plan)
