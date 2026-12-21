"""Optimieren: Vorschlag anlegen und tauschen (neu anlegen, alte deaktivieren) aus der Abdeckungsseite."""

import sqlite3
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from rmv_monitor import coverage_page, db, stops
from tests.helpers import TZ

NOW = datetime(2026, 12, 21, 10, 0, tzinfo=TZ)


@pytest.fixture
def conn(tmp_path: Path) -> sqlite3.Connection:
    c = db.connect(tmp_path / "t.sqlite")
    db.migrate(c)
    return c


def _by_name(conn: sqlite3.Connection) -> dict[str, stops.StopEntry]:
    return {e.name: e for e in stops.list_stops(conn)}


def test_add_suggested_creates_pending_stop(conn: sqlite3.Connection) -> None:
    kind, text = coverage_page.add_suggested(conn, "  Bad Vilbel, Südbahnhof 'A' & \"B\" ", NOW)
    assert kind == "success" and "angelegt" in text
    entry = _by_name(conn)["Bad Vilbel, Südbahnhof 'A' & \"B\""]
    assert entry.active and entry.hafas_id is None


def test_add_suggested_twice_is_error(conn: sqlite3.Connection) -> None:
    coverage_page.add_suggested(conn, "Gießen Bahnhof", NOW)
    kind, text = coverage_page.add_suggested(conn, "gießen  bahnhof", NOW)
    assert kind == "error" and "gibt es schon" in text
    assert len(stops.list_stops(conn)) == 1


@pytest.mark.parametrize("bad", ["", "x", "y" * 101])
def test_add_suggested_bad_name_is_error(conn: sqlite3.Connection, bad: str) -> None:
    kind, _text = coverage_page.add_suggested(conn, bad, NOW)
    assert kind == "error" and stops.list_stops(conn) == []


def test_swap_adds_new_and_deactivates_old(conn: sqlite3.Connection) -> None:
    old = stops.add_stop(conn, "Alte Haltestelle", NOW)
    stops.set_hafas_id(conn, old.rowid, "3000001", NOW)
    kind, text = coverage_page.swap_stop(conn, old.rowid, "Neue Haltestelle", NOW)
    assert kind == "success" and "Neue Haltestelle" in text and "Alte Haltestelle" in text
    found = _by_name(conn)
    assert found["Neue Haltestelle"].active
    assert not found["Alte Haltestelle"].active  # deaktiviert, nicht gelöscht: steht noch in der Liste
    assert found["Alte Haltestelle"].hafas_id == "3000001"


def test_swap_keeps_old_active_when_new_exists(conn: sqlite3.Connection) -> None:
    old = stops.add_stop(conn, "Alte Haltestelle", NOW)
    stops.add_stop(conn, "Neue Haltestelle", NOW)
    kind, _text = coverage_page.swap_stop(conn, old.rowid, "Neue Haltestelle", NOW)
    assert kind == "error"
    assert _by_name(conn)["Alte Haltestelle"].active  # Anlegen scheiterte: nichts abgeschaltet


def test_swap_keeps_old_active_when_name_bad(conn: sqlite3.Connection) -> None:
    old = stops.add_stop(conn, "Alte Haltestelle", NOW)
    kind, _text = coverage_page.swap_stop(conn, old.rowid, " ", NOW)
    assert kind == "error" and _by_name(conn)["Alte Haltestelle"].active


def test_swap_restores_deleted_stop_with_history(conn: sqlite3.Connection) -> None:
    gone = stops.add_stop(conn, "Frühere Haltestelle", NOW)
    stops.set_hafas_id(conn, gone.rowid, "3000002", NOW)
    stops.delete_stop(conn, gone.rowid, NOW)
    old = stops.add_stop(conn, "Alte Haltestelle", NOW)
    kind, text = coverage_page.swap_stop(conn, old.rowid, "Frühere Haltestelle", NOW)
    assert kind == "success" and "wiederhergestellt" in text
    assert _by_name(conn)["Frühere Haltestelle"].hafas_id == "3000002"


@pytest.mark.parametrize(
    ("event", "size", "expected"),
    [
        (SimpleNamespace(selection=SimpleNamespace(rows=[2])), 5, 2),
        (SimpleNamespace(selection=SimpleNamespace(rows=[])), 5, None),
        (SimpleNamespace(selection=SimpleNamespace(rows=[5])), 5, None),  # Tabelle inzwischen kürzer
        (SimpleNamespace(selection=SimpleNamespace(rows=[-1])), 5, None),
        (None, 5, None),  # ohne Auswahl (nur lesen): st.dataframe liefert kein Ereignis
    ],
)
def test_selected(event: object, size: int, expected: int | None) -> None:
    assert coverage_page._selected(event, size) == expected


def test_selectable_only_with_write_access() -> None:
    assert coverage_page._selectable(False, "k") == {}
    assert coverage_page._selectable(True, "k")["selection_mode"] == "single-row"
