"""Dashboard: Ampel je Haltestelle und Haltestellen verwalten (Streamlit AppTest, ohne Browser)."""

import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from streamlit.testing.v1 import AppTest

from rmv_monitor import dashboard, db, stops
from rmv_monitor.config import Config
from rmv_monitor.db import RunResult
from tests.helpers import TZ, current_page, dep, go

APP = str(Path(dashboard.__file__))


def _app(page: str | None = None) -> AppTest:
    """Dashboard öffnen, optional direkt auf einer Seite (wie Link …/rmv-monitor?seite=alarme)."""
    at = AppTest.from_file(APP, default_timeout=60)
    if page:
        at.query_params["seite"] = page
    return at.run()


def _save(conn: sqlite3.Connection, stop_id: str, ts: datetime, rt: list[int | None]) -> None:
    deps = [
        dep(ts + timedelta(minutes=5 + i), stop_id=stop_id, trip=f"{stop_id}-{ts:%H%M}-{i}", rt_delay=r)
        for i, r in enumerate(rt)
    ]
    db.save_run(conn, RunResult(stop_id, ts, True, "net", deps))


def _entry(conn: sqlite3.Connection, name: str, hafas_id: str | None, now: datetime) -> stops.StopEntry:
    e = stops.add_stop(conn, name, now)
    if hafas_id:
        stops.set_hafas_id(conn, e.rowid, hafas_id, now)
    return stops.get(conn, e.rowid)


def test_stop_lights_rows(conn: sqlite3.Connection) -> None:
    now = datetime(2026, 12, 16, 15, 0, tzinfo=TZ)
    entries = [
        _entry(conn, "Ä-Halt 'eins'", "1", now),
        _entry(conn, "B 50%_;", "2", now),
        _entry(conn, "C-Halt", "3", now),
        _entry(conn, "D-Halt", "4", now),
        _entry(conn, "Neu Halt", None, now),
    ]
    stops.set_note(conn, entries[4].rowid, "kein Vorschlag passt genau", now)
    _save(conn, "1", now - timedelta(minutes=20), [None, 0])
    _save(conn, "1", now - timedelta(minutes=10), [None, None, None])  # zuletzt keine Echtzeit
    _save(conn, "2", now - timedelta(minutes=10), [2, None])
    db.save_run(conn, RunResult("3", now - timedelta(minutes=10), False, None, [], "Timeout"))
    rows = dashboard.stop_lights(conn, stops.list_stops(conn), TZ, now)
    assert [(r["Haltestelle"], r["Status"], r["Abfahrten"], r["mit Echtzeit"]) for r in rows] == [
        ("Ä-Halt 'eins'", "🔴 keine Echtzeit", 3, 0),
        ("B 50%_;", "🟢 Echtzeit", 2, 1),
        ("C-Halt", "⚪ Messung gestört", 0, 0),
        ("D-Halt", "⚪ noch keine Messung", "–", "–"),  # nicht „None“
        ("Neu Halt", "⏳ wird eingerichtet", "–", "–"),
    ]
    assert rows[0]["Letzte Messung"] == "16.12. 14:50"
    assert rows[2]["Hinweis"] == "Timeout"
    assert rows[4]["Hinweis"] == "kein Vorschlag passt genau"


def test_stop_lights_skip_inactive(conn: sqlite3.Connection) -> None:
    now = datetime(2026, 12, 16, 15, 0, tzinfo=TZ)
    e = _entry(conn, "Alt", "9", now)
    stops.set_active(conn, e.rowid, False, now)
    assert dashboard.stop_lights(conn, stops.list_stops(conn), TZ, now) == []


def _table_with(at: AppTest, column: str) -> Any:
    for df in at.dataframe:
        if column in df.value.columns:
            return df.value
    raise AssertionError(f"keine Tabelle mit Spalte {column!r}")


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_dashboard_shows_lights(cfg: Config, conn: sqlite3.Connection) -> None:
    stop = cfg.stops[0]
    now = datetime.now(TZ)
    _save(conn, stop.id, now - timedelta(minutes=12), [0, None])
    _save(conn, stop.id, now - timedelta(minutes=2), [None, None])
    at = AppTest.from_file(APP, default_timeout=60).run()
    assert not at.exception, at.exception
    tiles = [m.value for m in at.markdown if "hex-wabe" in m.value]
    assert len(tiles) == 1 and stop.name in tiles[0] and "hex-no_rt" in tiles[0]
    assert "0 / 2" in tiles[0]
    assert any("mindestens 2" in w.value for w in at.warning)  # nur 1 aktive Haltestelle


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_dashboard_without_database_creates_it(cfg: Config) -> None:
    """Haltestellen sollen sich auch vor der ersten Messung anlegen lassen."""
    path = Path(os.environ["RMV_MONITOR_DB"])
    assert not path.exists()
    at = AppTest.from_file(APP, default_timeout=60).run()
    assert not at.exception, at.exception
    assert any("hex-no_data" in m.value for m in at.markdown)
    assert path.exists()


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_dashboard_add_deactivate_remove(cfg: Config) -> None:
    path = Path(os.environ["RMV_MONITOR_DB"])
    at = _app("haltestellen")
    at.text_input(key="new_stop_name").input("  Wiesbaden   Hauptbahnhof ")
    at.button(key="FormSubmitter:new_stop-Hinzufügen").click()
    at.run()
    assert not at.exception, at.exception
    assert any("Wiesbaden Hauptbahnhof" in s.value for s in at.success)
    with db.opened(path, readonly=True) as conn:
        names = {e.name: e for e in stops.list_stops(conn)}
    assert set(names) == {"Gießen Bahnhof", "Wiesbaden Hauptbahnhof"}
    assert "⏳ wird eingerichtet" in list(_table_with(at, "Status")["Status"])
    assert not any("mindestens 2" in w.value for w in at.warning)  # 2 aktiv (eine noch ohne ID)

    # doppelt -> verständlicher Fehler, nichts angelegt
    at.text_input(key="new_stop_name").input("wiesbaden hauptbahnhof")
    at.button(key="FormSubmitter:new_stop-Hinzufügen").click()
    at.run()
    assert any("gibt es schon" in e.value for e in at.error)

    # Gießen deaktivieren -> verschwindet aus der Ampel, bleibt in der Verwaltung
    at.selectbox(key="manage_stop").select(names["Gießen Bahnhof"].rowid)
    at.run()
    at.button(key="toggle_stop").click()
    at.run()
    assert not at.exception, at.exception
    assert list(_table_with(at, "Status")["Haltestelle"]) == ["Wiesbaden Hauptbahnhof"]
    with db.opened(path, readonly=True) as conn:
        assert not stops.get(conn, names["Gießen Bahnhof"].rowid).active

    # Wiesbaden (noch ohne ID) löschen: ohne Bestätigung passiert nichts
    at.selectbox(key="manage_stop").select(names["Wiesbaden Hauptbahnhof"].rowid)
    at.run()
    at.button(key="delete_stop").click()
    at.run()
    assert any("bestätigen" in e.value for e in at.error)
    with db.opened(path, readonly=True) as conn:
        assert len(stops.list_stops(conn)) == 2
    at.checkbox(key="confirm_delete").check()
    at.button(key="delete_stop").click()
    at.run()
    assert not at.exception, at.exception
    with db.opened(path, readonly=True) as conn:
        assert [e.name for e in stops.list_stops(conn)] == ["Gießen Bahnhof"]

    # Gießen (mit ID und Messdaten) löschen -> aus Liste und Ampel weg, Bestätigung gilt nicht weiter
    at.selectbox(key="manage_stop").select(names["Gießen Bahnhof"].rowid)
    at.run()
    assert not at.checkbox(key="confirm_delete").value
    at.checkbox(key="confirm_delete").check()
    at.button(key="delete_stop").click()
    at.run()
    assert not at.exception, at.exception
    assert any("Messdaten bleiben erhalten" in m.value for m in at.success)
    with db.opened(path, readonly=True) as conn:
        assert stops.list_stops(conn) == []
    go(at, "Übersicht")  # Hinweis steht auf der Übersicht
    assert any("Keine aktive Haltestelle" in i.value for i in at.info)


SAVE = "save_alarms"
SAVE_WAYS = "FormSubmitter:channel_settings-Meldewege speichern"


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_dashboard_alarm_settings(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    from rmv_monitor import mailer, settings

    path = Path(os.environ["RMV_MONITOR_DB"])
    at = _app("alarme")
    assert not at.exception, at.exception
    assert any("nicht eingerichtet" in w.value for w in at.warning)  # ohne SMTP: deutlicher Hinweis
    assert at.number_input(key="set_alerts.no_rt_all_minutes").value == 15
    assert at.checkbox(key="mail_no_rt_all").value and not at.checkbox(key="mail_outage").value

    at.number_input(key="set_alerts.no_rt_all_minutes").set_value(20)
    at.number_input(key="set_alerts.outage_baseline_quote").set_value(70)
    at.checkbox(key="on_never_rt").uncheck()
    at.checkbox(key="mail_outage").check()
    at.button(key=SAVE).click()
    at.run()
    assert not at.exception, at.exception
    assert any("4 Einstellungen gespeichert" in s.value for s in at.success)
    alarm_values = {
        "alerts.no_rt_all_minutes": 20,
        "alerts.outage_baseline_quote": 0.7,
        "alerts.off_kinds": ("never_rt",),
        "alerts.mail_kinds": (
            "collector",
            "no_rt_stop",
            "no_rt_all",
            "outage",
            "implausible",
            "slow_cycle",
        ),
    }
    with db.opened(path, readonly=True) as conn:
        assert settings.stored(conn) == alarm_values

    # Meldewege: eigener Reiter, eigenes Speichern; ungültige Adresse -> nichts gespeichert
    at.text_input(key="set_mail.recipients").input("Team <x>; a@example.de")
    at.button(key=SAVE_WAYS).click()
    at.run()
    assert any("keine gültige Mailadresse" in e.value for e in at.error)
    with db.opened(path, readonly=True) as conn:
        assert settings.stored(conn) == alarm_values  # alles oder nichts

    at.text_input(key="set_mail.recipients").input("a@example.de, b@example.de")
    at.button(key=SAVE_WAYS).click()
    at.run()
    assert not at.exception, at.exception
    assert any("1 Einstellung gespeichert" in s.value for s in at.success)
    with db.opened(path, readonly=True) as conn:
        assert settings.stored(conn) == {**alarm_values, "mail.recipients": ("a@example.de", "b@example.de")}
    log_table = _table_with(at, "Einstellung")
    assert "20" in list(log_table["nachher"]) and "Standard" in list(log_table["vorher"])
    assert at.number_input(key="set_alerts.no_rt_all_minutes").value == 20  # Formular zeigt den neuen Wert

    # Testmail an die Empfänger aus dem Dashboard
    sent: list[tuple[tuple[str, ...], str]] = []
    monkeypatch.setenv("SMTP_HOST", "smtp.example.de")
    monkeypatch.setenv("MAIL_FROM", "monitor@example.de")
    monkeypatch.setattr(mailer, "send_mail", lambda m, s, _b: sent.append((m.recipients, s)))
    at.run()
    at.button(key="test_mail").click()
    at.run()
    assert sent == [(("a@example.de", "b@example.de"), "[RMV-Monitor] Testmail")]
    assert any("Testmail gesendet" in s.value for s in at.success)

    # alles zurück auf die Datei (nur mit Bestätigung)
    at.checkbox(key="reset_confirm").check()
    at.run()
    at.button(key="reset_settings").click()
    at.run()
    with db.opened(path, readonly=True) as conn:
        assert settings.stored(conn) == {}
    assert at.number_input(key="set_alerts.no_rt_all_minutes").value == 15


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_dashboard_test_mail_error_is_shown(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    from rmv_monitor import mailer

    monkeypatch.setenv("SMTP_HOST", "smtp.example.de")
    monkeypatch.setenv("MAIL_FROM", "monitor@example.de")
    monkeypatch.setenv("MAIL_TO", "a@example.de")

    def boom(*_a: object) -> None:
        raise OSError("535 Anmeldung abgelehnt")

    monkeypatch.setattr(mailer, "send_mail", boom)
    at = _app("alarme")
    at.button(key="test_mail").click()
    at.run()
    assert not at.exception, at.exception
    assert any("535 Anmeldung abgelehnt" in e.value for e in at.error)


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_dashboard_alarm_history(cfg: Config, conn: sqlite3.Connection) -> None:
    from rmv_monitor import alerts

    now = datetime.now(TZ)
    f = alerts.Finding("no_rt_all", "no_rt_all", "alle Haltestellen", "seit 15 min")
    alerts.update_state(conn, [f], now - timedelta(hours=2), 24)
    alerts.update_state(conn, [], now - timedelta(hours=1), 24)
    g = alerts.Finding("collector:1", "collector", "Halt 'x' 50%_;", "Timeout")
    alerts.update_state(conn, [g], now - timedelta(minutes=30), 24)
    at = AppTest.from_file(APP, default_timeout=60).run()
    assert not at.exception, at.exception
    table = _table_with(at, "Ende")
    assert list(table["Art"]) == ["Erfassung gestört", "Keine Echtzeit an allen Haltestellen"]
    assert list(table["Ende"]) == ["aktiv", table["Ende"].iloc[1]] and list(table["Dauer"])[1] == "1 h"


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_dashboard_probe_alarm(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    """Probealarm: ALARM- und OK-Mail wie im Ernstfall, als PROBE gekennzeichnet; Alarmzustand unberührt."""
    from rmv_monitor import alerts, mailer

    monkeypatch.setenv("SMTP_HOST", "smtp.example.de")
    monkeypatch.setenv("MAIL_FROM", "monitor@example.de")
    monkeypatch.setenv("MAIL_TO", "team@example.de")
    sent: list[tuple[str, str]] = []
    monkeypatch.setattr(mailer, "send_mail", lambda _m, s, b: sent.append((s, b)))
    at = _app("alarme")
    at.button(key="probe_alarm").click()
    at.run()
    assert not at.exception, at.exception
    assert [s for s, _b in sent] == [
        "[RMV-Monitor] PROBE – ALARM: Keine Echtzeit an allen Haltestellen – alle Haltestellen",
        "[RMV-Monitor] PROBE – OK: Echtzeit wieder da – alle Haltestellen",
    ]
    assert all(b.startswith("PROBEALARM aus dem Dashboard") for _s, b in sent)
    assert "Echtzeitsystem im Hintergrund prüfen" in sent[0][1] and "Dauer 20 min" in sent[1][1]
    assert any("Probealarm gesendet" in m.value for m in at.success)
    with db.opened(Path(os.environ["RMV_MONITOR_DB"]), readonly=True) as conn:
        assert alerts.recent_alerts(conn, datetime(2000, 1, 1, tzinfo=TZ)) == []


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_dashboard_history_shows_silent_end(cfg: Config, conn: sqlite3.Connection) -> None:
    from rmv_monitor import alerts

    now = datetime.now(TZ)
    f = alerts.Finding("no_rt_stop:1", "no_rt_stop", "A-Halt (1)", "d")
    alerts.update_state(conn, [f], now - timedelta(minutes=40), 24)
    with conn:
        alerts.end_silently(
            conn, ["no_rt_stop:1"], now - timedelta(minutes=10), "beendet (Haltestelle entfernt)"
        )
    at = AppTest.from_file(APP, default_timeout=60).run()
    table = _table_with(at, "Ende")
    assert list(table["Grund"]) == ["beendet (Haltestelle entfernt)"]


TEAMS_URL = "https://example.webhook.office.com/workflows/abc?sig=geheim"


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_dashboard_teams(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    """Teams: Hinweis ohne Einrichtung, Spalte „per Teams“, Testnachricht, Probealarm auch an Teams."""
    from rmv_monitor import settings, teams

    path = Path(os.environ["RMV_MONITOR_DB"])
    at = _app("alarme")
    assert any("Teams nicht eingerichtet" in i.value for i in at.info)
    at.button(key="test_teams").click()
    at.run()
    assert any("TEAMS_WEBHOOK_URL" in e.value for e in at.error)

    monkeypatch.setenv("TEAMS_WEBHOOK_URL", TEAMS_URL)
    sent: list[tuple[str, str, str]] = []
    monkeypatch.setattr(teams, "send_teams", lambda u, s, b, **_k: sent.append((u, s, b)))
    at = _app("alarme")
    assert not at.exception, at.exception
    assert any("Teams ist eingerichtet" in i.value for i in at.info)
    assert all("sig=geheim" not in m.value for m in [*at.info, *at.markdown, *at.caption])  # Geheimnis
    assert at.checkbox(key="teams_no_rt_all").value and not at.checkbox(key="teams_outage").value
    at.checkbox(key="teams_outage").check()
    at.button(key=SAVE).click()
    at.run()
    with db.opened(path, readonly=True) as conn:
        assert "outage" in settings.stored(conn)["alerts.teams_kinds"]
    at = _app("alarme")  # neu geladen: Teams und Mail getrennt
    assert at.checkbox(key="teams_outage").value and not at.checkbox(key="mail_outage").value

    at.button(key="test_teams").click()
    at.run()
    assert sent[-1][:2] == (TEAMS_URL, "[RMV-Monitor] Testnachricht")
    assert any("Testnachricht an Teams gesendet" in s.value for s in at.success)

    sent.clear()
    at.button(key="probe_alarm").click()  # ohne Mail-Einrichtung: nur Teams
    at.run()
    assert not at.exception, at.exception
    assert [s for _u, s, _b in sent] == [
        "[RMV-Monitor] PROBE – ALARM: Keine Echtzeit an allen Haltestellen – alle Haltestellen",
        "[RMV-Monitor] PROBE – OK: Echtzeit wieder da – alle Haltestellen",
    ]
    assert any("Probealarm gesendet" in s.value for s in at.success)


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_dashboard_teams_error_is_shown_without_url(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    from rmv_monitor import teams

    monkeypatch.setenv("TEAMS_WEBHOOK_URL", TEAMS_URL)

    def boom(*_a: object, **_k: object) -> None:
        raise OSError("HTTP Error 400: Bad Request")

    monkeypatch.setattr(teams, "send_teams", boom)
    at = _app("alarme")
    at.button(key="test_teams").click()
    at.run()
    assert any("400" in e.value for e in at.error)
    assert all("sig=geheim" not in e.value for e in at.error)


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_dashboard_watched_lines(cfg: Config, conn: sqlite3.Connection) -> None:
    """Überwachte Linien: Auswahl aus gemessenen Linien, eigene Werte je Linie, entfernen."""
    from datetime import time

    from rmv_monitor import settings
    from rmv_monitor.config import WatchedLine

    now = datetime.now(TZ)
    db.save_run(
        conn,
        RunResult(
            "1",
            now - timedelta(hours=1),
            True,
            "net",
            [dep(now, line="Bus 4", operator="VGO 'Ö'", trip="a"), dep(now, line="Bus 1", trip="b")],
        ),
    )
    at = _app("alarme")
    assert not at.exception, at.exception
    assert any("Keine Linie überwacht" in c.value for c in at.caption)
    assert at.checkbox(key="mail_outage_line").disabled  # Mail/Teams je Linie, nicht je Alarmart
    assert at.selectbox(key="watch_line").options == ["Bus 1 · SWG", "Bus 4 · VGO 'Ö'"]

    at.selectbox(key="watch_line").set_value("Bus 4 · VGO 'Ö'")
    at.number_input(key="watch_window").set_value(45)
    at.checkbox(key="watch_teams").uncheck()
    at.checkbox(key="watch_allday").uncheck()
    at.time_input(key="watch_from").set_value(time(5, 0))
    at.time_input(key="watch_to").set_value(time(22, 0))
    at.button(key="FormSubmitter:watch_form-Linie überwachen").click()
    at.run()
    assert not at.exception, at.exception
    assert settings.stored(conn)["alerts.watched_lines"] == (
        WatchedLine("Bus 4 · VGO 'Ö'", 45, 2, True, False, time(5, 0), time(22, 0)),
    )
    assert any("Bus 4 · VGO 'Ö' (45 min, 2 Fahrten, nur Mail, 05:00–22:00)" in m.value for m in at.markdown)

    at.selectbox(key="watch_line").set_value("Bus 4 · VGO 'Ö'")  # gleiche Linie: Werte ersetzen
    at.number_input(key="watch_trips").set_value(5)
    at.button(key="FormSubmitter:watch_form-Linie überwachen").click()
    at.run()
    assert [w.min_trips for w in settings.stored(conn)["alerts.watched_lines"]] == [5]

    at.button(key="unwatch_0").click()
    at.run()
    assert "alerts.watched_lines" not in settings.stored(conn)
    assert any("Keine Linie überwacht" in c.value for c in at.caption)


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_dashboard_pages_in_sidebar(cfg: Config) -> None:
    """Einstellungen auf eigenen Seiten (Auswahl in der Seitenleiste); Übersicht ohne Einstellungen."""
    at = _app()
    assert not at.exception, at.exception
    look, edit = at.sidebar.radio(key="nav_auswerten"), at.sidebar.radio(key="nav_einstellen")
    assert (look.label, look.options) == (
        "Auswerten",
        ["Übersicht", "Betreiber", "ITCS", "Verlauf", "Abdeckung"],
    )
    assert (edit.label, edit.options) == (
        "Einstellen",
        ["Haltestellen", "Betreiber & ITCS verwalten", "Alarme & Benachrichtigung"],
    )
    assert (look.value, edit.value) == ("Übersicht", None)  # in der anderen Gruppe nichts gewählt
    assert not at.expander and not any(b.key in ("test_mail", "delete_stop") for b in at.button)
    assert at.sidebar.radio(key="period_mode").label == "Zeitraum (Sollzeit)"  # Filter nur hier

    go(at, "Alarme & Benachrichtigung")
    assert current_page(at) == "Alarme & Benachrichtigung"
    assert at.sidebar.radio(key="nav_auswerten").value is None
    assert not at.exception, at.exception
    assert at.query_params["seite"] == ["alarme"] or at.query_params["seite"] == "alarme"
    assert at.button(key="test_mail") and not at.sidebar.date_input

    go(at, "Haltestellen")
    assert at.text_input(key="new_stop_name") and not any(b.key == "test_mail" for b in at.button)

    unknown = _app("gibt-es-nicht")  # unbekannte Seite: Übersicht statt Fehler
    assert not unknown.exception and current_page(unknown) == "Übersicht"
