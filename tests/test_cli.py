import json
import os
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from rmv_monitor import cli, db, scheduler
from rmv_monitor.config import Config, Stop
from rmv_monitor.db import RunResult
from tests.helpers import DATA_DIR, Generator


class FakeCollector:
    def __init__(self, cfg: Config, debug_dir: Path | None = None, keep_request: bool = False) -> None:
        self.cfg = cfg
        self.last_request = None  # Mischbetrieb: keine Vorlage -> übrige im Browser (Rückfall)

    def __enter__(self) -> "FakeCollector":
        return self

    def __exit__(self, *exc: object) -> None:
        pass

    def collect(self, stop: Stop) -> RunResult:
        now = datetime.now(self.cfg.tz)
        if stop.id == "403":
            return RunResult(stop.id, now, False, None, [], "HTTP 403")
        if stop.name == "Gibt es nicht":
            return RunResult(stop.id, now, False, None, [], "kein Vorschlag passt genau zu „Gibt es nicht“")
        board = (stop.id or "3006907",)  # neue Haltestelle: ID wie aus der StationBoard-Anfrage
        deps = [replace(d, stop_id=stop.id) for d in Generator().departures(now)]  # wie der echte Collector
        return RunResult(stop.id, now, True, "net", deps, board_stop_ids=board)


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


def test_cycle_with_stops_from_dashboard(cfg: Config) -> None:
    """Messschleife: Haltestellen aus Datei + Dashboard; neue bekommen ihre ID bei der ersten Messung."""
    from rmv_monitor import stops

    path = Path(os.environ["RMV_MONITOR_DB"])
    now = datetime.now(cfg.tz)
    with db.opened(path) as conn:
        stops.add_stop(conn, "Wiesbaden Hauptbahnhof", now)
        stops.add_stop(conn, "Gibt es nicht", now)
    res = scheduler.measure(cfg, path, collector_factory=FakeCollector)
    assert len(res) == 3
    with db.opened(path, readonly=True) as conn:
        runs = conn.execute("SELECT stop_id FROM runs ORDER BY id").fetchall()
        assert [r[0] for r in runs] == ["3011016", "3006907"]  # ohne ID nichts gespeichert
        assert {r[0] for r in conn.execute("SELECT DISTINCT stop_id FROM departures")} == {
            "3011016",
            "3006907",
        }
        entries = {e.name: e for e in stops.list_stops(conn)}
    assert entries["Wiesbaden Hauptbahnhof"].hafas_id == "3006907"
    assert entries["Gibt es nicht"].hafas_id is None and "kein Vorschlag" in entries["Gibt es nicht"].note
    res = scheduler.measure(cfg, path, collector_factory=FakeCollector)
    with db.opened(path, readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM runs WHERE stop_id = '3006907'").fetchone()[0] == 2


def test_cycle_without_any_stop(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    path = Path(os.environ["RMV_MONITOR_DB"])
    assert scheduler.measure(replace(cfg, stops=()), path, collector_factory=FakeCollector) == []


def test_run_cycle_warns_when_too_slow(cfg: Config, caplog: pytest.LogCaptureFixture) -> None:
    path = Path(os.environ["RMV_MONITOR_DB"])
    fast = replace(cfg, alerts=replace(cfg.alerts, slow_cycle_share=0.000001))
    scheduler.run_cycle(fast, path, stops=(Stop("1000", "A"),), collector_factory=FakeCollector)
    assert "Messrunde dauerte" in caplog.text
    caplog.clear()
    scheduler.run_cycle(cfg, path, stops=(Stop("1000", "A"),), collector_factory=FakeCollector)
    assert "Messrunde dauerte" not in caplog.text
