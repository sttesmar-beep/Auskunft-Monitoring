"""Messschleife: im Takt messen, nur in der Betriebszeit, danach Alarmregeln prüfen; nachts alte Messdaten
löschen (schedule.keep_days)."""

from __future__ import annotations

import logging
import signal
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from rmv_monitor import alerts, config, db, direct, metrics, settings, teams
from rmv_monitor import stops as stops_mod
from rmv_monitor.collector import BoardRequest, Collector
from rmv_monitor.config import Config, Schedule, Stop
from rmv_monitor.mailer import send_mail
from rmv_monitor.probe import Sender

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


def _wait(seconds: float, stop_event: threading.Event | None) -> None:
    (stop_event or threading.Event()).wait(seconds)


def _browser_round(
    cfg: Config,
    todo: tuple[Stop, ...],
    debug_dir: Path | None,
    stop_event: threading.Event | None,
    collector_factory: Callable[..., AbstractContextManager[Any]],
    keep_request: bool = False,
) -> tuple[list[db.RunResult | None], dict[str, BoardRequest]]:
    """Haltestellen im Browser messen. Bei `schedule.parallel` > 1 messen so viele Stränge gleichzeitig,
    jeder mit eigenem Browser; eine gemeinsame Startsperre sorgt dafür, dass immer nur einer startet/lädt
    (versetzt).
    keep_request: StationBoard-Anfrage der Web-App je Haltestelle aufheben (Vorlage für die Direktabfrage)."""
    lanes = max(1, min(cfg.schedule.parallel, len(todo)))
    measured: list[db.RunResult | None] = [None] * len(todo)
    requests: dict[str, BoardRequest] = {}
    queue = iter(range(len(todo)))
    queue_lock = threading.Lock()
    extra: dict[str, Any] = {"start_lock": threading.Lock()} if lanes > 1 else {}
    if keep_request:
        extra["keep_request"] = True

    def lane() -> None:
        with collector_factory(cfg, debug_dir=debug_dir, **extra) as collector:
            first = True
            while not (stop_event and stop_event.is_set()):
                with queue_lock:
                    i = next(queue, None)
                if i is None:
                    return
                if not first and cfg.schedule.pause_between_stops_s:
                    _wait(cfg.schedule.pause_between_stops_s, stop_event)
                first = False
                measured[i] = collector.collect(todo[i])
                req = getattr(collector, "last_request", None) if keep_request else None
                if req is not None and todo[i].id:
                    with queue_lock:
                        requests[todo[i].id] = req

    if not todo:
        return measured, requests
    if lanes == 1:
        lane()
    else:
        errors: list[BaseException] = []

        def guarded() -> None:
            try:
                lane()
            except BaseException as exc:  # Browser startet nicht: der andere Strang übernimmt den Rest
                log.warning("Messstrang ausgefallen: %s", exc)
                errors.append(exc)

        threads = [threading.Thread(target=guarded, name=f"messung-{n + 1}") for n in range(lanes)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        if len(errors) == lanes:
            raise errors[0]
    return measured, requests


def browser_sample(stops: tuple[Stop, ...], n: int, now: datetime, interval_min: int) -> set[str]:
    """Haltestellen (HAFAS-IDs) für die Browser-Stichprobe: reihum, je Takt die nächsten n (nach ID sortiert),
    damit jede Haltestelle regelmäßig auch im Browser gemessen wird."""
    ids = sorted({s.id for s in stops if s.id})
    if len(ids) <= n:
        return set(ids)
    k = int(now.timestamp() // (max(interval_min, 1) * 60))
    start = (k * n) % len(ids)
    return {ids[(start + j) % len(ids)] for j in range(n)}


class _TemplateCache:
    """Letzte geprüfte Vorlage (nur im Speicher, nie gespeichert: enthält die Kennung der Web-App). Gilt bis
    TEMPLATE_MAX_AGE weiter, wenn die Stichprobe im Browser keine Tafel liefert (Web-App gestört)."""

    def __init__(self) -> None:
        self.template: direct.Template | None = None
        self.ts: datetime | None = None

    def put(self, t: direct.Template, now: datetime) -> None:
        self.template, self.ts = t, now

    def get(self, now: datetime) -> direct.Template | None:
        if self.template is None or self.ts is None or now - self.ts > TEMPLATE_MAX_AGE:
            return None
        return self.template

    def clear(self) -> None:
        self.template, self.ts = None, None


TEMPLATE_MAX_AGE = timedelta(hours=24)
MAX_DIRECT_FAILS = 3  # so viele direkte Abfragen in Folge ohne Tafel -> Rest der Runde im Browser
TEMPLATES = _TemplateCache()


def _mixed_round(
    cfg: Config,
    todo: tuple[Stop, ...],
    debug_dir: Path | None,
    stop_event: threading.Event | None,
    collector_factory: Callable[..., AbstractContextManager[Any]],
    sender: Sender | None,
    now: datetime,
) -> tuple[list[db.RunResult | None], db.Cycle]:
    """Mischbetrieb: Stichprobe (und neue Haltestellen) im Browser, Vorlage prüfen, übrige direkt; was direkt
    nicht klappt, im Browser nachmessen."""
    sample_ids = browser_sample(todo, cfg.schedule.browser_sample, now, cfg.schedule.interval_min)
    first = [i for i, s in enumerate(todo) if s.id in sample_ids or not s.id]
    rest = [i for i, s in enumerate(todo) if s.id and s.id not in sample_ids]
    measured: list[db.RunResult | None] = [None] * len(todo)
    got, requests = _browser_round(
        cfg, tuple(todo[i] for i in first), debug_dir, stop_event, collector_factory, keep_request=True
    )
    for i, r in zip(first, got, strict=True):
        measured[i] = r
    sample = [i for i in first if todo[i].id in sample_ids]
    sample_ok = sum(1 for i in sample if (r := measured[i]) is not None and r.ok)
    checked = [
        i
        for i in sample
        if (r := measured[i]) is not None and r.ok and r.source == "net" and todo[i].id in requests
    ]
    note: str | None = None
    template = next(
        (t for i in checked if (t := direct.template_from(requests[todo[i].id], todo[i].id)) is not None),
        None,
    )
    client: direct.DirectClient | None = None
    if not rest:
        pass  # alle Haltestellen in der Stichprobe: nichts direkt abzufragen
    elif template is not None:
        client = direct.DirectClient(template, cfg.tz, send=sender)
        for k, i in enumerate(checked):  # selbst gebaute Anfrage = Tafel aus dem Browser?
            if k and cfg.schedule.pause_between_stops_s:
                _wait(cfg.schedule.pause_between_stops_s, stop_event)
            r = measured[i]
            assert r is not None
            reason = client.check(todo[i], r.departures)
            if reason:
                note = f"Prüfung der Vorlage: {reason}"
                client = None
                break
        if client is not None:
            TEMPLATES.put(template, now)
    else:
        cached = TEMPLATES.get(now)
        if cached is not None:
            log.warning("Stichprobe im Browser ohne Datenabruf – nutze die geprüfte Vorlage von früher")
            client = direct.DirectClient(cached, cfg.tz, send=sender)
        else:
            note = "keine Vorlage: Stichprobe im Browser ohne Datenabruf"
    retry: list[int] = []
    direct_n = direct_ok = 0
    if client is None:
        retry = rest
    else:
        fails = 0
        for k, i in enumerate(rest):
            if stop_event and stop_event.is_set():
                break
            if k and cfg.schedule.pause_between_stops_s:
                _wait(cfg.schedule.pause_between_stops_s, stop_event)
            direct_n += 1
            try:
                measured[i] = client.collect(todo[i])
            except direct.DirectError as exc:
                fails += 1
                retry.append(i)
                log.warning("%s (%s): Direktabfrage ohne Tafel: %s", todo[i].name, todo[i].id, exc)
                if fails >= MAX_DIRECT_FAILS:
                    note = f"{fails} direkte Abfragen in Folge ohne Tafel, zuletzt {todo[i].name}: {exc}"
                    retry += rest[k + 1 :]
                    break
                continue
            fails = 0
            direct_ok += 1
    if note:
        log.warning("Direktabfrage nicht möglich, %d Haltestellen im Browser: %s", len(retry), note)
    elif retry:
        log.info("%d Haltestellen direkt ohne Tafel, im Browser nachgemessen", len(retry))
    if retry and not (stop_event and stop_event.is_set()):
        again, _ = _browser_round(
            cfg, tuple(todo[i] for i in retry), debug_dir, stop_event, collector_factory
        )
        for i, r in zip(retry, again, strict=True):
            measured[i] = r
    cycle = db.Cycle(
        now,
        "fallback" if note else "mixed",
        sample_n=len(sample),
        sample_ok=sample_ok,
        direct_n=direct_n,
        direct_ok=direct_ok,
        browser_n=len(first) + len(retry),
        note=note,
    )
    return measured, cycle


def run_cycle(
    cfg: Config,
    db_file: Path,
    stops: tuple[Stop, ...] | None = None,
    debug_dir: Path | None = None,
    save: bool = True,
    stop_event: threading.Event | None = None,
    collector_factory: Callable[..., AbstractContextManager[Any]] = Collector,
    sender: Sender | None = None,
) -> list[db.RunResult]:
    """Eine Messrunde: im Mischbetrieb (schedule.direct_query) Stichprobe im Browser, übrige direkt,
    sonst alle im Browser (siehe _browser_round)."""
    todo = stops or cfg.stops
    started = time.monotonic()
    now = datetime.now(cfg.tz)
    lanes = max(1, min(cfg.schedule.parallel, len(todo)))
    if cfg.schedule.direct_query and any(s.id for s in todo):
        measured, cycle = _mixed_round(cfg, todo, debug_dir, stop_event, collector_factory, sender, now)
    else:
        measured, _ = _browser_round(cfg, todo, debug_dir, stop_event, collector_factory)
        cycle = db.Cycle(now, "browser", browser_n=len(todo))
    pairs = [(stop, r) for stop, r in zip(todo, measured, strict=True) if r is not None]
    results = [r for _, r in pairs]
    measured_s = time.monotonic() - started
    if save:
        with db.opened(db_file) as conn:
            now = datetime.now(cfg.tz)
            for stop, r in pairs:
                kept = stops_mod.record_result(conn, stop, r, now)
                if kept is not None:
                    db.save_run(conn, kept)
            db.save_cycle(conn, replace(cycle, duration_s=measured_s))
    elapsed = time.monotonic() - started
    limit = cfg.alerts.slow_cycle_share * cfg.schedule.interval_min * 60
    if limit > 0 and elapsed > limit:
        log.warning(
            "Messrunde dauerte %.0f s, Takt %d min – Takt verlängern oder Haltestellen reduzieren",
            elapsed,
            cfg.schedule.interval_min,
        )
    ok = sum(r.ok for r in results)
    mode = (
        f", {cycle.sample_n} im Browser (Stichprobe), {cycle.direct_ok}/{cycle.direct_n} direkt"
        if cycle.mode == "mixed"
        else f", Rückfall: {cycle.browser_n} im Browser"
        if cycle.mode == "fallback"
        else ""
    )
    log.info(
        "Messung: %d/%d Haltestellen ok, %d Abfahrten, %.0f s%s%s",
        ok,
        len(results),
        sum(len(r.departures) for r in results),
        elapsed,
        f" ({lanes} gleichzeitig)" if lanes > 1 else "",
        mode,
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


PURGE_HOUR = 3  # alte Messdaten ab 3 Uhr löschen, einmal je Tag


def purge_due(last: date | None, now: datetime) -> bool:
    return now.hour >= PURGE_HOUR and last != now.date()


def summarize_days(cfg: config.Config, db_file: Path, now: datetime) -> int:
    """Tageswerte für alle abgeschlossenen Tage ohne Werte schreiben (vor dem Löschen, damit der Verlauf
    bleibt); liefert die Zahl der Tage. Beim ersten Lauf werden alle vorhandenen Tage nachgetragen."""
    if not db_file.exists():
        return 0
    with db.opened(db_file) as conn:
        days = metrics.days_to_summarize(conn, now.astimezone(cfg.tz).date(), cfg.tz)
        for day in days:
            metrics.summarize_day(conn, day, cfg.tz, cfg.metrics.horizon_min)
    if days:
        log.info("Tageswerte gespeichert: %d Tage (%s bis %s)", len(days), days[0], days[-1])
    return len(days)


def purge_old_data(schedule: Schedule, db_file: Path, now: datetime) -> tuple[int, int]:
    """Messungen und Abfahrten älter als `keep_days` löschen (0 = nie); liefert (Messungen, Abfahrten)."""
    if schedule.keep_days <= 0 or not db_file.exists():
        return 0, 0
    before = now - timedelta(days=schedule.keep_days)
    with db.opened(db_file) as conn:
        runs, deps = db.purge_before(conn, before)
    if runs or deps:
        log.info(
            "Alte Messdaten gelöscht (vor %s, %d Tage): %d Messungen, %d Abfahrten",
            before.strftime("%d.%m.%Y"),
            schedule.keep_days,
            runs,
            deps,
        )
    return runs, deps


def nightly(cfg: config.Config, db_file: Path, now: datetime) -> None:
    """Einmal je Nacht: erst Tageswerte speichern, dann alte Messdaten löschen (Fehler je Schritt
    getrennt)."""
    try:
        summarize_days(cfg, db_file, now)
    except Exception:
        log.exception("Tageswerte nicht gespeichert")
    try:
        purge_old_data(cfg.schedule, db_file, now)
    except Exception:
        log.exception("Alte Messdaten nicht gelöscht")


def run_forever(stop_event: threading.Event | None = None) -> None:
    stop_event = stop_event or threading.Event()

    def _stop(signum: int, _frame: object) -> None:
        log.info("Signal %d empfangen, beende nach der laufenden Messung", signum)
        stop_event.set()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    log.info("Messschleife gestartet")
    last_purge: date | None = None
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
        now = datetime.now(cfg.tz)
        if purge_due(last_purge, now):
            last_purge = now.date()  # auch bei Fehler erst morgen wieder (kein Dauerversuch)
            nightly(cfg, config.db_path(), now)
        wait_s = (
            next_tick(datetime.now(cfg.tz), cfg.schedule.interval_min) - datetime.now(cfg.tz)
        ).total_seconds()
        stop_event.wait(max(wait_s, 1))
    log.info("Messschleife beendet")
