"""Versetzt gleichzeitige Abfragen (schedule.parallel): Stränge, Startsperre, Reihenfolge, Ausfälle."""

import os
import threading
import time
from contextlib import AbstractContextManager
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from rmv_monitor import config, db, metrics, scheduler, settings
from rmv_monitor.config import Config, ConfigError, Stop
from rmv_monitor.db import RunResult
from tests.helpers import Generator

STOPS = tuple(Stop(str(1000 + n), f"Halt {n} ' \" % _ ; Ä") for n in range(6))


class Recorder:
    """Protokoll aller Strang-Ereignisse (threadsicher)."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.events: list[tuple[float, str, str]] = []  # (Zeit, Strang, Ereignis)
        self.in_start = 0
        self.max_in_start = 0
        self.in_collect = 0
        self.max_in_collect = 0

    def add(self, what: str) -> None:
        with self.lock:
            self.events.append((time.monotonic(), threading.current_thread().name, what))


def fake_factory(rec: Recorder, fail_enter: set[str] | None = None) -> Any:
    class Fake:
        def __init__(self, cfg: Config, debug_dir: Path | None = None, start_lock: Any = None) -> None:
            self.cfg = cfg
            self.start_lock: AbstractContextManager[Any] = start_lock or threading.Lock()

        def __enter__(self) -> "Fake":
            name = threading.current_thread().name
            if fail_enter and name in fail_enter:
                raise RuntimeError(f"Browser startet nicht ({name})")
            rec.add("enter")
            return self

        def __exit__(self, *exc: object) -> None:
            rec.add("exit")

        def collect(self, stop: Stop) -> RunResult:
            with self.start_lock:  # wie der echte Collector: Laden + Cookie unter der Sperre
                with rec.lock:
                    rec.in_start += 1
                    rec.max_in_start = max(rec.max_in_start, rec.in_start)
                time.sleep(0.03)
                with rec.lock:
                    rec.in_start -= 1
            with rec.lock:
                rec.in_collect += 1
                rec.max_in_collect = max(rec.max_in_collect, rec.in_collect)
            time.sleep(0.08)  # Suche + Warten: gleichzeitig erlaubt
            with rec.lock:
                rec.in_collect -= 1
            rec.add(f"collect {stop.id}")
            now = datetime.now(self.cfg.tz)
            deps = [replace(d, stop_id=stop.id) for d in Generator().departures(now)][:3]
            return RunResult(stop.id, now, True, "net", deps, board_stop_ids=(stop.id,))

    return Fake


def _cfg(cfg: Config, parallel: int, pause: float = 0.0) -> Config:
    # Stränge im Browser (ohne Mischbetrieb; der steht in test_mischbetrieb.py)
    return replace(
        cfg,
        schedule=replace(cfg.schedule, parallel=parallel, pause_between_stops_s=pause, direct_query=False),
    )


@pytest.mark.parametrize("parallel", [1, 2])
def test_results_in_stop_order_and_saved(cfg: Config, parallel: int) -> None:
    rec = Recorder()
    path = Path(os.environ["RMV_MONITOR_DB"])
    res = scheduler.run_cycle(_cfg(cfg, parallel), path, stops=STOPS, collector_factory=fake_factory(rec))
    assert [r.stop_id for r in res] == [s.id for s in STOPS]  # Reihenfolge wie die Haltestellen
    with db.opened(path, readonly=True) as conn:
        saved = [r[0] for r in conn.execute("SELECT stop_id FROM runs ORDER BY stop_id")]
    assert saved == sorted(s.id for s in STOPS)
    lanes = {name for _, name, what in rec.events if what == "enter"}
    assert len(lanes) == parallel
    assert rec.max_in_start == 1  # Startsperre: nie zwei gleichzeitig beim Laden/Cookie
    if parallel == 2:
        assert rec.max_in_collect == 2  # Suche/Warten liefen wirklich gleichzeitig
        per_lane = [
            sum(1 for _, n, w in rec.events if n == lane and w.startswith("collect")) for lane in lanes
        ]
        assert sorted(per_lane) == [3, 3] or min(per_lane) >= 2  # Arbeit verteilt


def test_two_lanes_are_faster(cfg: Config) -> None:
    durations = {}
    path = Path(os.environ["RMV_MONITOR_DB"])
    for parallel in (1, 2):
        started = time.monotonic()
        scheduler.run_cycle(
            _cfg(cfg, parallel, pause=0.05),
            path,
            stops=STOPS,
            save=False,
            collector_factory=fake_factory(Recorder()),
        )
        durations[parallel] = time.monotonic() - started
    assert durations[2] < durations[1] * 0.8, durations


def test_one_lane_fails_other_takes_all(cfg: Config, caplog: pytest.LogCaptureFixture) -> None:
    rec = Recorder()
    res = scheduler.run_cycle(
        _cfg(cfg, 2),
        Path(os.environ["RMV_MONITOR_DB"]),
        stops=STOPS,
        save=False,
        collector_factory=fake_factory(rec, fail_enter={"messung-1"}),
    )
    assert [r.stop_id for r in res] == [s.id for s in STOPS]
    assert "Messstrang ausgefallen: Browser startet nicht (messung-1)" in caplog.text


def test_all_lanes_fail_raises(cfg: Config) -> None:
    with pytest.raises(RuntimeError, match="Browser startet nicht"):
        scheduler.run_cycle(
            _cfg(cfg, 2),
            Path(os.environ["RMV_MONITOR_DB"]),
            stops=STOPS,
            save=False,
            collector_factory=fake_factory(Recorder(), fail_enter={"messung-1", "messung-2"}),
        )


def test_stop_event_ends_both_lanes(cfg: Config) -> None:
    stop_event = threading.Event()
    stop_event.set()
    res = scheduler.run_cycle(
        _cfg(cfg, 2, pause=10),
        Path(os.environ["RMV_MONITOR_DB"]),
        stops=STOPS,
        save=False,
        stop_event=stop_event,
        collector_factory=fake_factory(Recorder()),
    )
    assert res == []


def test_single_stop_uses_one_lane(cfg: Config) -> None:
    rec = Recorder()
    scheduler.run_cycle(
        _cfg(cfg, 2),
        Path(os.environ["RMV_MONITOR_DB"]),
        stops=STOPS[:1],
        save=False,
        collector_factory=fake_factory(rec),
    )
    assert sum(1 for _, _, w in rec.events if w == "enter") == 1


@pytest.mark.parametrize("value", [0, 3, -1, True, 1.5, "2"])
def test_parallel_out_of_range_rejected(value: Any) -> None:
    with pytest.raises(ConfigError, match=r"schedule\.parallel"):
        config.validate_schedule(replace(config.Schedule(), parallel=value))
    with pytest.raises(settings.SettingError):
        settings.parse_value("schedule.parallel", value)


def test_parallel_setting_applies(cfg: Config) -> None:
    path = Path(os.environ["RMV_MONITOR_DB"])
    now = datetime.now(cfg.tz)
    with db.opened(path) as conn:
        assert settings.apply(conn, cfg).schedule.parallel == 1  # Standard
        assert settings.set_value(conn, "schedule.parallel", 2, now)
        assert settings.apply(conn, cfg).schedule.parallel == 2
        assert settings.reset(conn, "schedule.parallel", now)
        assert settings.apply(conn, cfg).schedule.parallel == 1


def test_example_config_defaults() -> None:
    """Beispiel-Datei: 1 Strang, 2 s Pause (wie die Standardwerte)."""
    cfg = config.load_config(Path(__file__).resolve().parents[1] / "config" / "monitor.beispiel.toml")
    assert cfg.schedule.parallel == 1 == config.Schedule().parallel
    assert cfg.schedule.pause_between_stops_s == 2 == config.Schedule().pause_between_stops_s


def test_cycle_estimate_split_across_lanes(cfg: Config) -> None:
    path = Path(os.environ["RMV_MONITOR_DB"])
    now = datetime.now(cfg.tz)
    with db.opened(path) as conn:
        for s in STOPS[:4]:
            db.save_run(conn, RunResult(s.id, now - timedelta(minutes=1), True, "net", [], duration_s=10.0))
        ids = [s.id for s in STOPS[:4]]
        since = now - timedelta(hours=1)
        assert metrics.cycle_estimate_s(conn, ids, 2.0, since) == 4 * 10 + 3 * 2
        assert metrics.cycle_estimate_s(conn, ids, 2.0, since, parallel=2) == (40 + 2 * 2) / 2
        one = metrics.cycle_load(conn, ids, 2.0, 10, 0.8, since)
        two = metrics.cycle_load(conn, ids, 2.0, 10, 0.8, since, parallel=2)
    assert one is not None and two is not None
    assert two.cycle_s < one.cycle_s and two.free_stops > one.free_stops


def test_start_lock_has_max_wait(cfg: Config, caplog: pytest.LogCaptureFixture) -> None:
    """Hängt ein Strang mit der Startsperre, startet der andere nach der Höchstwartezeit trotzdem."""
    from rmv_monitor.collector import Collector

    quick = replace(cfg, collector=replace(cfg.collector, page_timeout_s=0.05, consent_wait_s=0))
    lock = threading.Lock()
    c = Collector(quick, start_lock=lock)
    assert c._acquire_start() is True  # frei: geholt
    started = time.monotonic()
    assert c._acquire_start() is False  # belegt: nach ~0,1 s trotzdem weiter
    assert time.monotonic() - started < 2
    assert "Startsperre nach 0 s nicht frei – starte trotzdem" in caplog.text
    c._release_start(False)
    assert lock.locked()  # nicht gehalten -> nicht freigegeben
    c._release_start(True)
    assert not lock.locked()
    assert Collector(quick)._acquire_start() is False  # ohne Sperre (1 Strang): nichts zu holen
