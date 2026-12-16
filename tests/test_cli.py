import json
import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from rmv_monitor import cli, db, scheduler
from rmv_monitor.config import Config, Stop
from rmv_monitor.db import RunResult
from tests.helpers import DATA_DIR, Generator


class FakeCollector:
    def __init__(self, cfg: Config, debug_dir: Path | None = None) -> None:
        self.cfg = cfg

    def __enter__(self) -> "FakeCollector":
        return self

    def __exit__(self, *exc: object) -> None:
        pass

    def collect(self, stop: Stop) -> RunResult:
        now = datetime.now(self.cfg.tz)
        if stop.id == "403":
            return RunResult(stop.id, now, False, None, [], "HTTP 403")
        return RunResult(stop.id, now, True, "net", Generator().departures(now))


def test_run_cycle_saves(cfg: Config) -> None:
    path = Path(os.environ["RMV_MONITOR_DB"])
    res = scheduler.run_cycle(
        cfg, path, stops=(Stop("1000", "A"), Stop("403", "B")), collector_factory=FakeCollector
    )
    assert [r.ok for r in res] == [True, False]
    with db.opened(path, readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM departures").fetchone()[0] == 40


def _seed() -> None:
    cfg_tz = datetime.now().astimezone().tzinfo
    with db.opened(Path(os.environ["RMV_MONITOR_DB"])) as conn:
        now = datetime.now(cfg_tz)
        db.save_run(
            conn, RunResult("936433", now - timedelta(minutes=2), True, "net", Generator().departures(now))
        )


def test_check_config_and_parse_debug(tmp_path: Path) -> None:
    assert cli.main(["check-config"]) == 0
    f = tmp_path / "x_net.json"
    f.write_text(json.dumps([json.loads((DATA_DIR / "stationboard.json").read_text("utf-8"))]), "utf-8")
    assert cli.main(["parse-debug", str(f)]) == 0
    f.write_text("[]", "utf-8")
    assert cli.main(["parse-debug", str(f)]) == 1


def test_health_backup_selfcheck(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(scheduler, "in_operating_hours", lambda *_a: True)
    assert cli.main(["health"]) == 1  # noch keine Datenbank
    _seed()
    assert cli.main(["health"]) == 0
    assert cli.main(["health", "--max-age-min", "1"]) == 1
    target = tmp_path / "sicherung" / "monitor.sqlite"
    assert cli.main(["backup", str(target)]) == 0
    with sqlite3.connect(target) as c:
        assert c.execute("SELECT COUNT(*) FROM departures").fetchone()[0] == 40
    assert cli.main(["selfcheck", "--db", str(target)]) == 0
    assert cli.main(["alerts", "--dry-run"]) == 0
    assert cli.main(["alerts"]) == 0


def test_bad_config_exit_code(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RMV_MONITOR_CONFIG", str(tmp_path / "fehlt.toml"))
    assert cli.main(["check-config"]) == 2


def test_notify_without_mail_only_logs() -> None:
    assert cli.main(["notify", "Sicherung fehlgeschlagen", "Details: 'x' 100%"]) == 0


def test_selfcheck_detects_corrupt_db(tmp_path: Path) -> None:
    p = tmp_path / "kaputt.sqlite"
    p.write_bytes(b"SQLite format 3\x00" + b"\xff" * 4096)
    with pytest.raises(sqlite3.DatabaseError):
        cli.main(["selfcheck", "--db", str(p)])


def test_test_mail_requires_config() -> None:
    with pytest.raises(RuntimeError, match="nicht eingerichtet"):
        cli.main(["test-mail"])


def test_db_newer_schema_refused(tmp_path: Path) -> None:
    p = tmp_path / "neu.sqlite"
    with sqlite3.connect(p) as c:
        c.execute("PRAGMA user_version = 99")
    with pytest.raises(RuntimeError, match="Schema 99"):
        db.connect(p)
