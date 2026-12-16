import sqlite3
from datetime import datetime, timedelta

from rmv_monitor import db, metrics
from rmv_monitor.db import RunResult
from rmv_monitor.models import Departure
from tests.helpers import TZ, Generator, dep

T0 = datetime(2026, 12, 16, 10, 0, tzinfo=TZ)


def save(conn: sqlite3.Connection, ts: datetime, deps: list[Departure], stop_id: str = "936433") -> None:
    db.save_run(conn, RunResult(stop_id, ts, True, "net", deps))


def test_best_state_per_trip_and_horizon(conn: sqlite3.Connection) -> None:
    p = T0 + timedelta(minutes=25)
    # Messung 1: Fahrt A ohne Prognose, Fahrt B weit weg (außerhalb 30 min) ohne Prognose
    save(
        conn, T0, [dep(p, trip="A", rt_delay=None), dep(T0 + timedelta(minutes=50), trip="B", rt_delay=None)]
    )
    # Messung 2: Fahrt A jetzt mit Prognose -> zählt einmal, mit Echtzeit
    save(conn, T0 + timedelta(minutes=10), [dep(p, trip="A", rt_delay=1)])
    states = metrics.trip_states(conn, T0 - timedelta(hours=1), T0 + timedelta(hours=1), 30)
    assert [(s.trip_id, s.has_rt) for s in states] == [("A", True)]
    total = metrics.overall(states)
    assert (total.trips, total.with_rt, total.quote) == (1, 1, 1.0)


def test_cancelled_not_in_denominator(conn: sqlite3.Connection) -> None:
    save(
        conn,
        T0,
        [
            dep(T0 + timedelta(minutes=5), trip="A", rt_delay=0),
            dep(T0 + timedelta(minutes=6), trip="B", rt_delay=None),
            dep(T0 + timedelta(minutes=7), trip="C", cancelled=True, rt_delay=None),
        ],
    )
    total = metrics.overall(metrics.trip_states(conn, T0, T0 + timedelta(hours=1), 30))
    assert (total.trips, total.cancelled, total.eligible, total.with_rt, total.without_rt) == (3, 1, 2, 1, 1)
    assert total.quote == 0.5


def test_same_trip_different_from_stop_counts_separately_but_not_twice(conn: sqlite3.Connection) -> None:
    p = T0 + timedelta(minutes=10)
    # Zwei abgefragte Haltestellen zeigen dieselbe Fahrt am selben Abfahrtsort -> einmal zählen
    save(conn, T0, [dep(p, trip="A", from_stop="Friedrichstraße")], stop_id="1")
    save(conn, T0, [dep(p, trip="A", from_stop="Friedrichstraße", rt_delay=None)], stop_id="2")
    states = metrics.trip_states(conn, T0, T0 + timedelta(hours=1), 30)
    assert len(states) == 1 and states[0].has_rt


def test_quote_by_dimension_sorted_worst_first(conn: sqlite3.Connection) -> None:
    save(
        conn,
        T0,
        [
            dep(T0 + timedelta(minutes=1), line="Bus X34", operator="RMV-Bus", trip="1", rt_delay=None),
            dep(T0 + timedelta(minutes=2), line="Bus 1", operator="SWG", trip="2"),
            dep(T0 + timedelta(minutes=3), line="Bus 1", operator="SWG", trip="3", rt_delay=None),
            dep(T0 + timedelta(minutes=4), line="Bus 1", operator="", trip="4"),
        ],
    )
    states = metrics.trip_states(conn, T0, T0 + timedelta(hours=1), 30)
    lines = metrics.quote_by(states, "line")
    assert [(r.key, r.quote) for r in lines] == [
        ("Bus X34 · RMV-Bus", 0.0),
        ("Bus 1 · SWG", 0.5),
        ("Bus 1", 1.0),
    ]
    ops = metrics.quote_by(states, "operator")
    assert [r.key for r in ops] == ["RMV-Bus", "SWG", metrics.UNKNOWN]


def test_dimension_sums_match_overall(conn: sqlite3.Connection) -> None:
    """Gegenrechnung: Summe je Dimension = Gesamtzahl."""
    for i in range(6):
        ts = T0 + timedelta(minutes=10 * i)
        save(conn, ts, Generator(seed=i).departures(ts))
    states = metrics.trip_states(conn, T0, T0 + timedelta(hours=2), 30)
    total = metrics.overall(states)
    assert total.trips > 20
    for dim in metrics.DIMENSIONS:
        rows = metrics.quote_by(states, dim)
        assert sum(r.trips for r in rows) == total.trips
        assert sum(r.with_rt for r in rows) == total.with_rt
        assert sum(r.cancelled for r in rows) == total.cancelled
    series = metrics.timeseries(states, TZ, "hour")
    assert sum(r.trips for _b, _k, r in series) == total.trips


def test_empty_data(conn: sqlite3.Connection) -> None:
    states = metrics.trip_states(conn, T0, T0 + timedelta(hours=1), 30)
    assert states == [] and metrics.overall(states).quote is None
    assert metrics.quote_by(states, "line") == [] and metrics.timeseries(states, TZ) == []


def test_run_measurements(conn: sqlite3.Connection) -> None:
    for i in range(3):
        ts = T0 + timedelta(minutes=10 * i)
        save(conn, ts, [dep(ts + timedelta(minutes=5), trip=f"t{i}", rt_delay=None if i else 0)])
    meas = metrics.run_measurements(conn, T0 - timedelta(hours=1), 30, "line")
    assert [(m.eligible, m.with_rt) for m in meas["Bus 1 · SWG"]] == [(1, 1), (1, 0), (1, 0)]


def test_db_timestamps_roundtrip() -> None:
    ts = datetime(2026, 3, 29, 3, 30, tzinfo=TZ)  # nach Zeitumstellung
    assert db.from_db_ts(db.to_db_ts(ts)) == ts
