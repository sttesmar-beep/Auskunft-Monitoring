"""Kommandozeile: rmv-monitor <befehl>."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from rmv_monitor import alerts, config, db, metrics
from rmv_monitor.config import Stop
from rmv_monitor.hafas import parse_payloads
from rmv_monitor.logging_setup import setup_logging
from rmv_monitor.mailer import send_mail

log = logging.getLogger("rmv_monitor")


def _stops(cfg: config.Config, ids: list[str] | None) -> tuple[Stop, ...]:
    if not ids:
        return cfg.stops
    return tuple(Stop(i, cfg.stop_name(i)) for i in ids)


def cmd_run(_args: argparse.Namespace) -> int:
    from rmv_monitor.scheduler import run_forever

    run_forever()
    return 0


def cmd_collect(args: argparse.Namespace) -> int:
    from rmv_monitor.scheduler import effective_config, measure, run_cycle

    cfg = config.load_config()
    debug_dir = config.debug_dir() if args.debug else None
    if args.stops:
        eff, _ = effective_config(cfg, config.db_path(), sync=False)
        results = run_cycle(
            eff, config.db_path(), stops=_stops(eff, args.stops), debug_dir=debug_dir, save=not args.no_db
        )
    else:
        results = measure(cfg, config.db_path(), debug_dir=debug_dir, save=not args.no_db)
    for r in results:
        with_rt = sum(1 for d in r.departures if d.realtime and not d.cancelled)
        cancelled = sum(1 for d in r.departures if d.cancelled)
        log.info(
            "%s: ok=%s Quelle=%s Abfahrten=%d mit Echtzeit=%d Ausfälle=%d%s",
            r.stop_id,
            r.ok,
            r.source,
            len(r.departures),
            with_rt,
            cancelled,
            f" Fehler={r.error}" if r.error else "",
        )
        if args.verbose:
            for d in r.departures:
                log.info(
                    "  %s %s %-12s %-30s ab %-28s %s%s",
                    d.planned.strftime("%H:%M"),
                    d.realtime.strftime("%H:%M") if d.realtime else "  –  ",
                    d.line,
                    d.direction[:30],
                    d.from_stop[:28],
                    d.operator,
                    " AUSFALL" if d.cancelled else "",
                )
    return 0 if results and all(r.ok for r in results) else 1


def cmd_parse_debug(args: argparse.Namespace) -> int:
    cfg = config.load_config()
    payloads = json.loads(Path(args.file).read_text(encoding="utf-8"))
    deps = parse_payloads(payloads if isinstance(payloads, list) else [payloads], args.stop, cfg.tz)
    for d in deps:
        log.info(
            "%s %s %s | %s | ab %s | %s | %s",
            d.planned.strftime("%d.%m. %H:%M"),
            d.realtime.strftime("%H:%M") if d.realtime else "–",
            d.line,
            d.direction,
            d.from_stop,
            d.operator,
            "AUSFALL" if d.cancelled else "",
        )
    log.info("%d Abfahrten erkannt", len(deps))
    return 0 if deps else 1


def cmd_alerts(args: argparse.Namespace) -> int:
    from rmv_monitor.scheduler import effective_config

    cfg, _ = effective_config(config.load_config(), config.db_path(), sync=False)
    now = datetime.now(cfg.tz)
    if args.dry_run:
        with db.opened(config.db_path(), readonly=True) as conn:
            for f in alerts.evaluate(conn, cfg, now):
                log.info("[%s] %s: %s", alerts.KIND_LABELS.get(f.kind, f.kind), f.subject, f.detail)
        return 0
    from rmv_monitor.scheduler import check_alerts

    check_alerts(cfg, config.db_path(), now)
    return 0


def cmd_health(args: argparse.Namespace) -> int:
    from rmv_monitor.scheduler import effective_config, in_operating_hours

    path = config.db_path()
    cfg, _ = effective_config(config.load_config(), path, sync=False)  # Takt ggf. aus dem Dashboard
    now = datetime.now(cfg.tz)
    if not in_operating_hours(cfg.schedule, now - timedelta(minutes=cfg.schedule.interval_min * 3)):
        return 0
    if not path.exists():
        log.error("Datenbank fehlt: %s", path)
        return 1
    with db.opened(path, readonly=True) as conn:
        last = db.last_run_ts(conn)
    max_age = timedelta(minutes=args.max_age_min or cfg.schedule.interval_min * 3 + 5)
    if last is None or now - last > max_age:
        log.error("Letzte Messung zu alt: %s", last)
        return 1
    return 0


def cmd_backup(args: argparse.Namespace) -> int:
    target = Path(args.target)
    with db.opened(config.db_path(), readonly=True) as conn:
        db.backup(conn, target)
    with db.opened(target, readonly=True) as check:
        n = check.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
        integrity = check.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        log.error("Sicherung %s fehlerhaft: %s", target, integrity)
        return 1
    log.info("Sicherung geschrieben: %s (%d Messungen)", target, n)
    return 0


def cmd_selfcheck(args: argparse.Namespace) -> int:
    """Prüfung nach einem Update: Konfiguration, Datenbank, Kennzahlen, optional Live-Abruf."""
    from rmv_monitor.scheduler import effective_config

    path = Path(args.db) if args.db else config.db_path()
    cfg, todo = effective_config(config.load_config(), path, sync=False)  # nur lesen
    log.info(
        "Konfiguration ok: %d Haltestellen (%d eingerichtet), Takt %d min",
        len(todo),
        len(cfg.stops),
        cfg.schedule.interval_min,
    )
    if path.exists():
        with db.opened(path, readonly=True) as conn:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            if integrity != "ok":
                log.error("Datenbank beschädigt: %s", integrity)
                return 1
            now = datetime.now(cfg.tz)
            states = metrics.trip_states(conn, now - timedelta(days=1), now, cfg.metrics.horizon_min)
            total = metrics.overall(states)
            last = db.last_run_ts(conn)
            log.info(
                "Datenbank ok: letzte Messung %s, Quote 24 h %s (%d Fahrten)",
                f"{last.astimezone(cfg.tz):%d.%m.%Y %H:%M}" if last else "–",
                "–" if total.quote is None else f"{total.quote:.1%}",
                total.eligible,
            )
    else:
        log.info("Noch keine Datenbank (%s) – wird beim ersten Lauf angelegt", path)
    if args.live:
        from rmv_monitor.scheduler import run_cycle

        if not cfg.stops:
            log.warning("Keine eingerichtete Haltestelle – Live-Abruf übersprungen")
            return 0
        results = run_cycle(cfg, path, stops=cfg.stops[:1], save=False)
        if not results or not results[0].ok:
            log.error("Live-Abruf fehlgeschlagen: %s", results[0].error if results else "?")
            return 1
    return 0


def cmd_check_config(_args: argparse.Namespace) -> int:
    from rmv_monitor.scheduler import effective_config

    _, todo = effective_config(config.load_config(), config.db_path(), sync=False)
    for s in todo:
        log.info("Haltestelle %s: %s", s.id or "(wird eingerichtet)", s.name)
    if not todo:
        log.warning("Keine aktive Haltestelle – im Dashboard eine hinzufügen")
    from rmv_monitor.scheduler import mail_config_for

    m = mail_config_for(config.db_path())
    log.info("Mail: %s", f"an {len(m.recipients)} Empfänger" if m.configured else "nicht eingerichtet")
    return 0


def probe_stop(cfg: config.Config, wanted: str | None) -> Stop | None:
    """Haltestelle für die Direktprobe: HAFAS-ID oder Name (ohne Groß/Klein), sonst die erste mit ID."""
    with_id = [s for s in cfg.stops if s.id]
    if not wanted:
        return with_id[0] if with_id else None
    key = wanted.strip().casefold()
    return next((s for s in with_id if s.id == wanted.strip() or s.name.casefold() == key), None)


def cmd_direktprobe(args: argparse.Namespace, collector_factory: Any = None) -> int:
    """Machbarkeitsprobe: StationBoard-Anfrage der Web-App einmal direkt wiederholen und vergleichen
    (nichts wird gespeichert, genau eine direkte Anfrage)."""
    from rmv_monitor import probe
    from rmv_monitor.collector import Collector
    from rmv_monitor.scheduler import effective_config

    cfg, _ = effective_config(config.load_config(), config.db_path(), sync=False)
    stop = probe_stop(cfg, args.haltestelle)
    if stop is None:
        log.error(
            "Direktprobe: keine passende Haltestelle mit HAFAS-ID (%s)", args.haltestelle or "keine aktiv"
        )
        return 2
    log.info("Direktprobe mit %s (%s): erst im Browser, dann einmal direkt", stop.name, stop.id)
    try:
        with (collector_factory or Collector)(cfg, keep_request=True) as c:
            result = c.collect(stop)
            req = c.last_request
    except Exception as exc:  # z. B. Browser startet nicht: klare Meldung statt Traceback
        first = (str(exc).strip().splitlines() or [type(exc).__name__])[0]
        log.error("Direktprobe: Browser nicht gestartet (%s: %s)", type(exc).__name__, first[:200])
        return 1
    if req is None:
        log.error(
            "Direktprobe: Browser lieferte keine StationBoard-Anfrage (ok=%s, Quelle %s, %s) – "
            "nichts verglichen",
            result.ok,
            result.source,
            result.error or "ohne Fehler",
        )
        return 1
    res = probe.run_probe(req, stop.id, cfg.tz)
    for line in res.lines:
        log.info("Direktprobe: %s", line)
    (log.info if res.ok else log.warning)("Direktprobe: Ergebnis: %s", res.verdict)
    return 0 if res.ok else 1


def cmd_test_mail(_args: argparse.Namespace) -> int:
    from rmv_monitor.scheduler import mail_config_for

    send_mail(
        mail_config_for(config.db_path()),
        "[RMV-Monitor] Testmail",
        "Diese Testmail bestätigt, dass der Mailversand des RMV-Monitors funktioniert.",
    )
    return 0


def cmd_notify(args: argparse.Namespace) -> int:
    """Betriebsmeldung (z. B. fehlgeschlagene Sicherung) per Mail; ohne Mail-Einrichtung nur Protokoll."""
    from rmv_monitor import teams
    from rmv_monitor.scheduler import mail_config_for

    m = mail_config_for(config.db_path())
    url = config.teams_url()
    subject = f"[RMV-Monitor] {args.subject}"
    if not (m.configured or url):
        log.warning("Mail nicht eingerichtet – Meldung nur im Protokoll: %s\n%s", args.subject, args.body)
        return 0
    ok = False
    for name, send in (
        ("Mail", (lambda: send_mail(m, subject, args.body)) if m.configured else None),
        ("Teams", (lambda: teams.send_teams(url, subject, args.body)) if url else None),
    ):
        if send is None:
            continue
        try:
            send()
            ok = True
        except Exception:
            log.exception("%s-Meldung nicht gesendet: %s", name, subject)
    return 0 if ok else 1


def cmd_test_teams(_args: argparse.Namespace) -> int:
    from rmv_monitor import teams

    url = config.teams_url()
    if not url:
        log.error("Teams nicht eingerichtet: TEAMS_WEBHOOK_URL in monitor.env eintragen")
        return 1
    teams.send_teams(
        url,
        "[RMV-Monitor] Testnachricht",
        "Diese Testnachricht bestätigt, dass Meldungen des RMV-Monitors in diesem Kanal ankommen.",
    )
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    """Lagebericht erzeugen (nur lesend). --json für den Wächter, der ihn versendet."""
    from rmv_monitor import report
    from rmv_monitor.scheduler import effective_config

    path = config.db_path()
    cfg, todo = effective_config(config.load_config(), path, sync=False)
    now = datetime.now(cfg.tz)
    problems, notes = list(args.problem or []), list(args.hinweis or [])
    if path.exists():
        with db.opened(path, readonly=True) as conn:
            subject, body = report.build_report(conn, cfg, len(todo), now, problems, notes)
    else:
        subject, body = report.build_report(None, cfg, len(todo), now, problems, notes)
    if args.json:
        sys.stdout.write(json.dumps({"subject": subject, "body": body}, ensure_ascii=False) + "\n")
    else:
        sys.stdout.write(f"{subject}\n\n{body}\n")
    return 0


def cmd_timetable(args: argparse.Namespace) -> int:
    """Soll-Fahrplan (GTFS) laden und auszählen: Grundgesamtheit der Abdeckungsquote (Seite „Abdeckung“)."""
    from rmv_monitor import gtfs

    cfg = config.load_config()
    now = datetime.now(cfg.tz)
    day = date.fromisoformat(args.stichtag) if args.stichtag else None
    path = config.db_path()
    if args.datei:
        feed, source, temp = Path(args.datei), Path(args.datei).name, False
    else:
        url = args.url or gtfs.DEFAULT_URL
        feed, source, temp = path.parent / "fahrplan.zip", url, True
        log.info("Fahrplan laden: %s", url)
        try:
            size = gtfs.download(url, feed)
        except gtfs.FeedError as exc:
            log.error("Fahrplan nicht übernommen: %s", exc)
            return 1
        log.info("Fahrplan geladen: %d MB", size // 1024**2)
    try:
        rows, info = gtfs.read_feed(feed, now.date(), day)
    except gtfs.FeedError as exc:
        log.error("Fahrplan nicht übernommen: %s", exc)
        return 1
    finally:
        if temp:
            feed.unlink(missing_ok=True)
    if not rows:
        log.error("Fahrplan nicht übernommen: keine Abfahrten im RMV-Gebiet am %s", info.day)
        return 1
    for w in info.warnings:
        log.warning("%s", w)
    with db.opened(path) as conn:
        gtfs.store(conn, rows, info, source, now)
    log.info(
        "Fahrplan übernommen: Stichtag %s, gültig %s bis %s, %d von %d Haltestellen im RMV-Gebiet "
        "(%d davon über Koordinaten), %d Abfahrten, %d Fahrplan-Betreiber, %d Linien",
        info.day.strftime("%d.%m.%Y"),
        info.valid_from.strftime("%d.%m.%Y") if info.valid_from else "?",
        info.valid_to.strftime("%d.%m.%Y") if info.valid_to else "?",
        info.stops_area,
        info.stops_total,
        info.stops_area_coord,
        info.departures,
        len({r.agency for r in rows}),
        len({(r.agency, r.line) for r in rows}),
    )
    return 0


def cmd_purge(args: argparse.Namespace) -> int:
    """Alte Messdaten löschen wie nachts im Collector; --probelauf zählt nur."""
    from rmv_monitor.scheduler import effective_config

    path = config.db_path()
    cfg, _ = effective_config(config.load_config(), path, sync=False)
    days = cfg.schedule.keep_days if args.tage is None else args.tage
    if days != 0 and not config.KEEP_DAYS_MIN <= days <= 3650:
        log.error("--tage: 0 (nichts löschen) oder %d bis 3650", config.KEEP_DAYS_MIN)
        return 2
    if days == 0 or not path.exists():
        log.info("Nichts zu löschen (Aufbewahrung unbegrenzt oder keine Datenbank)")
        return 0
    before = datetime.now(cfg.tz) - timedelta(days=days)
    if args.probelauf:
        with db.opened(path, readonly=True) as conn:
            runs, deps = db.count_before(conn, before)
        log.info(
            "Probelauf: vor %s (%d Tage) %d Messungen, %d Abfahrten", f"{before:%d.%m.%Y}", days, runs, deps
        )
        return 0
    with db.opened(path) as conn:
        runs, deps = db.purge_before(conn, before)
    log.info("Gelöscht: vor %s (%d Tage) %d Messungen, %d Abfahrten", f"{before:%d.%m.%Y}", days, runs, deps)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="rmv-monitor", description="RMV Echtzeit-Monitoring")
    p.add_argument("--log-level", default=None)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="Messschleife (Dienst)").set_defaults(func=cmd_run)

    c = sub.add_parser("collect", help="eine Messung jetzt")
    c.add_argument("--stops", nargs="+", help="HAFAS-IDs (Standard: alle aus der Konfiguration)")
    c.add_argument("--debug", action="store_true", help="Mitschnitt, Text, HTML, Screenshot speichern")
    c.add_argument("--no-db", action="store_true", help="nicht in die Datenbank schreiben")
    c.add_argument("-v", "--verbose", action="store_true", help="jede Abfahrt ausgeben")
    c.set_defaults(func=cmd_collect)

    dp = sub.add_parser(
        "direktprobe", help="Probe: Anfrage der Web-App einmal ohne Browser wiederholen und vergleichen"
    )
    dp.add_argument("--haltestelle", help="HAFAS-ID oder genauer Name (Standard: erste aktive)")
    dp.set_defaults(func=cmd_direktprobe)

    d = sub.add_parser("parse-debug", help="gespeicherte *_net.json auswerten")
    d.add_argument("file")
    d.add_argument("--stop", default="0")
    d.set_defaults(func=cmd_parse_debug)

    a = sub.add_parser("alerts", help="Alarmregeln prüfen und ggf. mailen")
    a.add_argument("--dry-run", action="store_true", help="nur anzeigen, nichts speichern oder senden")
    a.set_defaults(func=cmd_alerts)

    h = sub.add_parser("health", help="Gesundheitsprüfung für Docker")
    h.add_argument("--max-age-min", type=int, default=None)
    h.set_defaults(func=cmd_health)

    b = sub.add_parser("backup", help="konsistente Sicherung der Datenbank")
    b.add_argument("target")
    b.set_defaults(func=cmd_backup)

    s = sub.add_parser("selfcheck", help="Prüfung nach Update")
    s.add_argument("--db", default=None)
    s.add_argument("--live", action="store_true", help="zusätzlich eine Haltestelle live abrufen")
    s.set_defaults(func=cmd_selfcheck)

    sub.add_parser("check-config", help="Konfiguration prüfen").set_defaults(func=cmd_check_config)
    sub.add_parser("test-mail", help="Testmail senden").set_defaults(func=cmd_test_mail)
    sub.add_parser("test-teams", help="Testnachricht an Teams senden").set_defaults(func=cmd_test_teams)

    r = sub.add_parser("lagebericht", help="Lagebericht der letzten 24 Stunden ausgeben (nur lesend)")
    r.add_argument("--json", action="store_true", help="als JSON (subject, body) für den Wächter")
    r.add_argument("--problem", action="append", help="zusätzlicher Punkt „zu prüfen“ (mehrfach)")
    r.add_argument("--hinweis", action="append", help="zusätzliche Zeile unter „Server“ (mehrfach)")
    r.set_defaults(func=cmd_report)

    f = sub.add_parser("fahrplan", help="Soll-Fahrplan (GTFS) laden und für die Abdeckungsquote auszählen")
    f.add_argument("--url", default=None, help="https-Adresse der GTFS-Datei (Standard: DELFI über gtfs.de)")
    f.add_argument("--datei", default=None, help="vorhandene GTFS-Zip-Datei statt Download")
    f.add_argument("--stichtag", default=None, help="JJJJ-MM-TT (Standard: nächster Mittwoch)")
    f.set_defaults(func=cmd_timetable)

    pg = sub.add_parser("aufraeumen", help="alte Messdaten löschen (läuft auch nachts im Collector)")
    pg.add_argument("--tage", type=int, default=None, help="älter als … Tage (Standard: Einstellung, 30)")
    pg.add_argument("--probelauf", action="store_true", help="nur zählen, nichts löschen")
    pg.set_defaults(func=cmd_purge)

    n = sub.add_parser("notify", help="Betriebsmeldung per Mail senden")
    n.add_argument("subject")
    n.add_argument("body")
    n.set_defaults(func=cmd_notify)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    setup_logging(args.log_level)
    try:
        return int(args.func(args))
    except config.ConfigError as exc:
        log.error("%s", exc)
        return 2
