"""Alte Messdaten löschen (Standard nach 30 Tagen): Datenbank wächst sonst um ca. 120 MB am Tag.

Gegenproben: nichts Jüngeres löschen, Zählung im Probelauf, nur einmal je Nacht, Grenzwerte der Einstellung.
"""

import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from rmv_monitor import cli, config, db, scheduler, settings
from rmv_monitor.config import Config, ConfigError, Schedule
from rmv_monitor.db import RunResult
from tests.helpers import TZ, dep

NOW = datetime(2026, 12, 21, 3, 30, tzinfo=TZ)


def _fill(conn: sqlite3.Connection, days_ago: list[float], per_run: int = 3) -> None:
    for i, d in enumerate(days_ago):
        ts = NOW - timedelta(days=d)
        deps = [dep(ts + timedelta(minutes=5 + k), trip=f"t{i}-{k}", stop_id="1") for k in range(per_run)]
        db.save_run(conn, RunResult("1", ts, True, "net", deps))


def _counts(conn: sqlite3.Connection) -> tuple[int, int]:
    runs = conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
    deps = conn.execute("SELECT COUNT(*) FROM departures").fetchone()[0]
    return runs, deps


def test_purge_deletes_only_older_rows_in_batches(conn: sqlite3.Connection) -> None:
    _fill(conn, [400, 31, 30.01, 29.99, 1, 0])  # Grenze genau 30 Tage
    before = NOW - timedelta(days=30)
    assert db.count_before(conn, before) == (3, 9)
    assert db.purge_before(conn, before, batch=2) == (3, 9)  # Portionen kleiner als die Menge
    assert _counts(conn) == (3, 9)
    oldest = conn.execute("SELECT MIN(run_ts) FROM runs").fetchone()[0]
    assert db.from_db_ts(oldest) >= before
    orphans = conn.execute("SELECT COUNT(*) FROM departures WHERE run_id NOT IN (SELECT id FROM runs)")
    assert orphans.fetchone()[0] == 0
    assert db.purge_before(conn, before) == (0, 0)  # zweiter Lauf: nichts mehr
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1  # Prüfung danach wieder an


def test_keep_days_validation() -> None:
    assert Schedule().keep_days == 30
    for ok in (0, 30, 90, 3650):
        assert config.validate_schedule(Schedule(keep_days=ok)).keep_days == ok
    for bad in (1, 14, 29, 3651, -1):
        with pytest.raises(ConfigError, match="keep_days"):
            config.validate_schedule(Schedule(keep_days=bad))
    with pytest.raises(ConfigError, match="keep_days"):
        config.validate_schedule(Schedule(keep_days=True))
    assert settings.parse_value("schedule.keep_days", 0) == 0
    assert settings.parse_value("schedule.keep_days", 365) == 365
    with pytest.raises(settings.SettingError, match="30"):
        settings.parse_value("schedule.keep_days", 29)


def test_setting_from_dashboard_applies(cfg: Config, conn: sqlite3.Connection) -> None:
    assert settings.set_value(conn, "schedule.keep_days", 365, NOW)
    assert settings.apply(conn, cfg).schedule.keep_days == 365


def test_purge_due_once_per_night() -> None:
    assert not scheduler.purge_due(None, NOW.replace(hour=2, minute=59))  # vor 3 Uhr nie
    assert scheduler.purge_due(None, NOW)
    assert not scheduler.purge_due(NOW.date(), NOW.replace(hour=23))  # heute schon
    assert scheduler.purge_due(NOW.date() - timedelta(days=1), NOW)


def test_purge_old_data_respects_setting(tmp_path: Path, cfg: Config) -> None:
    path = tmp_path / "m.sqlite"
    with db.opened(path) as conn:
        _fill(conn, [200, 40, 1])
    sched = Schedule(keep_days=90)
    assert scheduler.purge_old_data(sched, path, NOW) == (1, 3)
    assert scheduler.purge_old_data(Schedule(keep_days=30), path, NOW) == (1, 3)
    assert scheduler.purge_old_data(Schedule(keep_days=0), path, NOW) == (0, 0)  # 0 = unbegrenzt
    with db.opened(path, readonly=True) as conn:
        assert _counts(conn) == (1, 3)


def test_cli_dry_run_and_delete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "m.sqlite"
    monkeypatch.setenv("RMV_MONITOR_DB", str(path))
    with db.opened(path) as conn:
        _fill(conn, [d + 0.5 for d in (400, 200, 10)])  # relativ zu NOW; der Befehl rechnet ab jetzt
    before = path.read_bytes()
    assert cli.main(["aufraeumen", "--tage", "100", "--probelauf"]) == 0
    assert path.read_bytes() == before  # Probelauf ändert nichts
    assert cli.main(["aufraeumen", "--tage", "29"]) == 2  # unter dem Minimum: abgelehnt
    assert cli.main(["aufraeumen", "--tage", "100"]) == 0
    with db.opened(path, readonly=True) as conn:
        assert _counts(conn)[0] == 1


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_dashboard_field_saves_and_rejects_too_short() -> None:
    import os

    from streamlit.testing.v1 import AppTest

    from rmv_monitor import dashboard

    at = AppTest.from_file(str(Path(dashboard.__file__)), default_timeout=60)
    at.query_params["seite"] = "alarme"
    at.run()
    field = at.number_input(key="set_schedule.keep_days")
    assert field.value == 30
    field.set_value(29)
    at.button(key="FormSubmitter:schedule_settings-Messbetrieb speichern").click().run()
    assert any("mindestens 30" in e.value for e in at.error), [e.value for e in at.error]
    at.number_input(key="set_schedule.keep_days").set_value(365)
    at.button(key="FormSubmitter:schedule_settings-Messbetrieb speichern").click().run()
    assert not at.exception, at.exception
    with db.opened(Path(os.environ["RMV_MONITOR_DB"]), readonly=True) as conn:
        assert settings.stored(conn)["schedule.keep_days"] == 365


def test_alert_periods_fit_into_kept_data() -> None:
    """Alarme dürfen nicht weiter zurückschauen, als Messdaten aufbewahrt werden (mit Reserve)."""
    for key in ("alerts.outage_baseline_days", "alerts.never_rt_days", "alerts.always_on_time_days"):
        assert settings.BY_KEY[key].hi == config.ALERT_DAYS_MAX
        with pytest.raises(settings.SettingError):
            settings.parse_value(key, config.ALERT_DAYS_MAX + 1)
    assert config.ALERT_DAYS_MAX + 2 <= config.KEEP_DAYS_MIN
    # Früher gespeicherte längere Zeiträume bleiben gültig (sonst fielen alle Alarm-Einstellungen still weg)
    old = replace(config.AlertConfig(), never_rt_days=60)
    assert config.validate_alerts(old).never_rt_days == 60
