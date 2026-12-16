"""Prüfung beim Update: der neue Stand liest die echte Datenbank **nur lesend**, also noch im alten Schema
(umgestellt wird erst nach dem Umschalten). Alle nur lesenden Befehle müssen mit jedem älteren Schema laufen.

Nachgestellt nach dem Rücksprung vom 16.12.2026 („no such column: deleted“ in selfcheck).
"""

import sqlite3
from datetime import datetime
from pathlib import Path

import pytest

from rmv_monitor import cli, db
from rmv_monitor.db import RunResult
from tests.helpers import TZ, dep


def _old_db(path: Path, version: int) -> None:
    conn = sqlite3.connect(path)
    for v in range(1, version + 1):
        conn.executescript(db._MIGRATIONS[v])
    conn.execute(f"PRAGMA user_version = {version}")  # sql-ok: Test, feste Zahl
    conn.commit()
    conn.row_factory = sqlite3.Row
    now = datetime.now(TZ)
    db.save_run(conn, RunResult("3011016", now, True, "net", [dep(now, stop_id="3011016", rt_delay=1)]))
    conn.execute(
        "INSERT INTO alerts (key, kind, subject, detail, first_ts, last_seen_ts) VALUES (?, ?, ?, ?, ?, ?)",
        ("no_rt_stop:3011016", "no_rt_stop", "Gießen Bahnhof", "d", db.to_db_ts(now), db.to_db_ts(now)),
    )
    if version >= 2:
        conn.execute(
            "INSERT INTO stops (name, name_key, hafas_id, active, note, created_ts, updated_ts) "
            "VALUES ('Gießen Bahnhof', 'gießen bahnhof', '3011016', 1, '', ?, ?)",
            (db.to_db_ts(now), db.to_db_ts(now)),
        )
    if version >= 3:
        conn.execute(
            "INSERT INTO settings (key, value, updated_ts) VALUES ('alerts.no_rt_all_minutes', '20', ?)",
            (db.to_db_ts(now),),
        )
    conn.commit()
    conn.close()


@pytest.mark.parametrize("version", range(1, db.SCHEMA_VERSION))
@pytest.mark.parametrize(
    "args",
    [["selfcheck"], ["alerts", "--dry-run"], ["health"], ["check-config"], ["lagebericht"]],
    ids=["selfcheck", "alerts-dry-run", "health", "check-config", "lagebericht"],
)
def test_readonly_commands_work_with_older_schema(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: int, args: list[str]
) -> None:
    path = tmp_path / "alt.sqlite"
    monkeypatch.setenv("RMV_MONITOR_DB", str(path))
    _old_db(path, version)
    before = path.read_bytes()
    assert cli.main(args) == 0
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == version  # nichts umgestellt
    assert path.read_bytes() == before  # Live-Datenbank unberührt
