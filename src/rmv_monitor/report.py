"""Täglicher Lagebericht per Mail: Messungen, Quote, Haltestellen, aktive Alarme (letzte 24 Stunden).

Der Text entsteht hier aus denselben Kennzahlen wie Dashboard und Alarme (metrics.py). Versendet wird er
vom Wächter auf dem Server (tools/waechter.py), der Sicherung, Speicher und Container ergänzt – bleibt der
Bericht aus, stimmt etwas mit dem Server oder dem Mailversand nicht.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from datetime import datetime, timedelta

from rmv_monitor import alerts, db, metrics
from rmv_monitor.config import Config, Schedule

FAILED_SHARE = 0.10  # ab diesem Anteil fehlgeschlagener Messungen ein Punkt „zu prüfen“


def coverage_warning(n_active: int) -> str | None:
    """Hinweis, wenn zu wenige Haltestellen aktiv sind (Dashboard und Lagebericht)."""
    if n_active == 0:
        return "Keine aktive Haltestelle – es wird nichts gemessen."
    if n_active == 1:
        return (
            "Nur 1 aktive Haltestelle: der Alarm „Keine Echtzeit an allen Haltestellen“ braucht mindestens 2 "
            "– eine zweite Haltestelle anlegen."
        )
    return None


def _had_operating_hours(schedule: Schedule, since: datetime, until: datetime) -> bool:
    from rmv_monitor.scheduler import in_operating_hours

    t = since
    while t <= until:
        if in_operating_hours(schedule, t):
            return True
        t += timedelta(minutes=10)
    return False


def _pct(q: float | None) -> str:
    return "–" if q is None else f"{q * 100:.0f} %"


def build_report(
    conn: sqlite3.Connection | None,
    cfg: Config,
    n_active: int,
    now: datetime,
    problems: list[str],
    notes: list[str],
) -> tuple[str, str]:
    """Betreff und Text. `problems`/`notes` ergänzt der Wächter (Sicherung, Speicher, Container)."""
    tz = cfg.tz
    since = now - timedelta(days=1)
    todo = list(problems)
    facts: list[str] = []
    cover = coverage_warning(n_active)
    if cover:
        todo.append(cover)
    if conn is None:
        todo.append("Datenbank fehlt – noch nie gemessen?")
    else:
        runs = metrics.recent_runs(conn, since)
        failed = sum(not r.ok for r in runs)
        last = db.last_run_ts(conn)
        if not runs and _had_operating_hours(cfg.schedule, since, now):
            todo.append("keine Messung in den letzten 24 Stunden – läuft der Collector?")
        if runs and failed / len(runs) >= FAILED_SHARE:
            todo.append(f"{failed} von {len(runs)} Messungen fehlgeschlagen")
        for a in alerts.active_alerts(conn):
            since_txt = db.from_db_ts(a["first_ts"]).astimezone(tz).strftime("%d.%m. %H:%M")
            todo.append(
                f"Alarm [{alerts.KIND_LABELS.get(a['kind'], a['kind'])}] {a['subject']} (seit {since_txt})"
            )

        sources = Counter(r.source for r in runs if r.ok)
        total = metrics.overall(metrics.trip_states(conn, since, now, cfg.metrics.horizon_min))
        facts += [
            f"Messungen (24 h): {len(runs)}, davon {failed} fehlgeschlagen",
            f"Letzte Messung: {last.astimezone(tz):%d.%m. %H:%M}" if last else "Letzte Messung: –",
            f"Datenquelle: {sources['net']} × Datenabruf im Browser, {sources['direct']} × direkt, "
            f"{sum(n for src, n in sources.items() if src not in metrics.NET_SOURCES)} × Ersatzweg (Seite)",
            f"Echtzeitquote (24 h): {_pct(total.quote)} ({total.eligible} Fahrten)",
            "",
            "Haltestellen (letzte Messung):",
        ]
        by_stop = metrics.stop_runs(conn, since)
        for stop in cfg.stops:
            rs = by_stop.get(stop.id, [])
            label = metrics.STATUS_LABELS[metrics.stop_status(rs[-1] if rs else None)]
            n_failed, n_rt = sum(not r.ok for r in rs), sum(1 for r in rs if r.with_rt)
            facts.append(
                f"  - {label} – {stop.name}: {len(rs)} Messungen, "
                f"{n_failed} fehlgeschlagen, {n_rt} mit Prognose"
            )
        if not cfg.stops:
            facts.append("  (keine eingerichtete Haltestelle)")
        facts += ["", "Aktive Alarme: " + ("keine" if not alerts.active_alerts(conn) else "siehe oben")]

    head = ["Zu prüfen:", *[f"  - {t}" for t in todo]] if todo else ["Alles in Ordnung."]
    lines = [f"Lagebericht RMV-Monitor, {now.astimezone(tz):%d.%m.%Y %H:%M} (letzte 24 Stunden)", ""]
    lines += [*head, "", *facts]
    if notes:
        lines += ["", "Server:", *[f"  - {n}" for n in notes]]
    lines += ["", "Details im Dashboard."]
    state = (
        "alles in Ordnung" if not todo else f"{len(todo)} {'Punkt' if len(todo) == 1 else 'Punkte'} prüfen"
    )
    return f"[RMV-Monitor] Lagebericht {now.astimezone(tz):%d.%m.}: {state}", "\n".join(lines)
