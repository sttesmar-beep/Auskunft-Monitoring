"""Ausfall Echtzeit: Betreiber über alle Haltestellen, Linien nur, wenn ausdrücklich überwacht."""

import sqlite3
from dataclasses import replace
from datetime import datetime, time, timedelta
from pathlib import Path

import pytest

from rmv_monitor import alerts, config, db, settings
from rmv_monitor.config import Config, ConfigError, WatchedLine
from rmv_monitor.db import RunResult
from tests.helpers import TZ, dep

T0 = datetime(2026, 12, 16, 10, 0, tzinfo=TZ)
OP = "Stadtwerke 'Ö' 50%_;"  # absichtlich gemein
LINE = f"Bus 4 · {OP}"


def fill(
    conn: sqlite3.Connection,
    runs: int,
    start: datetime,
    rt: bool,
    line: str = "Bus 4",
    op: str = OP,
    stop: str = "936433",
    trips: tuple[int, ...] = (5, 15),
) -> datetime:
    """`runs` Messungen im 10-min-Takt an einer Haltestelle, je Messung neue Fahrten."""
    ts = start
    for i in range(runs):
        ts = start + timedelta(minutes=10 * i)
        deps = [
            dep(
                ts + timedelta(minutes=m),
                line=line,
                operator=op,
                trip=f"{stop}-{line}-{ts:%d%H%M}-{m}",
                rt_delay=0 if rt else None,
                stop_id=stop,
            )
            for m in trips
        ]
        db.save_run(conn, RunResult(stop, ts, True, "net", deps))
    return ts


def quiet(cfg: Config, **kw: object) -> Config:
    a = replace(
        cfg.alerts,
        always_on_time_days=0,
        never_rt_min_trips=10_000,
        low_quote_min_trips=10_000,
        no_rt_stop_minutes=0,
        no_rt_all_minutes=0,
        implausible_runs=0,
        slow_cycle_share=0,
        **kw,  # type: ignore[arg-type]
    )
    return replace(cfg, alerts=a)


def keys(conn: sqlite3.Connection, cfg: Config, now: datetime) -> set[str]:
    return {f.key for f in alerts.evaluate(conn, cfg, now)}


def history(conn: sqlite3.Connection, start: datetime) -> datetime:
    """Vorgeschichte: Betreiber hatte immer Echtzeit (für die Vergleichsquote)."""
    return fill(conn, 12, start, rt=True)


# --- Betreiber -------------------------------------------------------------------------------------


def test_operator_alarm_only_after_window(conn: sqlite3.Connection, cfg: Config) -> None:
    cfg = quiet(cfg)
    last = history(conn, T0)
    start = last + timedelta(minutes=10)
    last = fill(conn, 3, start, rt=False)  # 20 min ohne Prognose
    assert f"outage:operator:{OP}" not in keys(conn, cfg, last)
    last = fill(conn, 1, last + timedelta(minutes=10), rt=False)  # 30 min
    found = alerts.evaluate(conn, cfg, last)
    f = next(f for f in found if f.key == f"outage:operator:{OP}")
    assert f.kind == "outage" and f.subject == f"Betreiber {OP}"
    assert "8 Fahrten" in f.detail and "1 Haltestelle" in f.detail


def test_no_line_alarm_by_default(conn: sqlite3.Connection, cfg: Config) -> None:
    cfg = quiet(cfg)
    last = history(conn, T0)
    last = fill(conn, 6, last + timedelta(minutes=10), rt=False)
    found = keys(conn, cfg, last)
    assert f"outage:operator:{OP}" in found
    assert not any(k.startswith(("outage:line:", "outage_line:")) for k in found)


def test_operator_with_realtime_at_other_stop_no_alarm(conn: sqlite3.Connection, cfg: Config) -> None:
    """Liefert der Betreiber an einer Haltestelle noch Prognosen, ist er nicht ausgefallen."""
    cfg = quiet(cfg)
    last = history(conn, T0)
    start = last + timedelta(minutes=10)
    fill(conn, 6, start, rt=False, stop="111")
    last = fill(conn, 6, start + timedelta(minutes=1), rt=True, stop="222", trips=(20,))
    assert f"outage:operator:{OP}" not in keys(conn, cfg, last)


def test_operator_all_stops_without_realtime(conn: sqlite3.Connection, cfg: Config) -> None:
    cfg = quiet(cfg)
    last = history(conn, T0)
    start = last + timedelta(minutes=10)
    fill(conn, 4, start, rt=False, stop="111", trips=(5,))
    last = fill(conn, 4, start + timedelta(minutes=1), rt=False, stop="222", trips=(20,))
    f = next(f for f in alerts.evaluate(conn, cfg, last) if f.key == f"outage:operator:{OP}")
    assert "2 Haltestellen" in f.detail


def test_operator_min_trips(conn: sqlite3.Connection, cfg: Config) -> None:
    """Grenzwert: genau so viele Fahrten wie verlangt -> Alarm, eine weniger -> keiner."""
    last = history(conn, T0)
    last = fill(conn, 4, last + timedelta(minutes=10), rt=False, trips=(5,))  # 4 Fahrten
    assert f"outage:operator:{OP}" in keys(conn, quiet(cfg, outage_min_trips=4), last)
    assert f"outage:operator:{OP}" not in keys(conn, quiet(cfg, outage_min_trips=5), last)


def test_operator_without_history_no_alarm(conn: sqlite3.Connection, cfg: Config) -> None:
    """Betreiber ohne Echtzeit-Vorgeschichte: kein Ausfall (dafür gibt es „Nie Echtzeit“)."""
    cfg = quiet(cfg)
    last = fill(conn, 10, T0, rt=False)
    assert not any(k.startswith("outage") for k in keys(conn, cfg, last))


def test_operator_alarm_survives_gap_and_ends_with_realtime(conn: sqlite3.Connection, cfg: Config) -> None:
    """Ohne Messungen (nachts, Störung) bleibt der Alarm; erst eine Prognose beendet ihn."""
    cfg = quiet(cfg)
    last = history(conn, T0)
    last = fill(conn, 4, last + timedelta(minutes=10), rt=False)
    note = alerts.update_state(conn, alerts.evaluate(conn, cfg, last), last, 24)
    assert [f.key for f in note.new] == [f"outage:operator:{OP}"]
    alerts.mark_sent(conn, note, last)
    later = last + timedelta(hours=8)  # keine Messungen dazwischen
    note = alerts.update_state(conn, alerts.evaluate(conn, cfg, later), later, 24)
    assert not note.resolved
    last = fill(conn, 1, later, rt=True)
    note = alerts.update_state(conn, alerts.evaluate(conn, cfg, last), last, 24)
    assert [f.key for f in note.resolved] == [f"outage:operator:{OP}"]


# --- überwachte Linien -----------------------------------------------------------------------------


def watch(cfg: Config, *lines: WatchedLine) -> Config:
    return replace(cfg, alerts=replace(cfg.alerts, watched_lines=lines))


def test_watched_line_alarm(conn: sqlite3.Connection, cfg: Config) -> None:
    cfg = watch(quiet(cfg, outage_min_trips=10_000), WatchedLine(LINE, window_min=20, min_trips=4))
    fill(conn, 3, T0, rt=True, line="Bus 7")  # andere Linie desselben Betreibers mit Prognose
    last = fill(conn, 2, T0, rt=False)  # 10 min, 4 Fahrten
    assert f"outage_line:{LINE}" not in keys(conn, cfg, last)
    last = fill(conn, 1, last + timedelta(minutes=10), rt=False)  # 20 min
    f = next(f for f in alerts.evaluate(conn, cfg, last) if f.key == f"outage_line:{LINE}")
    assert f.kind == "outage_line" and f.subject == f"Linie {LINE}"
    assert f.only_channels == ("mail", "teams")
    assert "outage_line:Bus 7 · " + OP not in keys(conn, cfg, last)


def test_watched_line_min_trips(conn: sqlite3.Connection, cfg: Config) -> None:
    last = fill(conn, 4, T0, rt=False, trips=(5,))  # 30 min, 4 Fahrten
    assert f"outage_line:{LINE}" in keys(conn, watch(quiet(cfg), WatchedLine(LINE, min_trips=4)), last)
    assert f"outage_line:{LINE}" not in keys(conn, watch(quiet(cfg), WatchedLine(LINE, min_trips=5)), last)


@pytest.mark.parametrize(
    ("start", "end", "at", "expected"),
    [
        (time(5, 0), time(22, 0), time(10, 30), True),
        (time(5, 0), time(22, 0), time(22, 30), False),
        (time(22, 0), time(2, 0), time(23, 30), True),  # über Mitternacht
        (time(22, 0), time(2, 0), time(1, 59), True),
        (time(22, 0), time(2, 0), time(2, 1), False),
        (time(5, 0), time(5, 0), time(5, 0), True),  # von = bis: ganztags
    ],
)
def test_watch_time(start: time, end: time, at: time, expected: bool) -> None:
    assert WatchedLine("X", active_from=start, active_to=end).active_at(at) is expected
    assert WatchedLine("X").active_at(at)


def test_watched_line_outside_time_no_new_alarm(conn: sqlite3.Connection, cfg: Config) -> None:
    last = fill(conn, 4, T0, rt=False)  # 10:00–10:30
    w = WatchedLine(LINE, active_from=time(5, 0), active_to=time(10, 0))
    assert f"outage_line:{LINE}" not in keys(conn, watch(quiet(cfg), w), last)
    w = WatchedLine(LINE, active_from=time(5, 0), active_to=time(11, 0))
    assert f"outage_line:{LINE}" in keys(conn, watch(quiet(cfg), w), last)


def test_watched_line_active_alarm_stays_outside_time(conn: sqlite3.Connection, cfg: Config) -> None:
    """Endet die Überwachungszeit, bleibt ein laufender Alarm bis zur nächsten Prognose (keine falsche OK)."""
    w = WatchedLine(LINE, active_from=time(5, 0), active_to=time(10, 35))
    cfg = watch(quiet(cfg), w)
    last = fill(conn, 4, T0, rt=False)
    alerts.mark_sent(conn, alerts.update_state(conn, alerts.evaluate(conn, cfg, last), last, 24), last)
    later = T0 + timedelta(hours=2)
    note = alerts.update_state(conn, alerts.evaluate(conn, cfg, later), later, 24)
    assert not note.resolved
    last = fill(conn, 1, later, rt=True)
    note = alerts.update_state(conn, alerts.evaluate(conn, cfg, last), last, 24)
    assert [f.key for f in note.resolved] == [f"outage_line:{LINE}"]


def test_watched_line_channels(conn: sqlite3.Connection, cfg: Config) -> None:
    """Mail/Teams je Linie; die Spalten „per Mail/Teams“ der Alarmarten gelten für Linien nicht."""
    cfg = watch(quiet(cfg), WatchedLine(LINE, mail=False, teams=True))
    cfg = replace(cfg, alerts=replace(cfg.alerts, mail_kinds=("outage_line",), teams_kinds=()))
    last = fill(conn, 4, T0, rt=False)
    mails: list[str] = []
    posts: list[str] = []
    alerts.run_alerts(conn, cfg, last, lambda s, b: mails.append(s), lambda s, b: posts.append(s))
    assert mails == [] and len(posts) == 1 and "Ausfall Echtzeit Linie" in posts[0]
    last = fill(conn, 1, last + timedelta(minutes=10), rt=True)
    alerts.run_alerts(conn, cfg, last, lambda s, b: mails.append(s), lambda s, b: posts.append(s))
    assert mails == [] and posts[-1].startswith("[RMV-Monitor] OK: Echtzeit wieder da")


def test_watched_line_neither_channel_only_dashboard(conn: sqlite3.Connection, cfg: Config) -> None:
    cfg = watch(quiet(cfg), WatchedLine(LINE, mail=False, teams=False))
    last = fill(conn, 4, T0, rt=False)
    sent: list[str] = []
    alerts.run_alerts(conn, cfg, last, lambda s, b: sent.append(s))
    assert sent == [] and {r["key"] for r in alerts.active_alerts(conn)} == {f"outage_line:{LINE}"}


def _old_line_alarm(conn: sqlite3.Connection, key: str, kind: str) -> None:
    with conn:
        conn.execute(
            "INSERT INTO alerts (key, kind, subject, detail, first_ts, last_seen_ts, last_sent_ts) "
            "VALUES (?, ?, 'Linie X', 'd', ?, ?, ?)",
            (key, kind, db.to_db_ts(T0), db.to_db_ts(T0), db.to_db_ts(T0)),
        )


def test_old_line_alarms_end_silently(conn: sqlite3.Connection, cfg: Config) -> None:
    """Linien-Alarme von früher (und nicht mehr überwachte Linien) enden ohne OK-Meldung."""
    _old_line_alarm(conn, "outage:line:Bus 21 · X", "outage")
    _old_line_alarm(conn, "outage_line:Bus 9 · Y", "outage_line")
    sent: list[str] = []
    alerts.run_alerts(conn, quiet(cfg), T0 + timedelta(minutes=5), lambda s, b: sent.append(s))
    assert sent == []
    rows = {r["key"]: r for r in conn.execute("SELECT key, resolved_ts, end_note FROM alerts")}
    assert rows["outage:line:Bus 21 · X"]["end_note"] == "Linie nicht überwacht"
    assert rows["outage_line:Bus 9 · Y"]["end_note"] == "Linie nicht mehr überwacht"
    assert all(r["resolved_ts"] for r in rows.values())


def test_watched_line_stays_while_watched(conn: sqlite3.Connection, cfg: Config) -> None:
    _old_line_alarm(conn, "outage_line:Bus 9 · Y", "outage_line")
    cfg = watch(quiet(cfg), WatchedLine("Bus 9 · Y"))
    alerts.run_alerts(conn, cfg, T0 + timedelta(minutes=5), lambda s, b: None)
    assert {r["key"] for r in alerts.active_alerts(conn)} == {"outage_line:Bus 9 · Y"}


# --- Einstellungen und Datei -----------------------------------------------------------------------


def test_watched_lines_setting_roundtrip(conn: sqlite3.Connection, cfg: Config) -> None:
    value = [
        {"line": LINE, "window_min": 45, "min_trips": 3, "mail": True, "teams": False},
        {"line": 'Bus "Ä" 1', "active_from": "05:00", "active_to": "22:00"},
    ]
    assert settings.set_value(conn, "alerts.watched_lines", value, T0)
    eff = settings.apply(conn, cfg)
    assert eff.alerts.watched_lines == (  # sortiert nach Linie
        WatchedLine('Bus "Ä" 1', active_from=time(5, 0), active_to=time(22, 0)),
        WatchedLine(LINE, window_min=45, min_trips=3, mail=True, teams=False),
    )
    text = settings.describe("alerts.watched_lines", eff.alerts.watched_lines)
    assert "45 min" in text and "nur Mail" in text and "05:00–22:00" in text
    assert settings.history(conn)[0].label == "Überwachte Linien"


@pytest.mark.parametrize(
    ("value", "msg"),
    [
        ([{"line": ""}], "Linie"),
        ([{"line": "A", "window_min": 5}], "Zeitraum"),
        ([{"line": "A", "min_trips": 0}], "Fahrten"),
        ([{"line": "A", "active_from": "05:00"}], "von und bis"),
        ([{"line": "A", "active_from": "25:00", "active_to": "06:00"}], "Uhrzeit"),
        ([{"line": "A"}, {"line": "A"}], "doppelt"),
        ([{"line": "A", "farbe": "rot"}], "unbekannt"),
        ("A", "Liste"),
    ],
)
def test_watched_lines_invalid(value: object, msg: str) -> None:
    with pytest.raises(settings.SettingError, match=msg):
        settings.parse_value("alerts.watched_lines", value)


def test_watched_lines_from_file(tmp_path: Path) -> None:
    p = tmp_path / "m.toml"
    p.write_text(
        '[[alerts.watched_lines]]\nline = "Bus 4 · VGO"\nmin_trips = 3\nactive_from = "06:00"\n'
        'active_to = "20:00"\n',
        encoding="utf-8",
    )
    cfg = config.load_config(p)
    assert cfg.alerts.watched_lines == (
        WatchedLine("Bus 4 · VGO", min_trips=3, active_from=time(6), active_to=time(20)),
    )
    p.write_text('[[alerts.watched_lines]]\nline = "X"\nwindow_min = 1\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="Zeitraum"):
        config.load_config(p)


def test_old_outage_setting_ignored(
    conn: sqlite3.Connection, cfg: Config, caplog: pytest.LogCaptureFixture
) -> None:
    """Gespeicherte Einstellung der alten Regel stört nicht (kein Fehler, keine Warnung bei jedem Lauf)."""
    with conn:
        conn.execute(
            "INSERT INTO settings (key, value, updated_ts) VALUES ('alerts.outage_consecutive_runs', '5', ?)",
            (db.to_db_ts(T0),),
        )
    assert settings.apply(conn, cfg) == cfg
    assert "ignoriert" not in caplog.text
    assert config.parse_config({"alerts": {"outage_consecutive_runs": 3}})  # alte monitor.toml bleibt gültig
