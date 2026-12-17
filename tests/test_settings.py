"""Einstellungen aus dem Dashboard: Prüfung, Speichern, Protokoll, Anwendung auf die Konfiguration."""

import sqlite3
from dataclasses import fields, replace
from datetime import datetime, time
from pathlib import Path

import pytest

from rmv_monitor import alerts, config, db, settings
from rmv_monitor.config import Config
from tests.helpers import TZ

T0 = datetime(2026, 12, 16, 10, 0, tzinfo=TZ)


def test_every_alert_kind_has_label() -> None:
    assert set(alerts.KIND_LABELS) == set(config.ALERT_KINDS)


def test_every_setting_matches_config_field() -> None:
    """Jede Einstellung im Dashboard gehört zu einem Feld der Konfiguration (oder zur Mail)."""
    known = {f"schedule.{f.name}" for f in fields(config.Schedule)} | {
        f"alerts.{f.name}" for f in fields(config.AlertConfig)
    }
    keys = [s.key for s in settings.SETTINGS]
    assert len(keys) == len(set(keys))
    assert set(keys) - known == {"mail.recipients"}
    # bewusst nicht im Dashboard: Pause zwischen Haltestellen (technisch), alte Ausfallregel (ohne Wirkung)
    assert known - set(keys) == {"schedule.pause_between_stops_s", "alerts.outage_consecutive_runs"}


@pytest.mark.parametrize(
    ("key", "value", "expected"),
    [
        ("schedule.interval_min", 10, 10),
        ("schedule.interval_min", 240, 240),
        ("schedule.start", time(4, 30), time(4, 30)),
        ("schedule.start", "04:30", time(4, 30)),
        ("schedule.end", time(23, 59), time(23, 59, 59)),  # 23:59 = bis Betriebsende
        ("schedule.weekdays", [5, 1, 1], (1, 5)),
        ("alerts.no_rt_all_minutes", 0, 0),
        ("alerts.outage_baseline_quote", 0.8, 0.8),
        ("alerts.mail_kinds", ["collector", "no_rt_all", "collector"], ("collector", "no_rt_all")),
        ("alerts.off_kinds", [], ()),
        (
            "mail.recipients",
            [" A.ö'x@example.de ", "b_50%@example.de", "a.ö'x@example.de"],
            ("A.ö'x@example.de", "b_50%@example.de"),
        ),
        (
            "mail.recipients",
            "a@example.de; b@example.de,\nc@example.de",
            ("a@example.de", "b@example.de", "c@example.de"),
        ),
    ],
)
def test_parse_value(key: str, value: object, expected: object) -> None:
    assert settings.parse_value(key, value) == expected


@pytest.mark.parametrize(
    ("key", "value", "message"),
    [
        ("schedule.interval_min", 9, "10 bis 240"),  # im Dashboard nicht unter 10 min
        ("schedule.interval_min", 241, "10 bis 240"),
        ("schedule.interval_min", 12.5, "ganze Zahl"),
        ("schedule.interval_min", True, "ganze Zahl"),
        ("schedule.start", "25:00", "Uhrzeit"),
        ("schedule.start", "'; DROP TABLE runs;--", "Uhrzeit"),
        ("schedule.weekdays", [], "Wochentag"),
        ("schedule.weekdays", [0, 8], "Wochentag"),
        ("alerts.no_rt_all_minutes", -1, "0 bis"),
        ("alerts.outage_baseline_quote", 1.5, "0 bis 100"),
        ("alerts.mail_kinds", ["gibt_es_nicht"], "Alarmart"),
        ("mail.recipients", ["kein-at.example.de"], "keine gültige Mailadresse"),
        ("mail.recipients", ["a@b"], "keine gültige Mailadresse"),
        ("mail.recipients", ["Name <a@example.de>"], "keine gültige Mailadresse"),
        ("mail.recipients", [f"x{i}@example.de" for i in range(21)], "höchstens 20"),
        ("gibt.es_nicht", 1, "Unbekannte Einstellung"),
    ],
)
def test_parse_value_rejects(key: str, value: object, message: str) -> None:
    with pytest.raises(settings.SettingError, match=message):
        settings.parse_value(key, value)


def test_set_reset_and_log(conn: sqlite3.Connection, cfg: Config) -> None:
    assert settings.stored(conn) == {}
    settings.set_value(conn, "alerts.no_rt_all_minutes", 20, T0)
    settings.set_value(conn, "alerts.no_rt_all_minutes", 20, T0)  # unverändert -> kein Protokolleintrag
    settings.set_value(conn, "mail.recipients", ["a@example.de"], T0)
    assert settings.stored(conn) == {"alerts.no_rt_all_minutes": 20, "mail.recipients": ("a@example.de",)}
    settings.reset(conn, "alerts.no_rt_all_minutes", T0)
    settings.reset(conn, "alerts.no_rt_all_minutes", T0)  # schon Standard -> nichts
    log = settings.history(conn)
    assert [(e.key, e.old, e.new) for e in log] == [  # neueste zuerst
        ("alerts.no_rt_all_minutes", "20", "Standard"),
        ("mail.recipients", "Standard", "a@example.de"),
        ("alerts.no_rt_all_minutes", "Standard", "20"),
    ]
    assert log[0].label == "Keine Echtzeit an allen Haltestellen: nach Minuten (0 = aus)"


def test_save_form_stores_only_differences(conn: sqlite3.Connection, cfg: Config) -> None:
    """Formular speichert nur Abweichungen von der Datei; Wert = Datei -> Eintrag entfällt."""
    values = settings.current_values(cfg)
    values["alerts.no_rt_stop_minutes"] = 30
    values["alerts.mail_kinds"] = ["no_rt_all"]
    changed = settings.save_form(conn, cfg, values, T0)
    assert changed == ["alerts.no_rt_stop_minutes", "alerts.mail_kinds"]
    assert settings.stored(conn) == {"alerts.no_rt_stop_minutes": 30, "alerts.mail_kinds": ("no_rt_all",)}
    eff = settings.apply(conn, cfg)
    values = settings.current_values(eff)
    values["alerts.no_rt_stop_minutes"] = cfg.alerts.no_rt_stop_minutes  # zurück auf den Wert der Datei
    assert settings.save_form(conn, cfg, values, T0) == ["alerts.no_rt_stop_minutes"]
    assert settings.stored(conn) == {"alerts.mail_kinds": ("no_rt_all",)}


def test_save_form_all_or_nothing(conn: sqlite3.Connection, cfg: Config) -> None:
    values = settings.current_values(cfg)
    values["alerts.no_rt_stop_minutes"] = 30
    values["mail.recipients"] = "ok@example.de, kaputt"
    with pytest.raises(settings.SettingError, match="kaputt"):
        settings.save_form(conn, cfg, values, T0)
    assert settings.stored(conn) == {} and settings.history(conn) == []


def test_reset_all(conn: sqlite3.Connection, cfg: Config) -> None:
    settings.set_value(conn, "alerts.reminder_hours", 2, T0)
    settings.set_value(conn, "schedule.interval_min", 15, T0)
    assert settings.reset_all(conn, T0) == 2
    assert settings.stored(conn) == {} and len(settings.history(conn)) == 4


def test_apply(conn: sqlite3.Connection, cfg: Config) -> None:
    settings.set_value(conn, "schedule.interval_min", 15, T0)
    settings.set_value(conn, "schedule.weekdays", [1, 2, 3, 4, 5], T0)
    settings.set_value(conn, "schedule.end", "22:00", T0)
    settings.set_value(conn, "alerts.off_kinds", ["never_rt"], T0)
    eff = settings.apply(conn, cfg)
    assert eff.schedule.interval_min == 15 and eff.schedule.weekdays == (1, 2, 3, 4, 5)
    assert eff.schedule.end == time(22, 0) and eff.schedule.start == cfg.schedule.start
    assert eff.alerts.off_kinds == ("never_rt",)
    assert eff.stops == cfg.stops


def test_apply_ignores_broken_entries(
    conn: sqlite3.Connection, cfg: Config, caplog: pytest.LogCaptureFixture
) -> None:
    """Kaputte oder veraltete Einträge in der Datenbank legen den Collector nicht lahm."""
    with conn:
        conn.executemany(
            "INSERT INTO settings (key, value, updated_ts) VALUES (?, ?, '2026-12-16T09:00:00Z')",
            [
                ("alerts.no_rt_all_minutes", "kein json"),
                ("schedule.interval_min", "5"),  # im Dashboard nicht erlaubt
                ("alerts.entfernt", "1"),
                ("alerts.reminder_hours", "6"),
            ],
        )
    eff = settings.apply(conn, cfg)
    assert eff.alerts.reminder_hours == 6
    assert eff.alerts.no_rt_all_minutes == cfg.alerts.no_rt_all_minutes
    assert eff.schedule.interval_min == cfg.schedule.interval_min
    assert caplog.text.count("Einstellung") >= 3


def test_apply_without_table_readonly(tmp_path: Path, cfg: Config) -> None:
    """Alte Datenbank (Schema 2), nur lesend geöffnet (Prüfung beim Update): Datei gilt."""
    p = tmp_path / "alt.sqlite"
    with sqlite3.connect(p) as c:
        c.execute("CREATE TABLE runs (id INTEGER)")
        c.execute("PRAGMA user_version = 2")
    with db.opened(p, readonly=True) as conn:
        assert settings.apply(conn, cfg) == cfg
        assert settings.stored(conn) == {} and settings.history(conn) == []


def test_mail_config_recipients_from_dashboard(conn: sqlite3.Connection) -> None:
    base = config.mail_config(
        {"SMTP_HOST": "smtp.example.de", "MAIL_FROM": "m@example.de", "MAIL_TO": "env@example.de"}
    )
    assert settings.mail_config(conn, base).recipients == ("env@example.de",)
    settings.set_value(conn, "mail.recipients", ["a@example.de", "b@example.de"], T0)
    m = settings.mail_config(conn, base)
    assert m.recipients == ("a@example.de", "b@example.de") and m.host == "smtp.example.de"


def test_effective_config_applies_settings(cfg: Config, tmp_path: Path) -> None:
    from rmv_monitor.scheduler import effective_config

    path = tmp_path / "monitor.sqlite"
    with db.opened(path) as conn:
        settings.set_value(conn, "alerts.no_rt_all_minutes", 25, T0)
    for sync in (True, False):
        eff, _ = effective_config(cfg, path, sync=sync)
        assert eff.alerts.no_rt_all_minutes == 25


def test_describe() -> None:
    assert settings.describe("alerts.outage_baseline_quote", 0.8) == "80 %"
    assert settings.describe("schedule.weekdays", (1, 2, 7)) == "Mo, Di, So"
    assert settings.describe("schedule.end", time(23, 59, 59)) == "23:59"
    assert settings.describe("alerts.mail_kinds", ("collector",)) == "Erfassung gestört"
    assert settings.describe("alerts.off_kinds", ()) == "–"
    assert settings.describe("mail.recipients", None) == "Standard"


def test_unchanged_cfg_when_nothing_stored(conn: sqlite3.Connection, cfg: Config) -> None:
    assert settings.apply(conn, cfg) == cfg
    assert settings.apply(conn, replace(cfg, stops=())) == replace(cfg, stops=())


def test_check_alerts_mails_dashboard_recipients(
    cfg: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rmv_monitor import scheduler

    monkeypatch.setenv("SMTP_HOST", "smtp.example.de")
    monkeypatch.setenv("MAIL_FROM", "monitor@example.de")  # MAIL_TO bewusst leer
    sent: list[tuple[tuple[str, ...], str]] = []
    monkeypatch.setattr(scheduler, "send_mail", lambda m, s, _b: sent.append((m.recipients, s)))
    found = [alerts.Finding("collector:1", "collector", "Halt", "Timeout")]
    monkeypatch.setattr(alerts, "evaluate", lambda *_a: found)
    path = tmp_path / "monitor.sqlite"
    scheduler.check_alerts(cfg, path, T0)  # ohne Empfänger: nur Protokoll
    assert sent == []
    with db.opened(path) as conn:
        settings.set_value(conn, "mail.recipients", ["team@example.de"], T0)
    found[0] = alerts.Finding("collector:2", "collector", "Halt 2", "Timeout")
    scheduler.check_alerts(cfg, path, T0)
    # der erste Alarm stand nur im Protokoll (gilt als gemeldet) -> kein „behoben“ per Mail (OK nur dorthin,
    # wohin der Alarm ging)
    assert sent == [(("team@example.de",), "[RMV-Monitor] ALARM: Erfassung gestört – Halt 2")]
