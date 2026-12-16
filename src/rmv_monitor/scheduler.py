"""Messschleife: im Takt messen, nur in der Betriebszeit, danach Alarmregeln prüfen."""

from __future__ import annotations

import logging
import signal
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from rmv_monitor import alerts, config, db, settings, teams
from rmv_monitor import stops as stops_mod
from rmv_monitor.collector import Collector
from rmv_monitor.config import Config, Schedule, Stop
from rmv_monitor.mailer import send_mail

log = logging.getLogger(__name__)


def in_operating_hours(schedule: Schedule, now: datetime) -> bool:
    if now.isoweekday() not in schedule.weekdays:
        return False
    t = now.time()
    if schedule.start <= schedule.end:
        return schedule.start <= t <= schedule.end
    return t >= schedule.start or t <= schedule.end  # über Mitternacht, z. B. 04:30–01:00


def next_tick(now: datetime, interval_min: int) -> datetime:
    """Nächster Zeitpunkt auf dem Raster (z. B. :00, :10, :20 …) nach `now`."""
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    elapsed = (now - midnight).total_seconds()
    step = interval_min * 60
    return midnight + timedelta(seconds=(int(elapsed // step) + 1) * step)


def run_cycle(
    cfg: Config,
    db_file: Path,
    stops: tuple[Stop, ...] | None = None,
    debug_dir: Path | None = None,
    save: bool = True,
    stop_event: threading.Event | None = None,
    collector_factory: Callable[..., AbstractContextManager[Any]] = Collector,
) -> list[db.RunResult]:
    results: list[db.RunResult] = []
    started = time.monotonic()
    with collector_factory(cfg, debug_dir=debug_dir) as collector:
        for i, stop in enumerate(stops or cfg.stops):
            if stop_event and stop_event.is_set():
                break
            if i and cfg.schedule.pause_between_stops_s:
                if stop_event:
                    stop_event.wait(cfg.schedule.pause_between_stops_s)
                else:
                    threading.Event().wait(cfg.schedule.pause_between_stops_s)
            results.append(collector.collect(stop))
    if save:
        with db.opened(db_file) as conn:
            now = datetime.now(cfg.tz)
            for stop, r in zip(stops or cfg.stops, results, strict=False):
                kept = stops_mod.record_result(conn, stop, r, now)
                if kept is not None:
                    db.save_run(conn, kept)
    elapsed = time.monotonic() - started
    limit = cfg.alerts.slow_cycle_share * cfg.schedule.interval_min * 60
    if limit > 0 and elapsed > limit:
        log.warning(
            "Messrunde dauerte %.0f s, Takt %d min – Takt verlängern oder Haltestellen reduzieren",
            elapsed,
            cfg.schedule.interval_min,
        )
    ok = sum(r.ok for r in results)
    log.info(
        "Messung: %d/%d Haltestellen ok, %d Abfahrten",
        ok,
        len(results),
        sum(len(r.departures) for r in results),
    )
    return results


def effective_config(cfg: Config, db_file: Path, sync: bool = True) -> tuple[Config, tuple[Stop, ...]]:
    """Konfiguration mit Haltestellen und Einstellungen aus der Datenbank + Messauftrag (auch noch
    einzurichtende Haltestellen).

    sync=False liest nur (ohne Datenbank gilt die Datei) – für Prüfungen, die nichts schreiben dürfen.
    """
    if not sync and not db_file.exists():
        return cfg, cfg.stops
    with db.opened(db_file, readonly=not sync) as conn:
        eff, pending = stops_mod.effective(conn, settings.apply(conn, cfg), sync=sync)
    return eff, eff.stops + tuple(stops_mod.as_stop(e) for e in pending)


def measure(
    cfg: Config,
    db_file: Path,
    debug_dir: Path | None = None,
    save: bool = True,
    stop_event: threading.Event | None = None,
    collector_factory: Callable[..., AbstractContextManager[Any]] = Collector,
) -> list[db.RunResult]:
    """Alle aktiven Haltestellen (Datenbank + Datei) messen; neue bekommen dabei ihre HAFAS-ID."""
    eff, todo = effective_config(cfg, db_file, sync=save)
    if not todo:
        log.info("Keine aktive Haltestelle – im Dashboard eine Haltestelle hinzufügen")
        return []
    return run_cycle(
        eff,
        db_file,
        stops=todo,
        debug_dir=debug_dir,
        save=save,
        stop_event=stop_event,
        collector_factory=collector_factory,
    )


def check_alerts(cfg: Config, db_file: Path, now: datetime) -> alerts.Notification:
    with db.opened(db_file) as conn:
        mail_cfg = settings.mail_config(conn, config.mail_config())  # Empfänger aus dem Dashboard
        send = (lambda s, b: send_mail(mail_cfg, s, b)) if mail_cfg.configured else None
        url = config.teams_url()
        to_teams = (lambda s, b: teams.send_teams(url, s, b)) if url else None
        return alerts.run_alerts(conn, cfg, now, send, teams=to_teams)


def mail_config_for(db_file: Path) -> config.MailConfig:
    """Mail-Zugang aus monitor.env mit den Empfängern aus dem Dashboard (nur lesend)."""
    base = config.mail_config()
    if not db_file.exists():
        return base
    try:
        with db.opened(db_file, readonly=True) as conn:
            return settings.mail_config(conn, base)
    except sqlite3.Error:
        log.exception("Empfänger aus der Datenbank nicht lesbar, nutze MAIL_TO")
        return base


def run_forever(stop_event: threading.Event | None = None) -> None:
    stop_event = stop_event or threading.Event()

    def _stop(signum: int, _frame: object) -> None:
        log.info("Signal %d empfangen, beende nach der laufenden Messung", signum)
        stop_event.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    log.info("Messschleife gestartet")
    while not stop_event.is_set():
        try:
            file_cfg = config.load_config()  # bei jedem Takt neu lesen: Änderungen ohne Neustart
        except config.ConfigError:
            log.exception("Konfiguration fehlerhaft, neuer Versuch in 60 s")
            stop_event.wait(60)
            continue
        try:  # Takt und Betriebszeit können im Dashboard geändert sein
            cfg, _ = effective_config(file_cfg, config.db_path())
        except Exception:
            log.exception("Einstellungen aus der Datenbank nicht lesbar, es gilt die Datei")
            cfg = file_cfg
        now = datetime.now(cfg.tz)
        if in_operating_hours(cfg.schedule, now):
            try:
                measure(file_cfg, config.db_path(), stop_event=stop_event)
                eff, _ = effective_config(file_cfg, config.db_path())
                check_alerts(eff, config.db_path(), datetime.now(cfg.tz))
            except Exception:
                log.exception("Messung fehlgeschlagen")
        else:
            log.debug("Außerhalb der Betriebszeit")
        wait_s = (
            next_tick(datetime.now(cfg.tz), cfg.schedule.interval_min) - datetime.now(cfg.tz)
        ).total_seconds()
        stop_event.wait(max(wait_s, 1))
    log.info("Messschleife beendet")
