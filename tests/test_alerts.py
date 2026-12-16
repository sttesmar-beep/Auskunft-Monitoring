import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from rmv_monitor import alerts, db
from rmv_monitor.config import Config
from rmv_monitor.db import RunResult
from tests.helpers import TZ, dep

T0 = datetime(2026, 12, 16, 10, 0, tzinfo=TZ)


def fill(
    conn: sqlite3.Connection, runs: int, start: datetime, rt: bool, line: str = "Bus 1", op: str = "SWG"
) -> datetime:
    ts = start
    for i in range(runs):
        ts = start + timedelta(minutes=10 * i)
        deps = [
            dep(
                ts + timedelta(minutes=m),
                line=line,
                operator=op,
                trip=f"{line}-{ts:%H%M}-{m}",
                rt_delay=0 if rt else None,
            )
            for m in (5, 15)
        ]
        db.save_run(conn, RunResult("936433", ts, True, "net", deps))
    return ts


def kinds(findings: list[alerts.Finding]) -> set[str]:
    return {f.key for f in findings}


def quiet(cfg: Config) -> Config:
    """Nur die Regel unter Test aktiv lassen."""
    return replace(
        cfg,
        alerts=replace(
            cfg.alerts, always_on_time_days=0, never_rt_min_trips=10_000, low_quote_min_trips=10_000
        ),
    )


def test_outage_detected_after_n_runs(conn: sqlite3.Connection, cfg: Config) -> None:
    cfg = quiet(cfg)
    last = fill(conn, 12, T0, rt=True)
    last = fill(conn, 2, last + timedelta(minutes=10), rt=False)
    assert "outage:line:Bus 1 · SWG" not in kinds(alerts.evaluate(conn, cfg, last))
    last = fill(conn, 1, last + timedelta(minutes=10), rt=False)
    found = kinds(alerts.evaluate(conn, cfg, last))
    assert {"outage:line:Bus 1 · SWG", "outage:operator:SWG"} <= found


def test_no_outage_for_line_that_never_had_realtime(conn: sqlite3.Connection, cfg: Config) -> None:
    cfg = quiet(cfg)
    last = fill(conn, 15, T0, rt=False)
    assert not any(k.startswith("outage") for k in kinds(alerts.evaluate(conn, cfg, last)))


def test_never_rt_and_low_quote(conn: sqlite3.Connection, cfg: Config) -> None:
    a = replace(cfg.alerts, always_on_time_days=0, low_quote_min_trips=5, low_quote_threshold=0.85)
    cfg = replace(cfg, alerts=a)
    last = fill(conn, 6, T0, rt=False, line="Bus X34", op="RMV")
    found = kinds(alerts.evaluate(conn, cfg, last))
    assert "never_rt:line:Bus X34 · RMV" in found
    assert "low_quote:gesamt" in found


def test_always_on_time(conn: sqlite3.Connection, cfg: Config) -> None:
    last = fill(conn, 12, T0, rt=True)
    assert "always_on_time:line:Bus 1 · SWG" in kinds(alerts.evaluate(conn, cfg, last))


def test_collector_failures(conn: sqlite3.Connection, cfg: Config) -> None:
    for i in range(3):
        db.save_run(conn, RunResult("936433", T0 + timedelta(minutes=10 * i), False, None, [], "HTTP 403"))
    found = alerts.evaluate(conn, cfg, T0 + timedelta(minutes=30))
    f = next(f for f in found if f.kind == "collector")
    assert "HTTP 403" in f.detail


def test_state_new_reminder_resolved(conn: sqlite3.Connection, cfg: Config) -> None:
    sent: list[tuple[str, str]] = []
    f = alerts.Finding("x:1", "outage", "Linie 'Ö' 50%_;", "Details")

    def send(subject: str, body: str) -> None:
        sent.append((subject, body))

    def step(now: datetime, findings: list[alerts.Finding]) -> alerts.Notification:
        note = alerts.update_state(conn, findings, now, reminder_hours=24)
        if not note.empty:
            send(note.subject(), note.body())
            alerts.mark_sent(conn, note, now)
        return note

    assert step(T0, [f]).new == [f]
    assert step(T0 + timedelta(hours=1), [f]).empty
    assert step(T0 + timedelta(hours=25), [f]).reminders == [f]
    assert step(T0 + timedelta(hours=26), []).resolved[0].key == "x:1"
    assert step(T0 + timedelta(hours=27), []).empty
    assert step(T0 + timedelta(hours=28), [f]).new == [f]  # erneut aufgetreten
    assert len(sent) == 4
    assert "Linie 'Ö' 50%_;" in sent[0][1] and "1 neu" in sent[0][0]


def test_mail_failure_retries(conn: sqlite3.Connection, cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    f = alerts.Finding("x:1", "collector", "A", "B")
    monkeypatch.setattr(alerts, "evaluate", lambda *_a: [f])

    def boom(_s: str, _b: str) -> None:
        raise OSError("SMTP down")

    alerts.run_alerts(conn, cfg, T0, boom)
    calls: list[str] = []
    note = alerts.run_alerts(conn, cfg, T0 + timedelta(minutes=10), lambda s, _b: calls.append(s))
    assert note.new == [f] and len(calls) == 1
    assert alerts.run_alerts(conn, cfg, T0 + timedelta(minutes=20), lambda s, _b: calls.append(s)).empty


def test_without_mail_only_logs(
    conn: sqlite3.Connection, cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(alerts, "evaluate", lambda *_a: [alerts.Finding("k", "collector", "s", "d")])
    assert alerts.run_alerts(conn, cfg, T0, None).new
    assert alerts.run_alerts(conn, cfg, T0 + timedelta(minutes=10), None).empty


def board_runs(conn: sqlite3.Connection, stop_id: str, start: datetime, pattern: str) -> datetime:
    """Messungen nach Muster: R = mit Echtzeit, N = ohne Echtzeit, F = fehlgeschlagen, C = nur Ausfälle."""
    ts = start
    for i, kind in enumerate(pattern):
        ts = start + timedelta(minutes=10 * i)
        p = ts + timedelta(minutes=5)
        if kind == "F":
            db.save_run(conn, RunResult(stop_id, ts, False, None, [], "Timeout"))
            continue
        deps = [
            dep(
                p,
                stop_id=stop_id,
                trip=f"{stop_id}-{i}-{m}",
                rt_delay=0 if kind == "R" and m == 0 else None,
                cancelled=kind == "C",
            )
            for m in range(3)
        ]
        db.save_run(conn, RunResult(stop_id, ts, True, "net", deps))
    return ts


def no_rt_keys(conn: sqlite3.Connection, cfg: Config, now: datetime) -> set[str]:
    return {k for k in kinds(alerts.evaluate(conn, quiet(cfg), now)) if k.startswith("no_rt")}


def test_no_rt_at_stop(conn: sqlite3.Connection, cfg: Config) -> None:
    """Seit mindestens 15 min Abfahrten, aber keine einzige Prognose (Takt 10 min -> nach 20 min)."""
    stop = cfg.stops[0].id
    last = board_runs(conn, stop, T0, "RRNN")
    assert no_rt_keys(conn, cfg, last) == set()
    last = board_runs(conn, stop, last + timedelta(minutes=10), "N")
    assert no_rt_keys(conn, cfg, last) == {f"no_rt_stop:{stop}"}
    f = next(f for f in alerts.evaluate(conn, quiet(cfg), last) if f.kind == "no_rt_stop")
    assert cfg.stops[0].name in f.subject and "seit 16.12. 10:20" in f.detail
    assert "3 Messungen" in f.detail and "9 Abfahrten" in f.detail
    last = board_runs(conn, stop, last + timedelta(minutes=10), "R")  # eine einzige Prognose genügt
    assert no_rt_keys(conn, cfg, last) == set()


def test_no_rt_ignores_failed_and_empty_runs(conn: sqlite3.Connection, cfg: Config) -> None:
    """Fehlgeschlagene Messungen und Tafeln nur mit Ausfällen zählen weder für noch gegen den Alarm."""
    stop = cfg.stops[0].id
    last = board_runs(conn, stop, T0, "NFNCFN")
    assert no_rt_keys(conn, cfg, last) == {f"no_rt_stop:{stop}"}


def test_no_rt_failed_runs_do_not_hide_realtime(conn: sqlite3.Connection, cfg: Config) -> None:
    stop = cfg.stops[0].id
    last = board_runs(conn, stop, T0, "RFCFNN")  # zählbar: R, N, N -> die Prognose ist noch im Fenster
    assert no_rt_keys(conn, cfg, last) == set()


def test_no_rt_only_configured_stops_and_switch_off(conn: sqlite3.Connection, cfg: Config) -> None:
    last = board_runs(conn, "entfernt", T0, "NNNN")
    assert no_rt_keys(conn, cfg, last) == set()  # nicht (mehr) konfiguriert -> kein Dauer-Alarm
    stop = cfg.stops[0].id
    last = board_runs(conn, stop, T0, "NNN")
    off = replace(cfg, alerts=replace(cfg.alerts, no_rt_stop_minutes=0))
    assert no_rt_keys(conn, off, last) == set()


def test_no_rt_all_stops(conn: sqlite3.Connection, cfg: Config) -> None:
    """Alle Haltestellen gleichzeitig ohne Echtzeit -> Sammelmeldung (Hintergrundsystem?)."""
    from rmv_monitor.config import Stop

    cfg = replace(cfg, stops=(Stop("A1", "Ä-Halt 'eins'"), Stop("B2", "B-Halt 50%_;")))
    last = board_runs(conn, "A1", T0, "NNN")
    board_runs(conn, "B2", T0, "RNN")
    assert no_rt_keys(conn, cfg, last) == {"no_rt_stop:A1"}
    last = board_runs(conn, "B2", T0 + timedelta(minutes=30), "N")
    assert no_rt_keys(conn, cfg, last) == {"no_rt_stop:A1", "no_rt_stop:B2", "no_rt_all"}
    f = next(f for f in alerts.evaluate(conn, quiet(cfg), last) if f.kind == "no_rt_all")
    assert "2 Haltestellen" in f.detail


def test_no_rt_all_needs_two_stops(conn: sqlite3.Connection, cfg: Config) -> None:
    stop = cfg.stops[0].id
    last = board_runs(conn, stop, T0, "NNN")
    assert "no_rt_all" not in no_rt_keys(conn, cfg, last)  # bei nur einer Haltestelle doppelt gemoppelt


def test_low_quote_off_by_default(conn: sqlite3.Connection, cfg: Config) -> None:
    last = fill(conn, 12, T0, rt=False)
    assert cfg.alerts.low_quote_threshold == 0
    assert "low_quote:gesamt" not in kinds(alerts.evaluate(conn, cfg, last))


def test_no_rt_needs_recent_measurement(conn: sqlite3.Connection, cfg: Config) -> None:
    """Zuletzt nur gestörte Messungen: keine Aussage über Echtzeit (dafür gibt es „Erfassung gestört“)."""
    stop = cfg.stops[0].id
    last = board_runs(conn, stop, T0, "NNNFF")
    assert no_rt_keys(conn, cfg, last) == set()


def test_no_rt_all_independent_of_stop_rule(conn: sqlite3.Connection, cfg: Config) -> None:
    from rmv_monitor.config import Stop

    a = replace(cfg.alerts, no_rt_stop_minutes=0, no_rt_all_minutes=15)
    cfg = replace(cfg, stops=(Stop("A1", "A"), Stop("B2", "B")), alerts=a)
    board_runs(conn, "A1", T0, "NNN")
    last = board_runs(conn, "B2", T0, "NNN")
    assert no_rt_keys(conn, cfg, last) == {"no_rt_all"}
    f = next(f for f in alerts.evaluate(conn, quiet(cfg), last) if f.kind == "no_rt_all")
    assert "seit mindestens 15 min" in f.detail
