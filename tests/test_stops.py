"""Haltestellen in der Datenbank: Dashboard, Übernahme aus monitor.toml, ID automatisch ermitteln."""

import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from rmv_monitor import db, stops
from rmv_monitor.config import Config, Stop
from rmv_monitor.db import RunResult
from tests.helpers import TZ, dep

T0 = datetime(2026, 12, 16, 10, 0, tzinfo=TZ)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Gießen Bahnhof", "Gießen Bahnhof"),
        ("  Gießen   Bahnhof\t", "Gießen Bahnhof"),
        ("Frankfurt (Main) Hauptbahnhof", "Frankfurt (Main) Hauptbahnhof"),
        ("O'Brien-Straße 50%_;", "O'Brien-Straße 50%_;"),
    ],
)
def test_normalize_name(raw: str, expected: str) -> None:
    assert stops.normalize_name(raw) == expected


@pytest.mark.parametrize("bad", ["", "   ", "a", "x" * 101, "Halt\x00", "Halt\nZwei", "Halt​"])
def test_normalize_name_rejects(bad: str) -> None:
    with pytest.raises(stops.StopError):
        stops.normalize_name(bad)


def test_add_list_duplicate(conn: sqlite3.Connection) -> None:
    a = stops.add_stop(conn, "  Gießen  Bahnhof ", T0)
    assert (a.name, a.hafas_id, a.active, a.note) == ("Gießen Bahnhof", None, True, "")
    with pytest.raises(stops.StopError, match="gibt es schon"):
        stops.add_stop(conn, "GIEßEN  BAHNHOF", T0)
    with pytest.raises(stops.StopError, match="gibt es schon"):
        stops.add_stop(conn, "gießen bahnhof", T0)
    b = stops.add_stop(conn, "O'Brien-Straße 50%_;", T0)
    assert [e.name for e in stops.list_stops(conn)] == ["Gießen Bahnhof", "O'Brien-Straße 50%_;"]
    assert b.rowid > a.rowid


def test_sync_from_config_is_idempotent(conn: sqlite3.Connection, cfg: Config) -> None:
    eff, pending = stops.effective(conn, cfg)
    assert [(s.id, s.name) for s in eff.stops] == [("3011016", "Gießen Bahnhof")] and pending == []
    eff2, _ = stops.effective(conn, cfg)
    assert len(stops.list_stops(conn)) == 1 and eff2.stops == eff.stops
    # deaktiviert bleibt deaktiviert, auch wenn er noch in monitor.toml steht
    stops.set_active(conn, stops.list_stops(conn)[0].rowid, False, T0)
    eff3, _ = stops.effective(conn, cfg)
    assert eff3.stops == () and len(stops.list_stops(conn)) == 1


def test_config_stop_matching_existing_name_not_duplicated(conn: sqlite3.Connection, cfg: Config) -> None:
    stops.add_stop(conn, "Gießen Bahnhof", T0)  # im Dashboard angelegt, ID noch offen
    eff, pending = stops.effective(conn, cfg)
    assert len(stops.list_stops(conn)) == 1
    assert eff.stops == () and [p.name for p in pending] == ["Gießen Bahnhof"]


def test_effective_readonly_without_stops_table(tmp_path: Path, cfg: Config) -> None:
    """Prüfung vor dem Umschalten liest nur: alte Datenbank ohne Tabelle -> Haltestellen der Datei."""
    path = tmp_path / "alt.sqlite"
    with sqlite3.connect(path) as c:
        c.execute("CREATE TABLE runs (id INTEGER PRIMARY KEY)")
        c.execute("PRAGMA user_version = 1")
    with db.opened(path, readonly=True) as ro:
        eff, pending = stops.effective(ro, cfg, sync=False)
    assert eff.stops == cfg.stops and pending == []
    with sqlite3.connect(path) as c:
        assert c.execute("PRAGMA user_version").fetchone()[0] == 1  # nicht umgestellt


def _result(
    stop_id: str, ok: bool = True, board: tuple[str, ...] = (), error: str | None = None
) -> RunResult:
    deps = [dep(T0 + timedelta(minutes=5), stop_id=stop_id, trip="t1")] if ok else []
    return RunResult(stop_id, T0, ok, "net" if ok else None, deps, error, board_stop_ids=board)


def test_pending_stop_gets_hafas_id(conn: sqlite3.Connection, cfg: Config) -> None:
    cfg = replace(cfg, stops=())
    e = stops.add_stop(conn, "Wiesbaden Hauptbahnhof", T0)
    _, pending = stops.effective(conn, cfg)
    stop = stops.as_stop(pending[0])
    assert stop == Stop("", "Wiesbaden Hauptbahnhof")
    saved = stops.record_result(conn, stop, _result("", board=("3006907",)), T0)
    assert saved is not None and saved.stop_id == "3006907"
    assert {d.stop_id for d in saved.departures} == {"3006907"}
    entry = stops.get(conn, e.rowid)
    assert entry.hafas_id == "3006907" and entry.note == ""
    eff, pending = stops.effective(conn, cfg)
    assert [s.id for s in eff.stops] == ["3006907"] and pending == []


def test_pending_stop_not_found_keeps_note(conn: sqlite3.Connection, cfg: Config) -> None:
    e = stops.add_stop(conn, "Gießen Bhf", T0)
    err = "kein Vorschlag passt genau zu „Gießen Bhf“ (Vorschläge: Haltestelle Gießen Bahnhof)"
    saved = stops.record_result(conn, Stop("", "Gießen Bhf"), _result("", ok=False, error=err), T0)
    assert saved is None  # ohne ID nicht speichern
    entry = stops.get(conn, e.rowid)
    assert entry.hafas_id is None and "Haltestelle Gießen Bahnhof" in entry.note


def test_pending_stop_id_taken_by_other(conn: sqlite3.Connection, cfg: Config) -> None:
    stops.effective(conn, cfg)  # Gießen Bahnhof 3011016 aus der Datei
    e = stops.add_stop(conn, "Gießen Hbf", T0)
    saved = stops.record_result(conn, Stop("", "Gießen Hbf"), _result("", board=("3011016",)), T0)
    assert saved is None
    entry = stops.get(conn, e.rowid)
    assert entry.hafas_id is None and "Gießen Bahnhof" in entry.note


def test_resolved_stop_id_mismatch_noted(conn: sqlite3.Connection, cfg: Config) -> None:
    cfg = replace(cfg, stops=(Stop("936433", "Gießen Bahnhof"),))
    eff, _ = stops.effective(conn, cfg)
    stop = eff.stops[0]
    saved = stops.record_result(conn, stop, _result("936433", board=("3011016",)), T0)
    assert saved is not None and saved.stop_id == "936433"  # Schlüssel bleibt, Messung zählt
    assert "3011016" in stops.list_stops(conn)[0].note
    stops.record_result(conn, stop, _result("936433", board=("936433",)), T0)
    assert stops.list_stops(conn)[0].note == ""


def test_remove_only_unresolved(conn: sqlite3.Connection, cfg: Config) -> None:
    stops.effective(conn, cfg)
    resolved = stops.list_stops(conn)[0]
    with pytest.raises(stops.StopError, match="deaktivieren"):
        stops.remove_stop(conn, resolved.rowid)
    pending = stops.add_stop(conn, "Tippfehler Halt", T0)
    stops.remove_stop(conn, pending.rowid)
    assert [e.name for e in stops.list_stops(conn)] == ["Gießen Bahnhof"]
    with pytest.raises(stops.StopError):
        stops.remove_stop(conn, 999)


def test_migration_keeps_existing_data(tmp_path: Path) -> None:
    """Schema 1 -> 2: vorhandene Messungen bleiben, Tabelle stops kommt dazu."""
    path = tmp_path / "v1.sqlite"
    c = sqlite3.connect(path)
    c.executescript(db._MIGRATIONS[1])
    c.execute("PRAGMA user_version = 1")
    c.close()
    with db.opened(path) as conn:
        db.save_run(conn, _result("3011016"))
    with db.opened(path) as conn:
        db.save_run(conn, _result("3011016"))
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION == 2
        assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM stops").fetchone()[0] == 0


def test_removed_during_measurement_not_saved(conn: sqlite3.Connection) -> None:
    """Während der Messung entfernt: Ergebnis ohne ID wird verworfen, nicht unter „“ gespeichert."""
    e = stops.add_stop(conn, "Wiesbaden Hauptbahnhof", T0)
    stops.remove_stop(conn, e.rowid)
    stop = Stop("", "Wiesbaden Hauptbahnhof")
    assert stops.record_result(conn, stop, _result("", board=("3006907",)), T0) is None
    known = Stop("3011016", "Gießen Bahnhof")  # Datei-Haltestelle ohne Tabelleneintrag: wie bisher speichern
    assert stops.record_result(conn, known, _result("3011016", board=("3011016",)), T0) is not None
