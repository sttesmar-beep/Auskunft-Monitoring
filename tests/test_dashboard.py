"""Dashboard: Ampel je Haltestelle (Streamlit AppTest, ohne Browser)."""

import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from streamlit.testing.v1 import AppTest

from rmv_monitor import dashboard, db
from rmv_monitor.config import Config, Stop
from rmv_monitor.db import RunResult
from tests.helpers import TZ, dep


def _save(conn: sqlite3.Connection, stop_id: str, ts: datetime, rt: list[int | None]) -> None:
    deps = [
        dep(ts + timedelta(minutes=5 + i), stop_id=stop_id, trip=f"{stop_id}-{ts:%H%M}-{i}", rt_delay=r)
        for i, r in enumerate(rt)
    ]
    db.save_run(conn, RunResult(stop_id, ts, True, "net", deps))


def test_stop_lights_rows(cfg: Config, conn: sqlite3.Connection) -> None:
    now = datetime(2026, 12, 16, 15, 0, tzinfo=TZ)
    stops = (Stop("A", "Ä-Halt 'eins'"), Stop("B", "B 50%_;"), Stop("C", "C"), Stop("D", "D"))
    _save(conn, "A", now - timedelta(minutes=20), [None, 0])
    _save(conn, "A", now - timedelta(minutes=10), [None, None, None])  # zuletzt keine Echtzeit
    _save(conn, "B", now - timedelta(minutes=10), [2, None])
    db.save_run(conn, RunResult("C", now - timedelta(minutes=10), False, None, [], "Timeout"))
    rows = dashboard.stop_lights(conn, replace(cfg, stops=stops), now)
    assert [(r["Haltestelle"], r["Status"], r["Abfahrten"], r["mit Echtzeit"]) for r in rows] == [
        ("Ä-Halt 'eins'", "🔴 keine Echtzeit", 3, 0),
        ("B 50%_;", "🟢 Echtzeit", 2, 1),
        ("C", "⚪ Messung gestört", 0, 0),
        ("D", "⚪ noch keine Messung", None, None),
    ]
    assert rows[0]["Letzte Messung"] == "16.12. 14:50"
    assert rows[2]["Hinweis"] == "Timeout"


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
    at = AppTest.from_file(str(Path(dashboard.__file__)), default_timeout=60).run()
    assert not at.exception, at.exception
    table = _table_with(at, "Status")
    assert list(table["Haltestelle"]) == [stop.name]
    assert list(table["Status"]) == ["🔴 keine Echtzeit"]
