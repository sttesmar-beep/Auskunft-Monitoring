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


def test_outage_detected_after_window(conn: sqlite3.Connection, cfg: Config) -> None:
    """Betreiber: erst nach 30 min ohne Prognose (Standard); Linien ohne Überwachung nie."""
    cfg = quiet(cfg)
    last = fill(conn, 12, T0, rt=True)
    start = last + timedelta(minutes=10)
    last = fill(conn, 3, start, rt=False)
    assert "outage:operator:SWG" not in kinds(alerts.evaluate(conn, cfg, last))
    last = fill(conn, 1, last + timedelta(minutes=10), rt=False)
    found = kinds(alerts.evaluate(conn, cfg, last))
    assert "outage:operator:SWG" in found and not any(":line:" in k for k in found)


def test_no_outage_for_line_that_never_had_realtime(conn: sqlite3.Connection, cfg: Config) -> None:
    cfg = quiet(cfg)
    last = fill(conn, 15, T0, rt=False)
    assert not any(k.startswith("outage") for k in kinds(alerts.evaluate(conn, cfg, last)))


def test_never_rt_and_low_quote(conn: sqlite3.Connection, cfg: Config) -> None:
    a = replace(cfg.alerts, always_on_time_days=0, low_quote_min_trips=5, low_quote_threshold=0.85)
    cfg = replace(cfg, alerts=a)
    fill(conn, 6, T0 - timedelta(days=3) + timedelta(hours=1), rt=False, line="Bus X34", op="RMV")
    last = fill(conn, 6, T0, rt=False, line="Bus X34", op="RMV")
    found = alerts.evaluate(conn, cfg, last)
    assert "never_rt:line:Bus X34 · RMV" in kinds(found)
    assert "low_quote:gesamt" in kinds(found)
    hint = next(f for f in found if f.kind == "never_rt")
    assert hint.detail.startswith("seit 13.12. 11:05 keine Prognose")  # tatsächlicher Beginn, nicht „3 Tage“


def test_never_rt_and_always_on_time_need_full_period(conn: sqlite3.Connection, cfg: Config) -> None:
    """Neue Linie/Haltestelle: nach einer Stunde Daten noch kein „seit 3 Tagen“-Hinweis."""
    a = replace(cfg.alerts, always_on_time_min_trips=5)
    cfg = replace(cfg, alerts=a)
    fill(conn, 8, T0, rt=False, line="Bus 99", op="Neu GmbH")
    last = fill(conn, 8, T0, rt=True, line="Bus 7", op="Neu GmbH")
    found = kinds(alerts.evaluate(conn, cfg, last))
    assert not [k for k in found if k.startswith(("never_rt", "always_on_time"))], found


def test_always_on_time(conn: sqlite3.Connection, cfg: Config) -> None:
    fill(conn, 4, T0 - timedelta(days=cfg.alerts.always_on_time_days) + timedelta(hours=3), rt=True)
    last = fill(conn, 12, T0, rt=True)
    assert "always_on_time:line:Bus 1 · SWG" in kinds(alerts.evaluate(conn, cfg, last))


def test_collector_failures(conn: sqlite3.Connection, cfg: Config) -> None:
    stop_id = cfg.stops[0].id
    for i in range(3):
        db.save_run(conn, RunResult(stop_id, T0 + timedelta(minutes=10 * i), False, None, [], "HTTP 403"))
    found = alerts.evaluate(conn, cfg, T0 + timedelta(minutes=30))
    f = next(f for f in found if f.kind == "collector")
    assert f.key == f"collector:{stop_id}" and "HTTP 403" in f.detail


def test_collector_failures_only_for_queried_stops(conn: sqlite3.Connection, cfg: Config) -> None:
    """Deaktivierte/gelöschte Haltestelle: ihre alten Fehlmessungen lösen keinen neuen Alarm aus
    (sonst neue Meldung nach dem stillen Beenden und später eine falsche OK-Meldung)."""
    for i in range(3):
        db.save_run(conn, RunResult("936433", T0 + timedelta(minutes=10 * i), False, None, [], "Timeout"))
    assert "936433" not in [s.id for s in cfg.stops]
    found = alerts.evaluate(conn, cfg, T0 + timedelta(minutes=40))
    assert not [f for f in found if f.kind == "collector"]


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
    assert sent[0][0] == "[RMV-Monitor] ALARM: Ausfall Echtzeit Betreiber – Linie 'Ö' 50%_;"
    assert "Linie 'Ö' 50%_;" in sent[0][1]
    assert sent[1][0] == "[RMV-Monitor] ALARM (weiterhin): Ausfall Echtzeit Betreiber – Linie 'Ö' 50%_;"
    assert sent[2][0] == "[RMV-Monitor] OK: Echtzeit wieder da – Linie 'Ö' 50%_;"
    assert "Dauer 1 d 2 h" in sent[2][1]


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


class Outbox:
    def __init__(self) -> None:
        self.mails: list[tuple[str, str]] = []

    def __call__(self, subject: str, body: str) -> None:
        self.mails.append((subject, body))

    def subjects(self) -> list[str]:
        return [m[0] for m in self.mails]


def active_keys(conn: sqlite3.Connection) -> set[str]:
    return {r["key"] for r in alerts.active_alerts(conn)}


def test_off_kinds(conn: sqlite3.Connection, cfg: Config) -> None:
    stop = cfg.stops[0].id
    last = board_runs(conn, stop, T0, "NNN")
    off = replace(cfg, alerts=replace(cfg.alerts, off_kinds=("no_rt_stop",)))
    assert no_rt_keys(conn, cfg, last) == {f"no_rt_stop:{stop}"}
    assert no_rt_keys(conn, off, last) == set()


def test_only_mail_kinds_are_mailed(
    conn: sqlite3.Connection, cfg: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nicht ausgewählte Alarmarten nur im Dashboard; wird die Art später ausgewählt, kommt die Mail."""
    found = [alerts.Finding("outage:operator:SWG", "outage", "Betreiber SWG", "d")]
    monkeypatch.setattr(alerts, "evaluate", lambda *_a: found)
    out = Outbox()
    assert cfg.alerts.mail_kinds == ("collector", "no_rt_stop", "no_rt_all", "implausible", "slow_cycle")
    alerts.run_alerts(conn, cfg, T0, out)
    alerts.run_alerts(conn, cfg, T0 + timedelta(minutes=10), out)
    assert out.mails == [] and active_keys(conn) == {"outage:operator:SWG"}
    found.append(alerts.Finding("collector:1", "collector", "Halt", "Timeout"))
    alerts.run_alerts(conn, cfg, T0 + timedelta(minutes=20), out)
    assert out.subjects() == ["[RMV-Monitor] ALARM: Erfassung gestört – Halt"]
    more = replace(cfg, alerts=replace(cfg.alerts, mail_kinds=("collector", "outage")))
    alerts.run_alerts(conn, more, T0 + timedelta(minutes=30), out)
    assert out.subjects()[-1] == "[RMV-Monitor] ALARM: Ausfall Echtzeit Betreiber – Betreiber SWG"
    found.clear()
    alerts.run_alerts(conn, cfg, T0 + timedelta(minutes=40), out)  # behoben: nur die gemailten melden
    assert out.subjects()[-1] == "[RMV-Monitor] OK: 2 Alarme behoben"


def test_ok_only_when_realtime_is_seen_again(conn: sqlite3.Connection, cfg: Config) -> None:
    """Gestörte Messungen beenden den Alarm nicht – erst eine angezeigte Prognose („Echtzeit wieder da“)."""
    stop = cfg.stops[0]
    out = Outbox()
    last = board_runs(conn, stop.id, T0, "NNN")
    alerts.run_alerts(conn, cfg, last, out)
    assert out.subjects() == [f"[RMV-Monitor] ALARM: Keine Echtzeit an Haltestelle – {stop.name} ({stop.id})"]
    for i in (3, 4):  # Messungen gestört: kein falsches „behoben“
        last = board_runs(conn, stop.id, T0 + timedelta(minutes=10 * i), "F")
        alerts.run_alerts(conn, cfg, last, out)
        assert len(out.mails) == 1 and f"no_rt_stop:{stop.id}" in active_keys(conn)
    detail = next(r["detail"] for r in alerts.active_alerts(conn) if r["kind"] == "no_rt_stop")
    assert "noch keine Prognose" in detail
    last = board_runs(conn, stop.id, T0 + timedelta(minutes=50), "R")
    alerts.run_alerts(conn, cfg, last, out)
    subject, body = out.mails[-1]
    assert subject == f"[RMV-Monitor] OK: Echtzeit wieder da – {stop.name} ({stop.id})"
    assert "Dauer 30 min" in body and "16.12. 10:20 bis 10:50" in body
    assert active_keys(conn) == set()


def test_ok_for_all_stops_when_any_stop_has_realtime(conn: sqlite3.Connection, cfg: Config) -> None:
    from rmv_monitor.config import Stop

    cfg = quiet(replace(cfg, stops=(Stop("A1", "A-Halt"), Stop("B2", "B-Halt"))))
    out = Outbox()
    board_runs(conn, "A1", T0, "NNN")
    last = board_runs(conn, "B2", T0, "NNN")
    alerts.run_alerts(conn, cfg, last, out)
    assert active_keys(conn) == {"no_rt_all", "no_rt_stop:A1", "no_rt_stop:B2"}
    assert out.subjects() == ["[RMV-Monitor] ALARM: 3 neu"]
    for i in (3, 4):
        board_runs(conn, "A1", T0 + timedelta(minutes=10 * i), "F")
        last = board_runs(conn, "B2", T0 + timedelta(minutes=10 * i), "F")
        alerts.run_alerts(conn, cfg, last, out)
    assert len(out.mails) == 1 and len(active_keys(conn)) == 3
    board_runs(conn, "A1", T0 + timedelta(minutes=50), "R")
    last = board_runs(conn, "B2", T0 + timedelta(minutes=50), "N")
    alerts.run_alerts(conn, cfg, last, out)
    assert out.subjects()[-1] == "[RMV-Monitor] OK: 2 Alarme behoben"
    assert "[OK: Echtzeit wieder da] alle Haltestellen" in out.mails[-1][1]
    assert active_keys(conn) == {"no_rt_stop:B2"}


def test_switched_off_rule_resolves(conn: sqlite3.Connection, cfg: Config) -> None:
    stop = cfg.stops[0].id
    out = Outbox()
    last = board_runs(conn, stop, T0, "NNN")
    alerts.run_alerts(conn, cfg, last, out)
    off = replace(cfg, alerts=replace(cfg.alerts, no_rt_stop_minutes=0))
    alerts.run_alerts(conn, off, last + timedelta(minutes=10), out)
    assert active_keys(conn) == set()
    assert out.subjects()[-1].startswith("[RMV-Monitor] OK:")


def test_silently_ended_alarm_can_come_back(conn: sqlite3.Connection) -> None:
    """Still beendet, später erneut aufgetreten: neuer Alarm ohne den alten Grund, wieder mit Mail."""
    f = alerts.Finding("no_rt_stop:1", "no_rt_stop", "A", "d")
    alerts.mark_sent(conn, alerts.update_state(conn, [f], T0, 24), T0)
    with conn:
        assert (
            alerts.end_silently(conn, ["no_rt_stop:1", "gibt_es_nicht"], T0, "beendet (Haltestelle entfernt)")
            == 1
        )
    assert alerts.update_state(conn, [], T0 + timedelta(minutes=10), 24).empty  # keine OK-Mail
    note = alerts.update_state(conn, [f], T0 + timedelta(hours=1), 24)
    assert note.new == [f]
    row = alerts.recent_alerts(conn, T0)[0]
    assert row["end_note"] is None and row["resolved_ts"] is None


def _row(conn: sqlite3.Connection, key: str) -> sqlite3.Row:
    row: sqlite3.Row = conn.execute("SELECT * FROM alerts WHERE key = ?", (key,)).fetchone()
    return row


def test_acknowledge_stops_reminders_until_resolved(conn: sqlite3.Connection) -> None:
    f = alerts.Finding("collector:1", "collector", "Halt 'Ä' 50%_;", "Timeout")
    note = alerts.update_state(conn, [f], T0, reminder_hours=2)
    alerts.mark_sent(conn, note, T0)
    assert alerts.acknowledge(conn, "collector:1", T0 + timedelta(minutes=5))
    assert not alerts.acknowledge(conn, "collector:1", T0 + timedelta(minutes=6))  # schon quittiert
    assert not alerts.acknowledge(conn, "gibt-es-nicht", T0)
    [a] = alerts.active_alerts(conn)
    assert a["ack_ts"] == db.to_db_ts(T0 + timedelta(minutes=5))
    later = alerts.update_state(conn, [f], T0 + timedelta(hours=3), reminder_hours=2)
    assert later.empty  # keine Erinnerung nach dem Quittieren
    gone = alerts.update_state(conn, [], T0 + timedelta(hours=4), reminder_hours=2)
    assert [x.key for x in gone.resolved] == ["collector:1"]  # OK-Meldung wie gewohnt
    again = alerts.update_state(conn, [f], T0 + timedelta(hours=5), reminder_hours=2)
    assert [x.key for x in again.new] == ["collector:1"]
    assert _row(conn, "collector:1")["ack_ts"] is None  # neue Störung = nicht quittiert


def test_end_manually_is_silent_and_returns_if_cause_persists(conn: sqlite3.Connection) -> None:
    f = alerts.Finding("no_rt_stop:1", "no_rt_stop", "Halt", "keine Prognose")
    alerts.mark_sent(conn, alerts.update_state(conn, [f], T0, reminder_hours=24), T0)
    assert alerts.end_manually(conn, "no_rt_stop:1", T0 + timedelta(minutes=5))
    assert not alerts.end_manually(conn, "no_rt_stop:1", T0 + timedelta(minutes=6))
    assert alerts.active_alerts(conn) == []
    assert _row(conn, "no_rt_stop:1")["end_note"] == "im Dashboard beendet"
    quiet_note = alerts.update_state(conn, [], T0 + timedelta(minutes=10), reminder_hours=24)
    assert quiet_note.empty  # keine OK-Meldung
    back = alerts.update_state(conn, [f], T0 + timedelta(minutes=20), reminder_hours=24)
    assert [x.key for x in back.new] == ["no_rt_stop:1"]  # Ursache besteht weiter -> neu gemeldet
