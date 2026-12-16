"""Alarmregeln (Startvorschlag aus dem Konzept) und Alarmzustand mit Mailversand.

Ein Alarm wird einmal gemeldet, nach `reminder_hours` erinnert und als „behoben“ gemeldet,
sobald die Regel nicht mehr zutrifft.
"""

from __future__ import annotations

import logging
import sqlite3
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from rmv_monitor import metrics
from rmv_monitor.config import Config
from rmv_monitor.db import from_db_ts, to_db_ts

log = logging.getLogger(__name__)

KIND_LABELS = {
    "collector": "Erfassung gestört",
    "no_rt_stop": "Keine Echtzeit an Haltestelle",
    "no_rt_all": "Keine Echtzeit an allen Haltestellen",
    "outage": "Ausfall Echtzeit",
    "low_quote": "Quote niedrig",
    "never_rt": "Nie Echtzeit (Anbindung fehlt?)",
    "always_on_time": "Prognose immer = Soll",
}


@dataclass(frozen=True)
class Finding:
    key: str
    kind: str
    subject: str
    detail: str


def _pct(q: float | None) -> str:
    return "–" if q is None else f"{q * 100:.0f} %".replace(".", ",")


def _no_rt_streak(usable: list[metrics.StopRun], now: datetime, minutes: int) -> list[metrics.StopRun]:
    """Aussagekräftige Messungen seit der letzten Prognose, wenn sie mindestens `minutes` zurückreichen.

    Leer, wenn es in diesem Zeitraum eine Prognose gab oder die letzte aussagekräftige Messung älter
    als `minutes` ist (dann gibt es keine Aussage, dafür meldet sich „Erfassung gestört“).
    """
    limit = now - timedelta(minutes=minutes)
    i = len(usable)
    while i > 0 and not usable[i - 1].with_rt:
        i -= 1
    streak = usable[i:]
    if not streak or streak[0].run_ts > limit or streak[-1].run_ts < limit:
        return []
    return streak


def evaluate(conn: sqlite3.Connection, cfg: Config, now: datetime) -> list[Finding]:
    a = cfg.alerts
    h = cfg.metrics.horizon_min
    findings: list[Finding] = []

    # Erfassung: letzte N Läufe einer Haltestelle alle fehlgeschlagen (z. B. 403/Timeout von rmv.de)
    runs = metrics.recent_runs(conn, now - timedelta(days=1))
    by_stop: dict[str, list[metrics.RunStatus]] = defaultdict(list)
    for r in runs:
        by_stop[r.stop_id].append(r)
    for stop_id, rs in sorted(by_stop.items()):
        last = rs[-a.collector_failed_runs :]
        if len(last) >= a.collector_failed_runs and not any(r.ok for r in last):
            findings.append(
                Finding(
                    key=f"collector:{stop_id}",
                    kind="collector",
                    subject=f"{cfg.stop_name(stop_id)} ({stop_id})",
                    detail=f"{len(last)} Messungen in Folge fehlgeschlagen, zuletzt: {last[-1].error or '?'}",
                )
            )

    # Haltestelle: seit mindestens M Minuten Abfahrten, aber keine einzige Prognose.
    # Fehlgeschlagene Messungen und Tafeln nur mit Ausfällen zählen weder dafür noch dagegen;
    # die letzte aussagekräftige Messung muss aber jünger als M Minuten sein.
    stop_runs = metrics.stop_runs(conn, now - timedelta(days=1))
    streaks = {
        stop.id: [r for r in stop_runs.get(stop.id, []) if metrics.counts_for_realtime(r)]
        for stop in cfg.stops  # nur abgefragte Haltestellen, sonst Dauer-Alarm nach dem Entfernen
    }
    if a.no_rt_stop_minutes > 0:
        for stop in cfg.stops:
            streak = _no_rt_streak(streaks[stop.id], now, a.no_rt_stop_minutes)
            if not streak:
                continue
            findings.append(
                Finding(
                    key=f"no_rt_stop:{stop.id}",
                    kind="no_rt_stop",
                    subject=f"{stop.name} ({stop.id})",
                    detail=(
                        f"seit {streak[0].run_ts.astimezone(cfg.tz):%d.%m. %H:%M} keine einzige Prognose "
                        f"({len(streak)} Messungen, {sum(r.departures for r in streak)} Abfahrten)"
                    ),
                )
            )
    if (
        a.no_rt_all_minutes > 0
        and len(cfg.stops) >= 2
        and all(_no_rt_streak(streaks[stop.id], now, a.no_rt_all_minutes) for stop in cfg.stops)
    ):
        findings.append(
            Finding(
                key="no_rt_all",
                kind="no_rt_all",
                subject="alle Haltestellen",
                detail=(
                    f"an allen {len(cfg.stops)} Haltestellen seit mindestens {a.no_rt_all_minutes} min "
                    "keine Prognose – Echtzeitsystem im Hintergrund prüfen"
                ),
            )
        )

    # Plötzlicher Ausfall: sonst ≥ X % Quote, in den letzten N Messungen 0 %
    since = now - timedelta(days=a.outage_baseline_days)
    for dim in ("operator", "line"):
        for key, meas in metrics.run_measurements(conn, since, h, dim).items():
            last_n = meas[-a.outage_consecutive_runs :]
            if len(last_n) < a.outage_consecutive_runs or any(m.with_rt for m in last_n):
                continue
            base_states = metrics.trip_states(conn, since, last_n[0].run_ts, h)
            base = {r.key: r for r in metrics.quote_by(base_states, dim)}.get(key)
            if (
                base is None
                or base.eligible < a.outage_baseline_min_trips
                or (base.quote or 0) < a.outage_baseline_quote
            ):
                continue
            label = "Betreiber" if dim == "operator" else "Linie"
            findings.append(
                Finding(
                    key=f"outage:{dim}:{key}",
                    kind="outage",
                    subject=f"{label} {key}",
                    detail=(
                        f"{len(last_n)} Messungen in Folge ohne Prognose "
                        f"(seit {last_n[0].run_ts.astimezone(cfg.tz):%d.%m. %H:%M}); "
                        f"vorher {_pct(base.quote)} bei {base.eligible} Fahrten"
                    ),
                )
            )

    # Gesamtquote niedrig
    recent = metrics.trip_states(conn, now - timedelta(minutes=a.low_quote_window_min), now, h)
    total = metrics.overall(recent)
    if (
        a.low_quote_threshold > 0
        and total.eligible >= a.low_quote_min_trips
        and (total.quote or 0) < a.low_quote_threshold
    ):
        findings.append(
            Finding(
                key="low_quote:gesamt",
                kind="low_quote",
                subject="Gesamtquote",
                detail=(
                    f"{_pct(total.quote)} in den letzten {a.low_quote_window_min} min "
                    f"({total.with_rt} von {total.eligible} Fahrten), Schwelle {_pct(a.low_quote_threshold)}"
                ),
            )
        )

    # Hinweis: Linie nie mit Echtzeit
    states = metrics.trip_states(conn, now - timedelta(days=a.never_rt_days), now, h)
    for row in metrics.quote_by(states, "line"):
        if row.eligible >= a.never_rt_min_trips and row.with_rt == 0:
            findings.append(
                Finding(
                    key=f"never_rt:line:{row.key}",
                    kind="never_rt",
                    subject=f"Linie {row.key}",
                    detail=f"seit {a.never_rt_days} Tagen keine Prognose ({row.eligible} Fahrten)",
                )
            )

    # Optional: Prognose dauerhaft = Sollzeit
    if a.always_on_time_days > 0:
        states_ot = metrics.trip_states(conn, now - timedelta(days=a.always_on_time_days), now, h)
        groups: dict[str, list[metrics.TripState]] = defaultdict(list)
        key_fn: Callable[[metrics.TripState], str] = metrics.DIMENSIONS["line"]
        for s in states_ot:
            if s.has_rt and not s.cancelled:
                groups[key_fn(s)].append(s)
        for key, ss in sorted(groups.items()):
            if len(ss) >= a.always_on_time_min_trips and all((s.max_abs_delay or 0) == 0 for s in ss):
                findings.append(
                    Finding(
                        key=f"always_on_time:line:{key}",
                        kind="always_on_time",
                        subject=f"Linie {key}",
                        detail=(
                            f"{len(ss)} Fahrten mit Prognose in {a.always_on_time_days} Tagen, "
                            "alle 0 min Abweichung"
                        ),
                    )
                )
    return findings


@dataclass(frozen=True)
class Notification:
    new: list[Finding]
    reminders: list[Finding]
    resolved: list[Finding]

    @property
    def empty(self) -> bool:
        return not (self.new or self.reminders or self.resolved)

    def subject(self) -> str:
        parts = []
        if self.new:
            parts.append(f"{len(self.new)} neu")
        if self.reminders:
            parts.append(f"{len(self.reminders)} weiterhin")
        if self.resolved:
            parts.append(f"{len(self.resolved)} behoben")
        return "[RMV-Monitor] Alarme: " + ", ".join(parts)

    def body(self) -> str:
        lines: list[str] = []
        for title, items in (
            ("Neue Alarme", self.new),
            ("Weiterhin aktiv", self.reminders),
            ("Behoben", self.resolved),
        ):
            if not items:
                continue
            lines.append(f"{title}:")
            for f in items:
                lines.append(f"  - [{KIND_LABELS.get(f.kind, f.kind)}] {f.subject}: {f.detail}")
            lines.append("")
        lines.append("Details im Dashboard.")
        return "\n".join(lines)


def update_state(
    conn: sqlite3.Connection, findings: list[Finding], now: datetime, reminder_hours: int
) -> Notification:
    """Alarmtabelle fortschreiben und ermitteln, was gemeldet werden muss (ohne zu senden)."""
    ts = to_db_ts(now)
    active = {
        r["key"]: r
        for r in conn.execute("SELECT * FROM alerts WHERE resolved_ts IS NULL ORDER BY key").fetchall()
    }
    new: list[Finding] = []
    reminders: list[Finding] = []
    resolved: list[Finding] = []
    current = {f.key: f for f in findings}
    with conn:
        for key, f in sorted(current.items()):
            row = active.get(key)
            if row is None:
                conn.execute(
                    "INSERT INTO alerts (key, kind, subject, detail, first_ts, last_seen_ts, last_sent_ts, "
                    "resolved_ts) VALUES (?, ?, ?, ?, ?, ?, NULL, NULL) "
                    "ON CONFLICT(key) DO UPDATE SET kind=excluded.kind, subject=excluded.subject, "
                    "detail=excluded.detail, first_ts=excluded.first_ts, last_seen_ts=excluded.last_seen_ts, "
                    "last_sent_ts=NULL, resolved_ts=NULL",
                    (key, f.kind, f.subject, f.detail, ts, ts),
                )
                new.append(f)
                continue
            conn.execute("UPDATE alerts SET detail = ?, last_seen_ts = ? WHERE key = ?", (f.detail, ts, key))
            last_sent = row["last_sent_ts"]
            if last_sent is None or now - from_db_ts(last_sent) >= timedelta(hours=reminder_hours):
                (reminders if last_sent else new).append(f)
        for key, row in active.items():
            if key in current:
                continue
            conn.execute("UPDATE alerts SET resolved_ts = ? WHERE key = ?", (ts, key))
            if row["last_sent_ts"]:
                resolved.append(Finding(key, row["kind"], row["subject"], row["detail"]))
    return Notification(new=new, reminders=reminders, resolved=resolved)


def mark_sent(conn: sqlite3.Connection, note: Notification, now: datetime) -> None:
    keys = [f.key for f in note.new + note.reminders]
    with conn:
        conn.executemany(
            "UPDATE alerts SET last_sent_ts = ? WHERE key = ?", [(to_db_ts(now), k) for k in keys]
        )


def active_alerts(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT key, kind, subject, detail, first_ts, last_seen_ts, last_sent_ts FROM alerts "
        "WHERE resolved_ts IS NULL ORDER BY kind, key"
    ).fetchall()


def run_alerts(
    conn: sqlite3.Connection,
    cfg: Config,
    now: datetime,
    send: Callable[[str, str], None] | None,
) -> Notification:
    """Regeln auswerten, Zustand fortschreiben, Mail senden. send=None: nur protokollieren."""
    findings = evaluate(conn, cfg, now)
    note = update_state(conn, findings, now, cfg.alerts.reminder_hours)
    if note.empty:
        log.info("Alarme: %d aktiv, nichts Neues zu melden", len(findings))
        return note
    if send is None:
        log.warning("Mail nicht eingerichtet – Alarm nur im Protokoll:\n%s\n%s", note.subject(), note.body())
    else:
        try:
            send(note.subject(), note.body())
        except Exception:
            # last_sent_ts bleibt unverändert -> neue Alarme/Erinnerungen beim nächsten Lauf erneut senden
            log.exception("Alarm-Mail konnte nicht gesendet werden; nächster Versuch beim nächsten Lauf")
            return note
    mark_sent(conn, note, now)
    return note
