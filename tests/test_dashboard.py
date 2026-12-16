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
from tests.helpers import TZ, dep

APP = str(Path(dashboard.__file__))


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
        ("D-Halt", "⚪ noch keine Messung", None, None),
        ("Neu Halt", "⏳ wird eingerichtet", None, None),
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
    table = _table_with(at, "Status")
    assert list(table["Haltestelle"]) == [stop.name]
    assert list(table["Status"]) == ["🔴 keine Echtzeit"]


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_dashboard_without_database_creates_it(cfg: Config) -> None:
    """Haltestellen sollen sich auch vor der ersten Messung anlegen lassen."""
    path = Path(os.environ["RMV_MONITOR_DB"])
    assert not path.exists()
    at = AppTest.from_file(APP, default_timeout=60).run()
    assert not at.exception, at.exception
    assert list(_table_with(at, "Status")["Status"]) == ["⚪ noch keine Messung"]
    assert path.exists()


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_dashboard_add_deactivate_remove(cfg: Config) -> None:
    path = Path(os.environ["RMV_MONITOR_DB"])
    at = AppTest.from_file(APP, default_timeout=60).run()
    at.text_input(key="new_stop_name").input("  Wiesbaden   Hauptbahnhof ")
    at.button(key="FormSubmitter:new_stop-Hinzufügen").click()
    at.run()
    assert not at.exception, at.exception
    assert any("Wiesbaden Hauptbahnhof" in s.value for s in at.success)
    with db.opened(path, readonly=True) as conn:
        names = {e.name: e for e in stops.list_stops(conn)}
    assert set(names) == {"Gießen Bahnhof", "Wiesbaden Hauptbahnhof"}
    assert "⏳ wird eingerichtet" in list(_table_with(at, "Status")["Status"])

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

    # Wiesbaden (noch ohne ID) entfernen
    at.selectbox(key="manage_stop").select(names["Wiesbaden Hauptbahnhof"].rowid)
    at.run()
    at.button(key="remove_stop").click()
    at.run()
    assert not at.exception, at.exception
    with db.opened(path, readonly=True) as conn:
        assert [e.name for e in stops.list_stops(conn)] == ["Gießen Bahnhof"]
