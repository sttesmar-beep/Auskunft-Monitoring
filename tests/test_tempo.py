"""Tempo des Dashboards: Regeln als Test (Index, Zeitstempel, Zwischenspeicher, Vorschläge).

Gegenproben: falsches Zeitformat bleibt ein Fehler, Zwischenspeicher wird nach neuer Messung oder Änderung
an Haltestellen/Einstellungen neu berechnet.
"""

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from rmv_monitor import db, metrics


def test_stop_runs_uses_index(conn: sqlite3.Connection) -> None:
    """Messungen + Abfahrten verknüpfen ohne Hilfsindex (sonst je Seitenaufruf Sekunden)."""
    plan = " ".join(
        r[3]
        for r in conn.execute(
            "EXPLAIN QUERY PLAN SELECT r.id FROM runs r LEFT JOIN departures d ON d.run_id = r.id "
            "WHERE r.run_ts >= ?",
            ("",),
        )
    )
    assert "departures_run" in plan and "AUTOMATIC" not in plan


def test_index_on_old_database(tmp_path: Path) -> None:
    path = tmp_path / "alt.sqlite"
    old = sqlite3.connect(path)
    for version in range(1, 12):
        old.executescript(db._MIGRATIONS[version])
    old.execute("PRAGMA user_version = 11")
    old.commit()
    old.close()
    with db.opened(path) as c:
        names = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
        assert "departures_run" in names and c.execute("PRAGMA user_version").fetchone()[0] >= 12


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("2026-12-21T09:13:05Z", datetime(2026, 12, 21, 9, 13, 5, tzinfo=UTC)),
        ("2026-02-28T23:59:59Z", datetime(2026, 2, 28, 23, 59, 59, tzinfo=UTC)),
        ("2028-02-29T00:00:00Z", datetime(2028, 2, 29, tzinfo=UTC)),  # Schaltjahr
    ],
)
def test_from_db_ts(text: str, expected: datetime) -> None:
    got = db.from_db_ts(text)
    assert got == expected and got.tzinfo is not None and got.utcoffset() == timedelta(0)
    assert db.to_db_ts(got) == text


@pytest.mark.parametrize(
    "bad",
    ["2026-12-21 09:13:05", "2026-12-21T09:13:05", "2026-12-21T09:13:05+01:00", "2026-12-21", "", "x"],
)
def test_from_db_ts_rejects_other_formats(bad: str) -> None:
    with pytest.raises(ValueError):
        db.from_db_ts(bad)


def test_mixed_columns_as_text() -> None:
    """Zahl und „–“ in einer Spalte: ganz als Text (sonst Warnung in jedem Seitenaufruf)."""
    from rmv_monitor import ui

    rows = [{"A": 3, "B": 1.5, "C": "x"}, {"A": "–", "B": 2.0, "C": None}, {"A": None, "B": "–", "C": "y"}]
    assert ui.mixed_as_text(rows) == [
        {"A": "3", "B": "1,5", "C": "x"},
        {"A": "–", "B": "2", "C": None},
        {"A": None, "B": "–", "C": "y"},
    ]
    clean = [{"A": 1, "B": "x"}, {"A": 2, "B": "y"}]
    assert ui.mixed_as_text(clean) is clean  # nichts zu tun: unverändert
    assert ui.mixed_as_text([]) == []


def test_no_deprecated_width_option() -> None:
    """Projektregel: use_container_width ist in Streamlit abgekündigt (Warnung je Aufruf, später Fehler)."""
    src = Path(__file__).parents[1] / "src" / "rmv_monitor"
    assert [p.name for p in src.glob("*.py") if "use_container_width" in p.read_text()] == []


# --- Zwischenspeicher (cache.py) ---


def _file_db(tmp_path: Path) -> sqlite3.Connection:
    conn = db.connect(tmp_path / "c.sqlite")
    conn.row_factory = sqlite3.Row
    return conn


def test_stand_is_start_of_ten_minutes() -> None:
    """Auf dem Server kommt alle ~5 s ein Messlauf: mit Minuten-Stand war der Speicher jede Minute leer."""
    from rmv_monitor import cache

    now = datetime(2026, 12, 31, 23, 59, 59, 999999, tzinfo=UTC)
    assert cache.stand(now) == datetime(2026, 12, 31, 23, 50, tzinfo=UTC)
    assert cache.stand(cache.stand(now)) == cache.stand(now)
    assert cache.stand(datetime(2026, 12, 31, 0, 0, tzinfo=UTC)) == datetime(2026, 12, 31, 0, 0, tzinfo=UTC)
    assert cache.stand(datetime(2026, 12, 31, 0, 9, 59, tzinfo=UTC)).minute == 0


def test_token_changes_with_data_and_settings(tmp_path: Path) -> None:
    from rmv_monitor import cache, settings, stops
    from rmv_monitor.db import RunResult
    from tests.helpers import dep

    conn = _file_db(tmp_path)
    at = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    empty = cache.token(conn, at)
    assert empty is not None and empty == cache.token(conn, at)  # gleich bleibt gleich
    stops.add_stop(conn, "Erste", at)
    settings.set_value(conn, "schedule.interval_min", 20, at)
    full = cache.token(conn, at)
    assert full == cache.token(conn, at) == cache.token(db.connect(tmp_path / "c.sqlite"), at)  # stabil
    db.save_run(conn, RunResult("1", at - timedelta(minutes=5), True, "net", [dep(at, stop_id="1")]))
    one = cache.token(conn, at)
    assert one != full  # neue Messung vor dem Stand
    db.save_run(conn, RunResult("1", at + timedelta(seconds=30), True, "net", [dep(at, stop_id="1")]))
    assert cache.token(conn, at) == one  # Messung in der laufenden Minute: erst ab der nächsten
    for later in (1, 5, 9):  # weitere Läufe innerhalb der 10 min: gleicher Stand, Speicher gilt weiter
        db.save_run(conn, RunResult("1", at + timedelta(minutes=later), True, "net", [dep(at, stop_id="1")]))
        assert cache.token(conn, cache.stand(at + timedelta(minutes=later, seconds=30))) == one
    assert cache.token(conn, cache.stand(at + timedelta(minutes=10))) != one
    stops.add_stop(conn, "Neu 'Halt' 50%_;", at)
    two = cache.token(conn, at)
    assert two != one  # Haltestelle angelegt: sofort neu
    settings.set_value(conn, "schedule.interval_min", 17, at)
    assert cache.token(conn, at) != two  # Einstellung geändert: sofort neu
    before = cache.token(conn, at + timedelta(minutes=1))
    conn.execute("DELETE FROM departures WHERE run_id = (SELECT MIN(id) FROM runs)")
    conn.execute("DELETE FROM runs WHERE id = (SELECT MIN(id) FROM runs)")
    assert cache.token(conn, at + timedelta(minutes=1)) != before  # alte Daten gelöscht


def test_token_none_in_memory() -> None:
    from rmv_monitor import cache

    mem = sqlite3.connect(":memory:")
    db.migrate(mem)
    assert cache.token(mem, datetime(2026, 12, 21, tzinfo=UTC)) is None


def test_memo_computes_once_per_key() -> None:
    from rmv_monitor import cache

    cache.clear()
    calls: list[int] = []

    def compute() -> int:
        calls.append(1)
        return len(calls)

    tok = ("datei", 1, 2, "abc")
    assert cache.memo(tok, ("x", 1), compute) == 1
    assert cache.memo(tok, ("x", 1), compute) == 1  # aus dem Speicher
    assert cache.memo(tok, ("x", 2), compute) == 2  # anderer Schlüssel
    assert cache.memo((*tok[:3], "neu"), ("x", 1), compute) == 3  # anderer Datenstand
    assert cache.memo(None, ("x", 1), compute) == 4  # ohne Datenstand: immer rechnen
    assert cache.memo(None, ("x", 1), compute) == 5
    cache.clear()
    assert cache.memo(tok, ("x", 1), compute) == 6


def test_cached_trip_states_same_as_direct(tmp_path: Path) -> None:
    """Gegenprobe: gleiche Fahrten wie ohne Zwischenspeicher, auch nach neuer Messung."""
    from rmv_monitor import cache
    from rmv_monitor.db import RunResult
    from tests.helpers import dep

    cache.clear()
    conn = _file_db(tmp_path)
    at = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    since, until = at - timedelta(days=1), at
    ops = metrics.OpFilter()
    db.save_run(
        conn, RunResult("1", at - timedelta(minutes=9), True, "net", [dep(at, stop_id="1", trip="a")])
    )
    first = cache.trip_states(conn, cache.token(conn, at), since, until, 60, ops)
    assert first == metrics.trip_states(conn, since, until, 60, ops) and len(first) == 1
    db.save_run(
        conn, RunResult("2", at - timedelta(minutes=8), True, "net", [dep(at, stop_id="2", trip="b")])
    )
    second = cache.trip_states(conn, cache.token(conn, at), since, until, 60, ops)
    assert second == metrics.trip_states(conn, since, until, 60, ops) and len(second) == 2
    second.clear()  # Aufrufer verändert seine Liste: der Speicher bleibt heil
    assert len(cache.trip_states(conn, cache.token(conn, at), since, until, 60, ops)) == 2
