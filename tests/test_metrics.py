import sqlite3
from datetime import datetime, timedelta
from typing import Any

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


def test_rt_streaks(conn: sqlite3.Connection) -> None:
    """Über alle Haltestellen: Folge ohne Prognose beginnt nach der letzten Prognose (gleich wo)."""
    later = T0 + timedelta(minutes=25)

    def one(ts: datetime, stop: str, trip: str, planned: datetime, **kw: Any) -> None:
        save(conn, ts, [dep(planned, trip=trip, stop_id=stop, **kw)], stop_id=stop)

    one(T0, "1", "a", T0 + timedelta(minutes=5), rt_delay=0)
    one(T0 + timedelta(minutes=10), "1", "t1", T0 + timedelta(minutes=15), rt_delay=None)
    one(T0 + timedelta(minutes=20), "2", "t2", later, rt_delay=None)
    one(T0 + timedelta(minutes=21), "2", "t2", later, rt_delay=None)  # dieselbe Fahrt, zählt einmal
    one(T0 + timedelta(minutes=22), "3", "x", later, cancelled=True, rt_delay=None)  # Ausfall zählt nicht
    end = T0 + timedelta(minutes=22)
    s = metrics.rt_streaks(conn, T0 - timedelta(hours=1), end, 30, "line")["Bus 1 · SWG"]
    assert (s.last_rt, s.first, s.trips, s.stops) == (T0, T0 + timedelta(minutes=10), 2, 2)
    assert s.last_obs == T0 + timedelta(minutes=21)
    op = metrics.rt_streaks(conn, T0 + timedelta(minutes=5), end, 30, "operator")["SWG"]
    assert op.last_rt is None and op.first == T0 + timedelta(minutes=10)


def test_db_timestamps_roundtrip() -> None:
    ts = datetime(2026, 3, 29, 3, 30, tzinfo=TZ)  # nach Zeitumstellung
    assert db.from_db_ts(db.to_db_ts(ts)) == ts


def test_stop_runs_and_status(conn: sqlite3.Connection) -> None:
    """Tafel-Sicht je Messung: alle Abfahrten, unabhängig vom Horizont; Ampel je Haltestelle."""
    far = T0 + timedelta(minutes=90)  # außerhalb des Horizonts, zählt hier trotzdem
    save(conn, T0, [dep(far, trip="A", rt_delay=2), dep(far, trip="B", rt_delay=None)], stop_id="S'1")
    save(conn, T0 + timedelta(minutes=10), [dep(far, trip="C", rt_delay=None)], stop_id="S'1")
    db.save_run(conn, RunResult("S%2", T0, False, None, [], "HTTP 403"))
    save(conn, T0, [dep(far, trip="D", cancelled=True, rt_delay=None)], stop_id="S_3")
    save(conn, T0 - timedelta(days=2), [dep(far, trip="E")], stop_id="alt")

    runs = metrics.stop_runs(conn, T0 - timedelta(hours=1))
    assert sorted(runs) == ["S%2", "S'1", "S_3"]  # „alt“ liegt vor dem Zeitraum
    first, second = runs["S'1"]
    assert (first.departures, first.with_rt, first.cancelled) == (2, 1, 0)
    assert (second.departures, second.with_rt) == (1, 0) and second.run_ts > first.run_ts
    assert runs["S%2"][0].error == "HTTP 403" and not runs["S%2"][0].ok
    assert (runs["S_3"][0].departures, runs["S_3"][0].cancelled) == (0, 1)

    status = {k: metrics.stop_status(v[-1]) for k, v in runs.items()}
    assert status == {"S'1": "no_rt", "S%2": "failed", "S_3": "no_departures"}
    assert metrics.stop_status(runs["S'1"][0]) == "ok"
    assert metrics.stop_status(None) == "no_data"
