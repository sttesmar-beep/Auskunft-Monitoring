"""Alarme zur Qualität der Erfassung: „Erfassung unplausibel“ und „Messrunde zu lang“."""

import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta

from rmv_monitor import alerts, db, metrics
from rmv_monitor.config import Config, Stop
from rmv_monitor.db import RunResult
from tests.helpers import TZ, dep

T0 = datetime(2026, 12, 9, 10, 0, tzinfo=TZ)  # eine Woche vor NOW
NOW = datetime(2026, 12, 16, 10, 0, tzinfo=TZ)
STOP = "3011016"


def run(
    conn: sqlite3.Connection,
    ts: datetime,
    n: int,
    source: str = "net",
    stop_id: str = STOP,
    duration_s: float = 20.0,
    ok: bool = True,
) -> None:
    deps = [
        dep(ts + timedelta(minutes=m), stop_id=stop_id, trip=f"{stop_id}-{ts:%d%H%M}-{m}", rt_delay=0)
        for m in range(n)
    ]
    db.save_run(
        conn,
        RunResult(
            stop_id, ts, ok, source if ok else None, deps if ok else [], None if ok else "x", duration_s
        ),
    )


def baseline(conn: sqlite3.Connection, n: int = 40, days: int = 7, stop_id: str = STOP) -> None:
    """An den Vortagen zur gleichen Uhrzeit je 3 Messungen mit n Abfahrten."""
    for d in range(1, days + 1):
        for m in (-20, 0, 20):
            run(conn, NOW - timedelta(days=d, minutes=m), n, stop_id=stop_id)


def found(conn: sqlite3.Connection, cfg: Config, now: datetime = NOW) -> dict[str, alerts.Finding]:
    return {f.key: f for f in alerts.evaluate(conn, cfg, now) if f.kind in ("implausible", "slow_cycle")}


def test_kinds_and_labels_exist() -> None:
    assert alerts.KIND_LABELS["implausible"] == "Erfassung unplausibel"
    assert alerts.KIND_LABELS["slow_cycle"] == "Messrunde zu lang"
    assert alerts.ok_text("implausible") == "Erfassung wieder plausibel"


def test_dom_source_is_implausible(conn: sqlite3.Connection, cfg: Config) -> None:
    for i in range(3):
        run(conn, NOW - timedelta(minutes=10 * (2 - i)), 20, source="dom")
    f = found(conn, cfg)[f"implausible:{STOP}"]
    assert "Ersatzweg" in f.detail
    assert f.subject == f"Gießen Bahnhof ({STOP})"


def test_two_dom_runs_are_not_enough(conn: sqlite3.Connection, cfg: Config) -> None:
    run(conn, NOW - timedelta(minutes=30), 20)
    run(conn, NOW - timedelta(minutes=10), 20, source="dom")
    run(conn, NOW, 20, source="dom")
    assert not found(conn, cfg)


def test_failed_runs_do_not_count(conn: sqlite3.Connection, cfg: Config) -> None:
    """Fehlgeschlagene Messungen sind „Erfassung gestört“, nicht „unplausibel“."""
    for i in range(3):
        run(conn, NOW - timedelta(minutes=10 * i), 0, ok=False)
    assert not found(conn, cfg)


def test_few_departures_compared_to_usual(conn: sqlite3.Connection, cfg: Config) -> None:
    baseline(conn, n=40)
    for i in range(3):
        run(conn, NOW - timedelta(minutes=10 * (2 - i)), 11)  # 27 % von 40
    f = found(conn, cfg)[f"implausible:{STOP}"]
    assert "11 Abfahrten" in f.detail and "40" in f.detail


def test_departures_at_threshold_are_fine(conn: sqlite3.Connection, cfg: Config) -> None:
    baseline(conn, n=40)
    run(conn, NOW - timedelta(minutes=20), 12)  # genau 30 %
    run(conn, NOW - timedelta(minutes=10), 5)
    run(conn, NOW, 5)
    assert not found(conn, cfg)


def test_no_baseline_no_alarm(conn: sqlite3.Connection, cfg: Config) -> None:
    """Weniger als 5 Vergleichsmessungen (neue Haltestelle): keine Aussage."""
    baseline(conn, n=40, days=1)
    for i in range(3):
        run(conn, NOW - timedelta(minutes=10 * i), 1)
    assert not found(conn, cfg)


def test_baseline_uses_same_time_of_day(conn: sqlite3.Connection, cfg: Config) -> None:
    """Nachts sind wenige Abfahrten normal: verglichen wird mit der gleichen Uhrzeit (± 1 h)."""
    night = NOW.replace(hour=1)
    for d in range(1, 8):
        run(conn, night - timedelta(days=d), 3)
        run(conn, NOW - timedelta(days=d), 40)
    for i in range(3):
        run(conn, night - timedelta(minutes=10 * i), 3)
    assert not found(conn, cfg, night)


def test_rule_can_be_switched_off(conn: sqlite3.Connection, cfg: Config) -> None:
    for i in range(3):
        run(conn, NOW - timedelta(minutes=10 * i), 20, source="dom")
    off = replace(cfg, alerts=replace(cfg.alerts, implausible_runs=0))
    assert not found(conn, off)


def test_only_queried_stops(conn: sqlite3.Connection, cfg: Config) -> None:
    for i in range(3):
        run(conn, NOW - timedelta(minutes=10 * i), 20, source="dom", stop_id="999999")
    assert not found(conn, cfg)


def two_stops(cfg: Config, interval_min: int = 10) -> Config:
    return replace(
        cfg,
        stops=(Stop(STOP, "Gießen Bahnhof"), Stop("3000010", "Frankfurt 'Hbf' 50%_;")),
        schedule=replace(cfg.schedule, interval_min=interval_min, pause_between_stops_s=5),
    )


def test_slow_cycle(conn: sqlite3.Connection, cfg: Config) -> None:
    cfg = two_stops(cfg)
    run(conn, NOW, 30, duration_s=250)
    run(conn, NOW, 30, stop_id="3000010", duration_s=230)  # 250 + 230 + 5 = 485 s > 80 % von 600 s
    f = found(conn, cfg)["slow_cycle"]
    assert f.subject == "Messrunde"
    assert "8 min" in f.detail and "10 min" in f.detail


def test_cycle_below_share_is_fine(conn: sqlite3.Connection, cfg: Config) -> None:
    cfg = two_stops(cfg)
    run(conn, NOW, 30, duration_s=240)
    run(conn, NOW, 30, stop_id="3000010", duration_s=230)  # 475 s < 480 s
    assert not found(conn, cfg)


def test_slow_cycle_uses_latest_run_and_can_be_off(conn: sqlite3.Connection, cfg: Config) -> None:
    cfg = two_stops(cfg)
    run(conn, NOW - timedelta(minutes=10), 30, duration_s=500)
    run(conn, NOW, 30, duration_s=20)
    run(conn, NOW, 30, stop_id="3000010", duration_s=500)
    assert "slow_cycle" in found(conn, cfg)
    off = replace(cfg, alerts=replace(cfg.alerts, slow_cycle_share=0.0))
    assert not found(conn, off)
    run(conn, NOW + timedelta(minutes=10), 30, stop_id="3000010", duration_s=20)
    assert not found(conn, cfg, NOW + timedelta(minutes=10))


def test_old_runs_do_not_count_for_cycle(conn: sqlite3.Connection, cfg: Config) -> None:
    """Messungen von gestern (z. B. vor einer Störung) zählen nicht."""
    cfg = two_stops(cfg)
    run(conn, NOW - timedelta(days=2), 30, duration_s=900)
    assert not found(conn, cfg)


def test_cycle_estimate(conn: sqlite3.Connection, cfg: Config) -> None:
    cfg = two_stops(cfg)
    run(conn, NOW, 30, duration_s=100)
    run(conn, NOW, 30, stop_id="3000010", duration_s=50.5)
    ids = [s.id for s in cfg.stops]
    assert metrics.cycle_estimate_s(conn, ids, 5, NOW - timedelta(days=1)) == 155.5
    assert metrics.cycle_estimate_s(conn, ids, 5, NOW + timedelta(minutes=1)) is None
    assert metrics.cycle_estimate_s(conn, [], 5, NOW - timedelta(days=1)) is None
