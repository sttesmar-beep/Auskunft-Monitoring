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


def test_delete_pending_removes_row(conn: sqlite3.Connection) -> None:
    pending = stops.add_stop(conn, "Tippfehler Halt", T0)
    stops.delete_stop(conn, pending.rowid, T0)
    assert stops.list_stops(conn) == []
    assert conn.execute("SELECT COUNT(*) FROM stops").fetchone()[0] == 0
    with pytest.raises(stops.StopError):
        stops.delete_stop(conn, 999, T0)


def test_delete_keeps_data_and_is_not_readded_from_file(conn: sqlite3.Connection, cfg: Config) -> None:
    """Gelöscht: aus Liste und Messung raus, Messdaten bleiben, Datei legt sie nicht wieder an."""
    stops.effective(conn, cfg)
    giessen = stops.list_stops(conn)[0]
    db.save_run(conn, _result("3011016"))
    stops.delete_stop(conn, giessen.rowid, T0)
    assert stops.list_stops(conn) == []
    eff, pending = stops.effective(conn, cfg)  # Datei enthält Gießen weiterhin
    assert eff.stops == () and pending == []
    assert stops.list_stops(conn) == []
    assert conn.execute("SELECT COUNT(*) FROM runs WHERE stop_id = '3011016'").fetchone()[0] == 1
    with pytest.raises(stops.StopError):
        stops.delete_stop(conn, giessen.rowid, T0)  # schon gelöscht

    # gleicher Name wieder angelegt -> mit bisheriger ID und Verlauf zurück
    back = stops.add_stop(conn, "gießen  bahnhof", T0)
    assert back.rowid == giessen.rowid and back.hafas_id == "3011016" and back.active
    eff, _ = stops.effective(conn, cfg)
    assert [s.id for s in eff.stops] == ["3011016"]


def test_new_stop_with_id_of_deleted_stop(conn: sqlite3.Connection, cfg: Config) -> None:
    stops.effective(conn, cfg)
    stops.delete_stop(conn, stops.list_stops(conn)[0].rowid, T0)
    e = stops.add_stop(conn, "Gießen Bf", T0)  # andere Schreibweise, gleiche Haltestelle
    assert stops.record_result(conn, stops.as_stop(e), _result("", board=("3011016",)), T0) is None
    note = stops.get(conn, e.rowid).note
    assert "gelöscht" in note and "Gießen Bahnhof" in note


def _alarms(conn: sqlite3.Connection, items: list[tuple[str, str]]) -> None:
    from rmv_monitor import alerts

    note = alerts.update_state(conn, [alerts.Finding(k, kind, k, "d") for k, kind in items], T0, 24)
    alerts.mark_sent(conn, note, T0)


def _active(conn: sqlite3.Connection) -> set[str]:
    from rmv_monitor import alerts

    return {r["key"] for r in alerts.active_alerts(conn)}


def test_casefold_treats_sz_as_ss(conn: sqlite3.Connection, cfg: Config) -> None:
    """„Giessen“ = „Gießen“ beim Namensvergleich: gelöschte Haltestelle kommt zurück statt doppelt."""
    stops.effective(conn, cfg)
    stops.delete_stop(conn, stops.list_stops(conn)[0].rowid, T0)
    assert stops.add_stop(conn, "Giessen Bahnhof", T0).hafas_id == "3011016"


@pytest.mark.parametrize("action", ["deactivate", "delete"])
def test_alarms_end_silently(conn: sqlite3.Connection, action: str) -> None:
    """Deaktivieren/Löschen beendet ihre Alarme ohne OK-Mail („Echtzeit wieder da“ wäre falsch)."""
    from rmv_monitor import alerts

    ids = {}
    for name, hid in (("A-Halt", "1"), ("B-Halt", "2"), ("C-Halt", "3")):
        e = stops.add_stop(conn, name, T0)
        stops.set_hafas_id(conn, e.rowid, hid, T0)
        ids[hid] = e.rowid
    _alarms(
        conn,
        [
            ("no_rt_stop:1", "no_rt_stop"),
            ("collector:1", "collector"),
            ("no_rt_stop:2", "no_rt_stop"),
            ("no_rt_all", "no_rt_all"),
        ],
    )

    def end(hid: str) -> None:
        if action == "delete":
            stops.delete_stop(conn, ids[hid], T0 + timedelta(hours=1))
        else:
            stops.set_active(conn, ids[hid], False, T0 + timedelta(hours=1))

    end("1")
    assert _active(conn) == {"no_rt_stop:2", "no_rt_all"}  # noch 2 Haltestellen aktiv
    end("3")
    assert _active(conn) == {"no_rt_stop:2"}  # weniger als 2 -> Sammelalarm beendet
    note = alerts.update_state(conn, [alerts.Finding("no_rt_stop:2", "no_rt_stop", "B", "d")], T0, 24)
    assert note.resolved == []  # keine OK-Mail für die still beendeten
    rows = {r["key"]: r for r in alerts.recent_alerts(conn, T0 - timedelta(days=1))}
    assert rows["no_rt_stop:1"]["end_note"] == "beendet (Haltestelle entfernt)"
    assert rows["no_rt_all"]["end_note"] == "beendet (weniger als 2 Haltestellen aktiv)"


def test_activate_does_not_touch_alarms(conn: sqlite3.Connection) -> None:
    e = stops.add_stop(conn, "A-Halt", T0)
    stops.set_hafas_id(conn, e.rowid, "1", T0)
    _alarms(conn, [("no_rt_stop:1", "no_rt_stop")])
    stops.set_active(conn, e.rowid, True, T0)
    assert _active(conn) == {"no_rt_stop:1"}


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
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
        assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM stops").fetchone()[0] == 0


def test_removed_during_measurement_not_saved(conn: sqlite3.Connection) -> None:
    """Während der Messung entfernt: Ergebnis ohne ID wird verworfen, nicht unter „“ gespeichert."""
    e = stops.add_stop(conn, "Wiesbaden Hauptbahnhof", T0)
    stops.delete_stop(conn, e.rowid, T0)
    stop = Stop("", "Wiesbaden Hauptbahnhof")
    assert stops.record_result(conn, stop, _result("", board=("3006907",)), T0) is None
    known = Stop("3011016", "Gießen Bahnhof")  # Datei-Haltestelle ohne Tabelleneintrag: wie bisher speichern
    assert stops.record_result(conn, known, _result("3011016", board=("3011016",)), T0) is not None


def test_stuck_setups_after_three_cycles(conn: sqlite3.Connection) -> None:
    """Haltestelle lässt sich nicht einrichten (Name passt nicht): nach 3 Takten Hinweis in der Übersicht."""
    t0 = datetime(2026, 12, 16, 10, 0, tzinfo=TZ)
    bad = stops.add_stop(conn, "Hanau Hbf 'x' 50%_;", t0)
    stops.add_stop(conn, "Noch nicht gemessen", t0)  # noch kein Versuch: kein Hinweis
    ok = stops.add_stop(conn, "Gut", t0)
    stops.set_hafas_id(conn, ok.rowid, "1", t0)
    stops.set_note(conn, bad.rowid, "Kein Vorschlag „Hanau Hbf“ gefunden", t0 + timedelta(minutes=1))
    assert stops.stuck_setups(conn, t0 + timedelta(minutes=29), min_age=timedelta(minutes=30)) == []
    stuck = stops.stuck_setups(conn, t0 + timedelta(minutes=30), min_age=timedelta(minutes=30))
    assert [(e.name, e.note) for e in stuck] == [
        ("Hanau Hbf 'x' 50%_;", "Kein Vorschlag „Hanau Hbf“ gefunden")
    ]
    stops.set_active(conn, bad.rowid, False, t0 + timedelta(minutes=31))
    assert stops.stuck_setups(conn, t0 + timedelta(hours=2), min_age=timedelta(minutes=30)) == []
