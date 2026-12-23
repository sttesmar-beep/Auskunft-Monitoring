"""Alarmregeln (Startvorschlag aus dem Konzept) und Alarmzustand mit Mailversand.

Ein Alarm wird einmal gemeldet, nach `reminder_hours` erinnert und als „behoben“ (OK) gemeldet,
sobald die Regel nicht mehr zutrifft. „Keine Echtzeit“ gilt erst als behoben, wenn wieder eine Prognose
angezeigt wurde – gestörte Messungen beenden den Alarm nicht.
Per Mail gehen nur die Alarmarten aus `alerts.mail_kinds`; alle anderen stehen nur im Dashboard.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import statistics
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta, tzinfo

from rmv_monitor import db, gaps, metrics
from rmv_monitor.config import Config
from rmv_monitor.db import from_db_ts, to_db_ts

log = logging.getLogger(__name__)

KIND_LABELS = {
    "collector": "Erfassung gestört",
    "no_rt_stop": "Keine Echtzeit an Haltestelle",
    "no_rt_all": "Keine Echtzeit an allen Haltestellen",
    "outage": "Ausfall Echtzeit Betreiber",
    "outage_line": "Ausfall Echtzeit Linie",
    "low_quote": "Quote niedrig",
    "never_rt": "Nie Echtzeit (Anbindung fehlt?)",
    "always_on_time": "Prognose immer = Soll",
    "gap_rt": "Echtzeit neu da (bekannte Lücke)",
    "implausible": "Erfassung unplausibel",
    "slow_cycle": "Messrunde zu lang",
    "direct": "Direktabfrage gestört",
    "webapp": "Web-App gestört",
}


OK_TEXTS = {
    "no_rt_stop": "Echtzeit wieder da",
    "no_rt_all": "Echtzeit wieder da",
    "collector": "Erfassung läuft wieder",
    "outage": "Echtzeit wieder da",
    "outage_line": "Echtzeit wieder da",
    "implausible": "Erfassung wieder plausibel",
    "slow_cycle": "Messrunde wieder im Takt",
    "gap_rt": "wieder ohne Prognose",
    "direct": "Direktabfrage läuft wieder",
    "webapp": "Web-App zeigt wieder Tafeln",
}


def ok_text(kind: str) -> str:
    return OK_TEXTS.get(kind) or f"{KIND_LABELS.get(kind, kind)} behoben"


@dataclass(frozen=True)
class Finding:
    key: str
    kind: str
    subject: str
    detail: str
    since: datetime | None = field(default=None, compare=False)  # Beginn (aus dem Alarmzustand)
    until: datetime | None = field(default=None, compare=False)  # Ende (nur bei behobenen Alarmen)
    channels: tuple[str, ...] = field(default=(), compare=False)  # behoben: wohin der Alarm ging
    # Nur diese Kanäle (überwachte Linie: Mail/Teams je Linie); None = nach Alarmart (mail_kinds/teams_kinds)
    only_channels: tuple[str, ...] | None = field(default=None, compare=False)

    def wanted(self, channel: str, kinds: tuple[str, ...]) -> bool:
        return channel in self.only_channels if self.only_channels is not None else self.kind in kinds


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


def no_rt_all_detail(n_stops: int, minutes: int) -> str:
    return (
        f"an allen {n_stops} Haltestellen seit mindestens {minutes} min keine Prognose – "
        "Echtzeitsystem im Hintergrund prüfen"
    )


def probe_mails(n_stops: int, minutes: int, now: datetime, tz: tzinfo) -> list[tuple[str, str]]:
    """Probealarm: ALARM- und OK-Mail „Keine Echtzeit an allen Haltestellen“ wie im Ernstfall, als PROBE
    gekennzeichnet. Ändert keinen Alarmzustand."""
    since = now - timedelta(minutes=20)
    f = Finding(
        "no_rt_all", "no_rt_all", "alle Haltestellen", no_rt_all_detail(n_stops, minutes), since=since
    )
    notes = [
        Notification(new=[f], reminders=[], resolved=[]),
        Notification(new=[], reminders=[], resolved=[replace(f, until=now)]),
    ]
    head = "PROBEALARM aus dem Dashboard – es liegt keine Störung vor.\n\n"
    return [
        (n.subject().replace("[RMV-Monitor]", "[RMV-Monitor] PROBE –", 1), head + n.body(tz)) for n in notes
    ]


def _active_since(conn: sqlite3.Connection) -> dict[str, datetime]:
    return {
        r["key"]: from_db_ts(r["first_ts"])
        for r in conn.execute("SELECT key, first_ts FROM alerts WHERE resolved_ts IS NULL ORDER BY key")
    }


def evaluate(conn: sqlite3.Connection, cfg: Config, now: datetime) -> list[Finding]:
    """Alle Regeln auswerten (ohne Zustand zu ändern); abgeschaltete Alarmarten fallen weg."""
    findings = _evaluate(conn, cfg, now)
    return [f for f in findings if f.kind not in cfg.alerts.off_kinds]


GAP_RT_MIN_TRIPS = 3  # „Echtzeit neu da“: so viele Fahrten mit Prognose in 24 h (einzelne Ausreißer nicht)
KNOWN_HINT = "vermutlich keine Echtzeit-Anbindung – ggf. als bekannte Lücke markieren (Abdeckung → Lücken)"
NOTE_MAX = 6  # so viele Linien je Aufzählung im Alarmtext, dann „+n weitere“


def _short(items: list[str]) -> str:
    rest = len(items) - NOTE_MAX
    return ", ".join(items[:NOTE_MAX]) + (f" (+{rest} weitere)" if rest > 0 else "")


def line_note(rows: list[metrics.LineElsewhere], known: gaps.GapSet, days: int) -> str:
    """Zusatz zu „Keine Echtzeit an Haltestelle“: welche Linien noch nirgends eine Prognose hatten (eher
    fehlende Anbindung als Ausfall) und welche anderswo Echtzeit haben (dort auffällig)."""
    rows = [r for r in rows if r.here.eligible and not known.covers_label(r.key)]
    never = [r.key for r in rows if r.elsewhere.with_rt == 0 and r.here.with_rt == 0]
    other = [
        f"{r.key} {_pct(r.elsewhere.quote)}" for r in rows if r.elsewhere.with_rt > 0 and r.here.with_rt == 0
    ]
    parts = []
    if never:
        parts.append(f"in {days} Tagen nirgends mit Echtzeit: {_short(never)}")
    if other:
        parts.append(f"anderswo mit Echtzeit: {_short(other)}")
    if never and not other:
        parts.append(KNOWN_HINT)
    return "; ".join(parts)


def _evaluate(conn: sqlite3.Connection, cfg: Config, now: datetime) -> list[Finding]:
    a = cfg.alerts
    h = cfg.metrics.horizon_min
    findings: list[Finding] = []
    active = _active_since(conn)
    known = gaps.load(conn)
    since_nrt = now - timedelta(days=a.never_rt_days)
    lazy: list[list[metrics.TripState]] = []

    def states_nrt() -> list[metrics.TripState]:  # Fahrten des „Nie Echtzeit“-Zeitraums, nur einmal lesen
        if not lazy:
            lazy.append(metrics.trip_states(conn, since_nrt, now, h))
        return lazy[0]

    # Erfassung: letzte N Läufe einer Haltestelle alle fehlgeschlagen (z. B. 403/Timeout von rmv.de).
    # Nur abgefragte Haltestellen – sonst käme der beim Deaktivieren still beendete Alarm sofort zurück.
    queried = {stop.id for stop in cfg.stops}
    runs = metrics.recent_runs(conn, now - timedelta(days=1))
    by_stop: dict[str, list[metrics.RunStatus]] = defaultdict(list)
    for r in runs:
        if r.stop_id in queried:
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
    # Bekannte Lücken zählen hier nicht mit (eine Haltestelle nur mit ihnen bleibt ohne Aussage)
    base = metrics.default_filter(conn)
    stop_runs = metrics.stop_runs(
        conn,
        now - timedelta(days=1),
        metrics.OpFilter(exclude=base.exclude | known.operators, include=base.include),
        known.line_labels(),
    )
    streaks = {
        stop.id: [r for r in stop_runs.get(stop.id, []) if metrics.counts_for_realtime(r)]
        for stop in cfg.stops  # nur abgefragte Haltestellen, sonst Dauer-Alarm nach dem Entfernen
    }

    def rt_seen_since(stop_id: str, since: datetime) -> bool:
        return any(r.with_rt and r.run_ts > since for r in streaks[stop_id])

    def held(since: datetime, stop_ids: list[str]) -> str:
        """Alarm bleibt, bis wieder eine Prognose angezeigt wurde (nicht nur, weil Messungen fehlen)."""
        lasts = [streaks[s][-1].run_ts for s in stop_ids if streaks[s]]
        last = f"{max(lasts).astimezone(cfg.tz):%d.%m. %H:%M}" if lasts else "–"
        return (
            f"noch keine Prognose nachgewiesen seit {since.astimezone(cfg.tz):%d.%m. %H:%M} "
            f"(letzte auswertbare Messung {last}; Messungen gestört?)"
        )

    if a.no_rt_stop_minutes > 0:
        for stop in cfg.stops:
            key = f"no_rt_stop:{stop.id}"
            streak = _no_rt_streak(streaks[stop.id], now, a.no_rt_stop_minutes)
            if not streak:
                if key in active and not rt_seen_since(stop.id, active[key]):
                    findings.append(
                        Finding(key, "no_rt_stop", f"{stop.name} ({stop.id})", held(active[key], [stop.id]))
                    )
                continue
            note = line_note(
                metrics.lines_elsewhere(states_nrt(), stop.id, streak[0].run_ts), known, a.never_rt_days
            )
            findings.append(
                Finding(
                    key=f"no_rt_stop:{stop.id}",
                    kind="no_rt_stop",
                    subject=f"{stop.name} ({stop.id})",
                    detail=(
                        f"seit {streak[0].run_ts.astimezone(cfg.tz):%d.%m. %H:%M} keine einzige Prognose "
                        f"({len(streak)} Messungen, {sum(r.departures for r in streak)} Abfahrten)"
                        + (f" – {note}" if note else "")
                    ),
                )
            )
    all_rule = a.no_rt_all_minutes > 0 and len(cfg.stops) >= 2
    if (
        all_rule
        and "no_rt_all" in active
        and not any(rt_seen_since(s.id, active["no_rt_all"]) for s in cfg.stops)
        and not all(_no_rt_streak(streaks[s.id], now, a.no_rt_all_minutes) for s in cfg.stops)
    ):
        findings.append(
            Finding(
                "no_rt_all",
                "no_rt_all",
                "alle Haltestellen",
                held(active["no_rt_all"], [s.id for s in cfg.stops]),
            )
        )
    elif all_rule and all(_no_rt_streak(streaks[stop.id], now, a.no_rt_all_minutes) for stop in cfg.stops):
        findings.append(
            Finding(
                key="no_rt_all",
                kind="no_rt_all",
                subject="alle Haltestellen",
                detail=no_rt_all_detail(len(cfg.stops), a.no_rt_all_minutes),
            )
        )

    findings += _quality(conn, cfg, now)
    findings += _cycles(conn, cfg)

    findings += _outage(conn, cfg, now)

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

    # Hinweis: Linie nie mit Echtzeit – nur für Linien, die schon seit Beginn des Zeitraums beobachtet werden;
    # bekannte Lücken nicht
    states = states_nrt()
    seen = metrics.first_seen(states, "line")
    for row in metrics.quote_by(states, "line"):
        first = seen.get(row.key)
        if (
            not known.covers_label(row.key)
            and row.eligible >= a.never_rt_min_trips
            and row.with_rt == 0
            and first is not None
            and metrics.observed_whole_period(first, since_nrt)
        ):
            findings.append(
                Finding(
                    key=f"never_rt:line:{row.key}",
                    kind="never_rt",
                    subject=f"Linie {row.key}",
                    detail=(
                        f"seit {first.astimezone(cfg.tz):%d.%m. %H:%M} keine Prognose ({row.eligible} "
                        "Fahrten)"
                    ),
                )
            )

    # Bekannte Lücke zeigt doch Prognosen (letzte 24 h): Markierung prüfen
    if known:
        day = now - timedelta(days=1)
        if since_nrt <= day:
            recent = [s for s in states if s.planned >= day]
        else:  # „Nie Echtzeit“-Zeitraum kürzer als ein Tag
            recent = metrics.trip_states(conn, day, now, h)
        for (op, line), row in metrics.rt_in_gaps(recent, known.operators, known.lines).items():
            if row.with_rt >= GAP_RT_MIN_TRIPS:
                g = gaps.Gap(op, line, "", "")
                findings.append(
                    Finding(
                        key=gap_key(op, line),
                        kind="gap_rt",
                        subject=g.label,
                        detail=(
                            f"{row.with_rt} von {row.eligible} Fahrten mit Prognose in 24 h – als „bekannt "
                            "ohne Echtzeit“ markiert; Markierung prüfen (Abdeckung → Lücken)"
                        ),
                    )
                )

    # Optional: Prognose dauerhaft = Sollzeit (ebenfalls nur bei Beobachtung über den ganzen Zeitraum)
    if a.always_on_time_days > 0:
        since_ot = now - timedelta(days=a.always_on_time_days)
        states_ot = metrics.trip_states(conn, since_ot, now, h)
        seen_ot = metrics.first_seen(states_ot, "line")
        groups: dict[str, list[metrics.TripState]] = defaultdict(list)
        key_fn: Callable[[metrics.TripState], str] = metrics.DIMENSIONS["line"]
        for s in states_ot:
            if s.has_rt and not s.cancelled:
                groups[key_fn(s)].append(s)
        for key, ss in sorted(groups.items()):
            first_ot = seen_ot.get(key)
            if (
                len(ss) >= a.always_on_time_min_trips
                and all((s.max_abs_delay or 0) == 0 for s in ss)
                and first_ot is not None
                and metrics.observed_whole_period(first_ot, since_ot)
            ):
                findings.append(
                    Finding(
                        key=f"always_on_time:line:{key}",
                        kind="always_on_time",
                        subject=f"Linie {key}",
                        detail=(
                            f"{len(ss)} Fahrten mit Prognose seit "
                            f"{first_ot.astimezone(cfg.tz):%d.%m. %H:%M}, "
                            "alle 0 min Abweichung"
                        ),
                    )
                )
    return findings


def _haltestellen(n: int) -> str:
    return f"{n} Haltestelle" if n == 1 else f"{n} Haltestellen"


def _still_out(s: metrics.RtStreak | None, since: datetime) -> bool:
    """Laufender Alarm bleibt, bis wieder eine Prognose kam – fehlende Messungen beenden ihn nicht."""
    return s is None or s.last_rt is None or s.last_rt < since


def _new_out(s: metrics.RtStreak | None, now: datetime, minutes: int, min_trips: int) -> bool:
    """Seit mindestens `minutes` keine Prognose (über alle Haltestellen), aktuelle Daten, genug Fahrten."""
    limit = now - timedelta(minutes=minutes)
    return bool(s and s.first and s.first <= limit and s.last_obs >= limit and s.trips >= min_trips)


def _outage(conn: sqlite3.Connection, cfg: Config, now: datetime) -> list[Finding]:
    """Ausfall Echtzeit: Betreiber an allen Haltestellen ohne Prognose; Linien nur, wenn überwacht."""
    a = cfg.alerts
    h = cfg.metrics.horizon_min
    active = {
        r["key"]: r
        for r in conn.execute(
            "SELECT key, subject, detail, first_ts FROM alerts WHERE resolved_ts IS NULL "
            "AND kind IN ('outage', 'outage_line') ORDER BY key"
        )
    }
    since = now - timedelta(days=1)
    out: list[Finding] = []

    def detail(s: metrics.RtStreak | None, key: str, extra: str = "") -> str:
        if s is None or s.first is None:
            return str(active[key]["detail"]) if key in active else ""
        return (
            f"seit {s.first.astimezone(cfg.tz):%d.%m. %H:%M} keine Prognose: {s.trips} Fahrten an "
            f"{_haltestellen(s.stops)}{extra}"
        )

    ops = metrics.rt_streaks(conn, since, now, h, "operator")
    names = sorted(set(ops) | {k.split(":", 2)[2] for k in active if k.startswith("outage:operator:")})
    for name in names:
        key, s = f"outage:operator:{name}", ops.get(name)
        if key in active:
            if _still_out(s, from_db_ts(active[key]["first_ts"])):
                out.append(Finding(key, "outage", f"Betreiber {name}", detail(s, key)))
            continue
        if not _new_out(s, now, a.outage_window_min, a.outage_min_trips) or s is None or s.first is None:
            continue
        base_states = metrics.trip_states(conn, now - timedelta(days=a.outage_baseline_days), s.first, h)
        base = {r.key: r for r in metrics.quote_by(base_states, "operator")}.get(name)
        if (
            base is None
            or base.eligible < a.outage_baseline_min_trips
            or (base.quote or 0) < a.outage_baseline_quote
        ):
            continue
        out.append(
            Finding(
                key,
                "outage",
                f"Betreiber {name}",
                detail(s, key, f"; vorher {_pct(base.quote)} bei {base.eligible} Fahrten"),
            )
        )

    if not a.watched_lines:
        return out
    lines = metrics.rt_streaks(conn, since, now, h, "line")
    local = now.astimezone(cfg.tz).time()
    for w in a.watched_lines:
        key, s = f"outage_line:{w.line}", lines.get(w.line)
        extra = f" (überwacht: ab {w.window_min} min und {w.min_trips} Fahrten)"
        if key in active:
            on = _still_out(s, from_db_ts(active[key]["first_ts"]))
        else:
            on = w.active_at(local) and _new_out(s, now, w.window_min, w.min_trips)
        if on:
            out.append(
                Finding(
                    key, "outage_line", f"Linie {w.line}", detail(s, key, extra), only_channels=w.channels
                )
            )
    return out


def gap_key(operator: str, line: str) -> str:
    return f"gap_rt:{json.dumps([operator, line], ensure_ascii=False)}"


def end_unwatched(conn: sqlite3.Connection, cfg: Config, now: datetime) -> int:
    """Still beenden: Linien-Alarme von früher (vor den überwachten Linien) und nicht mehr überwachter Linien,
    „Echtzeit neu da“ für Lücken, die nicht mehr als bekannt markiert sind."""
    watched = {w.line for w in cfg.alerts.watched_lines}
    keys = [r["key"] for r in active_alerts(conn)]
    marked = {gap_key(g.operator, g.line) for g in gaps.listing(conn)}
    with conn:
        n = end_silently(
            conn, [k for k in keys if k.startswith("outage:line:")], now, "Linie nicht überwacht"
        )
        gone = [k for k in keys if k.startswith("outage_line:") and k.split(":", 1)[1] not in watched]
        n += end_silently(conn, gone, now, "Linie nicht mehr überwacht")
        unmarked = [k for k in keys if k.startswith("gap_rt:") and k not in marked]
        return n + end_silently(conn, unmarked, now, "nicht mehr als bekannte Lücke markiert")


def _minutes_apart(a: datetime, b: datetime) -> float:
    """Abstand zweier Uhrzeiten (ohne Datum) in Minuten, über Mitternacht hinweg."""
    d = abs((a.hour * 60 + a.minute) - (b.hour * 60 + b.minute))
    return min(d, 1440 - d)


def _quality(conn: sqlite3.Connection, cfg: Config, now: datetime) -> list[Finding]:
    """Erfassung unplausibel (Ersatzweg über die Seite oder viel weniger Abfahrten als üblich) und
    Messrunde zu lang (passt bald nicht mehr in den Takt)."""
    a = cfg.alerts
    out: list[Finding] = []
    n = a.implausible_runs
    if n > 0:
        by_stop: dict[str, list[metrics.RunStatus]] = defaultdict(list)
        for r in metrics.recent_runs(conn, now - timedelta(days=7)):
            if r.ok:
                by_stop[r.stop_id].append(r)
        for stop in cfg.stops:
            rs = by_stop.get(stop.id, [])
            last, earlier = rs[-n:], rs[:-n]
            if len(last) < n:
                continue
            subject = f"{stop.name} ({stop.id})"
            if all(r.source not in metrics.NET_SOURCES for r in last):
                out.append(
                    Finding(
                        f"implausible:{stop.id}",
                        "implausible",
                        subject,
                        f"{n} Messungen in Folge nur über den Ersatzweg (Seite statt Datenabruf) – "
                        "hat rmv.de die Auskunft geändert?",
                    )
                )
                continue
            local = last[-1].run_ts.astimezone(cfg.tz)
            usual = [
                r.n_departures for r in earlier if _minutes_apart(r.run_ts.astimezone(cfg.tz), local) <= 60
            ]
            if len(usual) < 5:
                continue  # zu wenig Vergleich (neue Haltestelle)
            typical = statistics.median(usual)
            if typical > 0 and all(r.n_departures < a.implausible_min_share * typical for r in last):
                out.append(
                    Finding(
                        f"implausible:{stop.id}",
                        "implausible",
                        subject,
                        f"{n} Messungen in Folge nur {last[-1].n_departures} Abfahrten, üblich sind "
                        f"etwa {typical:g} zu dieser Uhrzeit – Tafel unvollständig erfasst?",
                    )
                )
    share = a.slow_cycle_share
    interval_s = cfg.schedule.interval_min * 60
    if share > 0 and cfg.stops:
        est = metrics.cycle_estimate_s(
            conn,
            [s.id for s in cfg.stops],
            cfg.schedule.pause_between_stops_s,
            now - timedelta(days=1),
            cfg.schedule.parallel,
        )
        if est is not None and est > share * interval_s:
            out.append(
                Finding(
                    "slow_cycle",
                    "slow_cycle",
                    "Messrunde",
                    f"eine Messrunde dauert etwa {round(est / 60)} min ({est:.0f} s) für {len(cfg.stops)} "
                    f"Haltestellen bei {cfg.schedule.interval_min} min Takt (Schwelle {_pct(share)}) – "
                    "Takt verlängern oder Haltestellen reduzieren",
                )
            )
    return out


def _cycles(conn: sqlite3.Connection, cfg: Config) -> list[Finding]:
    """Mischbetrieb: Direktabfrage gestört (die letzten Runden alle im Browser nachgemessen) und Web-App
    gestört (Stichprobe im Browser in den letzten Runden ohne eine Tafel). Gleiche Zahl Runden in Folge wie
    „Erfassung gestört“."""
    n = cfg.alerts.collector_failed_runs
    last = db.recent_cycles(conn, n)
    if len(last) < n:
        return []
    out: list[Finding] = []
    if all(c.mode == "fallback" for c in last):
        out.append(
            Finding(
                "direct",
                "direct",
                "Direktabfrage",
                f"{n} Messrunden in Folge ganz im Browser gemessen (Daten kommen weiter, Runde dauert "
                "länger) – "
                f"zuletzt: {last[-1].note or 'ohne Grund'}",
            )
        )
    if all(c.sample_n > 0 and c.sample_ok == 0 for c in last):
        direct = sum(c.direct_ok for c in last)
        out.append(
            Finding(
                "webapp",
                "webapp",
                "Web-App",
                f"{n} Messrunden in Folge zeigte die RMV-Auskunft im Browser keine Tafel (Stichprobe "
                f"{last[-1].sample_n} Haltestellen)"
                + (f", direkt kamen {direct} Tafeln – Fehler liegt in der Web-App" if direct else ""),
            )
        )
    return out


def duration_text(td: timedelta) -> str:
    minutes = max(int(td.total_seconds() // 60), 0)
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} h {minutes} min" if minutes else f"{hours} h"
    days, hours = divmod(hours, 24)
    return f"{days} d {hours} h" if hours else f"{days} d"


@dataclass(frozen=True)
class Notification:
    new: list[Finding]
    reminders: list[Finding]
    resolved: list[Finding]

    @property
    def empty(self) -> bool:
        return not (self.new or self.reminders or self.resolved)

    def only(self, kinds: tuple[str, ...]) -> Notification:
        """Nur diese Alarmarten (für den Mailversand). Behobene immer: sie wurden gemailt (last_sent_ts),
        also gehört die OK-Meldung dazu – auch wenn die Art inzwischen nicht mehr per Mail gehen soll."""
        return Notification(
            new=[f for f in self.new if f.wanted("mail", kinds)],
            reminders=[f for f in self.reminders if f.wanted("mail", kinds)],
            resolved=list(self.resolved),
        )

    def for_channel(self, channel: str, kinds: tuple[str, ...]) -> Notification:
        """Was ein Kanal bekommt: neue Alarme/Erinnerungen seiner Alarmarten, OK-Meldungen nur für Alarme,
        die über diesen Kanal gemeldet wurden."""
        return Notification(
            new=[f for f in self.new if f.wanted(channel, kinds)],
            reminders=[f for f in self.reminders if f.wanted(channel, kinds)],
            resolved=[f for f in self.resolved if channel in f.channels],
        )

    def subject(self) -> str:
        prefix = "[RMV-Monitor]"
        items = self.new + self.reminders + self.resolved
        if len(items) == 1:
            f = items[0]
            if self.resolved:
                return f"{prefix} OK: {ok_text(f.kind)} – {f.subject}"
            state = "ALARM" if self.new else "ALARM (weiterhin)"
            return f"{prefix} {state}: {KIND_LABELS.get(f.kind, f.kind)} – {f.subject}"
        if not (self.new or self.reminders):
            return f"{prefix} OK: {len(self.resolved)} Alarme behoben"
        parts = []
        if self.new:
            parts.append(f"{len(self.new)} neu")
        if self.reminders:
            parts.append(f"{len(self.reminders)} weiterhin")
        if self.resolved:
            parts.append(f"{len(self.resolved)} behoben")
        return f"{prefix} ALARM: " + ", ".join(parts)

    def body(self, tz: tzinfo = UTC) -> str:
        def ts(dt: datetime | None) -> str:
            return f"{dt.astimezone(tz):%d.%m. %H:%M}" if dt else "?"

        lines: list[str] = []
        if self.new:
            lines.append("Neue Alarme:")
            lines += [f"  - [{KIND_LABELS.get(f.kind, f.kind)}] {f.subject}: {f.detail}" for f in self.new]
            lines.append("")
        if self.reminders:
            lines.append("Weiterhin aktiv:")
            lines += [
                f"  - [{KIND_LABELS.get(f.kind, f.kind)}] {f.subject} (seit {ts(f.since)}): {f.detail}"
                for f in self.reminders
            ]
            lines.append("")
        if self.resolved:
            lines.append("Wieder in Ordnung:")
            for f in self.resolved:
                dur = duration_text(f.until - f.since) if f.since and f.until else "?"
                end = ts(f.until)
                if f.since and f.until and f.since.astimezone(tz).date() == f.until.astimezone(tz).date():
                    end = f"{f.until.astimezone(tz):%H:%M}"
                lines.append(
                    f"  - [OK: {ok_text(f.kind)}] {f.subject} – Dauer {dur} ({ts(f.since)} bis {end})"
                )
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
                    "last_sent_ts=NULL, resolved_ts=NULL, end_note=NULL, sent_via=NULL, ack_ts=NULL",
                    (key, f.kind, f.subject, f.detail, ts, ts),
                )
                new.append(replace(f, since=now))
                continue
            conn.execute("UPDATE alerts SET detail = ?, last_seen_ts = ? WHERE key = ?", (f.detail, ts, key))
            last_sent = row["last_sent_ts"]
            if last_sent and row["ack_ts"]:
                continue  # quittiert: keine Erinnerung mehr, OK-Meldung bei Behebung wie gewohnt
            if last_sent is None or now - from_db_ts(last_sent) >= timedelta(hours=reminder_hours):
                (reminders if last_sent else new).append(replace(f, since=from_db_ts(row["first_ts"])))
        for key, row in active.items():
            if key in current:
                continue
            conn.execute("UPDATE alerts SET resolved_ts = ? WHERE key = ?", (ts, key))
            if row["last_sent_ts"]:
                resolved.append(
                    Finding(
                        key,
                        row["kind"],
                        row["subject"],
                        row["detail"],
                        since=from_db_ts(row["first_ts"]),
                        until=now,
                        channels=_channels(row["sent_via"]),
                    )
                )
    return Notification(new=new, reminders=reminders, resolved=resolved)


def _channels(sent_via: str | None) -> tuple[str, ...]:
    """Kanäle eines gemeldeten Alarms; vor Schema 5 gemeldete (NULL) gingen per Mail."""
    if sent_via is None:
        return ("mail",)
    return tuple(c for c in sent_via.split(",") if c)


def mark_sent(conn: sqlite3.Connection, note: Notification, now: datetime, channel: str = "mail") -> None:
    """Als gemeldet vermerken, mit Kanal (für die spätere OK-Meldung)."""
    keys = sorted({f.key for f in note.new + note.reminders})
    with conn:
        for key in keys:
            row = conn.execute("SELECT sent_via FROM alerts WHERE key = ?", (key,)).fetchone()
            via = set(_channels(row["sent_via"])) if row and row["sent_via"] is not None else set()
            via.add(channel)
            conn.execute(
                "UPDATE alerts SET last_sent_ts = ?, sent_via = ? WHERE key = ?",
                (to_db_ts(now), ",".join(sorted(via)), key),
            )


def end_silently(conn: sqlite3.Connection, keys: list[str], now: datetime, note: str) -> int:
    """Alarme ohne OK-Mail beenden (z. B. Haltestelle entfernt: „Echtzeit wieder da“ wäre falsch).

    Läuft innerhalb der Transaktion des Aufrufers. Liefert die Zahl der beendeten Alarme.
    """
    n = 0
    for key in sorted(set(keys)):
        cur = conn.execute(
            "UPDATE alerts SET resolved_ts = ?, end_note = ? WHERE key = ? AND resolved_ts IS NULL",
            (to_db_ts(now), note, key),
        )
        n += cur.rowcount
    if n:
        log.info("%d Alarme still beendet: %s", n, note)
    return n


HIDDEN_END_NOTE = "Betreiber ausgeblendet"


def end_for_operator(conn: sqlite3.Connection, operator: str, now: datetime) -> int:
    """Aktive Alarme eines Betreibers (Ausfall, Linien „… · Betreiber“) still beenden, z. B. beim Ausblenden
    – eine OK-Meldung „Echtzeit wieder da“ wäre falsch. Liefert die Zahl der beendeten Alarme."""
    keys = [
        r[0]
        for r in conn.execute("SELECT key FROM alerts WHERE resolved_ts IS NULL ORDER BY key")
        if r[0].endswith(f":operator:{operator}") or r[0].endswith(f" · {operator}")
    ]
    with conn:
        return end_silently(conn, keys, now, HIDDEN_END_NOTE)


MANUAL_END_NOTE = "im Dashboard beendet"


def acknowledge(conn: sqlite3.Connection, key: str, now: datetime) -> bool:
    """Aktiven Alarm quittieren: bleibt sichtbar, keine Erinnerungen mehr. False, wenn nicht (mehr) offen."""
    with conn:
        cur = conn.execute(
            "UPDATE alerts SET ack_ts = ? WHERE key = ? AND resolved_ts IS NULL AND ack_ts IS NULL",
            (to_db_ts(now), key),
        )
    if cur.rowcount:
        log.info("Alarm %s im Dashboard quittiert", key)
    return cur.rowcount > 0


def end_manually(conn: sqlite3.Connection, key: str, now: datetime) -> bool:
    """Aktiven Alarm im Dashboard still beenden; besteht die Ursache weiter, entsteht er beim nächsten
    Takt neu."""
    with conn:
        return end_silently(conn, [key], now, MANUAL_END_NOTE) > 0


def _has_ack(conn: sqlite3.Connection) -> bool:
    """Spalte ack_ts vorhanden? Fehlt bei älterem Schema, nur lesend geöffnet (Prüfung beim Update)."""
    return any(r[1] == "ack_ts" for r in conn.execute("PRAGMA table_info(alerts)"))


def recent_alerts(conn: sqlite3.Connection, since: datetime) -> list[sqlite3.Row]:
    """Aktive und seit `since` behobene Alarme, neueste zuerst (je Alarm die letzte Störung)."""
    return conn.execute(
        "SELECT key, kind, subject, detail, first_ts, resolved_ts, last_sent_ts, end_note FROM alerts "
        "WHERE resolved_ts IS NULL OR resolved_ts >= ? ORDER BY first_ts DESC, key",
        (to_db_ts(since),),
    ).fetchall()


_ACTIVE_SQL = (
    "SELECT key, kind, subject, detail, first_ts, last_seen_ts, last_sent_ts, ack_ts FROM alerts "
    "WHERE resolved_ts IS NULL ORDER BY kind, key"
)
_ACTIVE_SQL_OLD = _ACTIVE_SQL.replace(" ack_ts FROM", " NULL AS ack_ts FROM")  # vor Schema 6


def active_alerts(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(_ACTIVE_SQL if _has_ack(conn) else _ACTIVE_SQL_OLD).fetchall()


CHANNEL_LABELS = {"mail": "Mail", "teams": "Teams"}


def _merge(parts: list[Notification]) -> Notification:
    def uniq(items: list[Finding]) -> list[Finding]:
        return list({f.key: f for f in items}.values())

    return Notification(
        new=uniq([f for p in parts for f in p.new]),
        reminders=uniq([f for p in parts for f in p.reminders]),
        resolved=uniq([f for p in parts for f in p.resolved]),
    )


def run_alerts(
    conn: sqlite3.Connection,
    cfg: Config,
    now: datetime,
    send: Callable[[str, str], None] | None,
    teams: Callable[[str, str], None] | None = None,
) -> Notification:
    """Regeln auswerten, Zustand fortschreiben, melden: per Mail (`mail_kinds`) und Teams (`teams_kinds`).

    send/teams=None: Kanal nicht eingerichtet; ist keiner eingerichtet, nur protokollieren.
    Fällt ein Kanal aus, gilt der Alarm als gemeldet, wenn ihn ein anderer Kanal zugestellt hat (Fehler im
    Protokoll); scheitern alle, wird beim nächsten Lauf erneut gesendet. Liefert, was zu melden war.
    """
    end_unwatched(conn, cfg, now)
    findings = evaluate(conn, cfg, now)
    note = update_state(conn, findings, now, cfg.alerts.reminder_hours)
    channels = [
        (name, kinds, fn)
        for name, kinds, fn in (
            ("mail", cfg.alerts.mail_kinds, send),
            ("teams", cfg.alerts.teams_kinds, teams),
        )
        if fn is not None
    ]
    if not channels:
        out = note.only(cfg.alerts.mail_kinds)
        if out.empty:
            log.info("Alarme: %d aktiv, nichts zu melden", len(findings))
            return out
        log.warning(
            "Mail nicht eingerichtet – Alarm nur im Protokoll:\n%s\n%s", out.subject(), out.body(cfg.tz)
        )
        mark_sent(conn, out, now, "log")
        return out
    parts: list[Notification] = []
    for name, kinds, fn in channels:
        part = note.for_channel(name, kinds)
        if part.empty:
            continue
        parts.append(part)
        try:
            fn(part.subject(), part.body(cfg.tz))
        except Exception:
            # last_sent_ts bleibt -> kommt beim nächsten Lauf erneut, sofern kein anderer Kanal zugestellt hat
            log.exception("%s-Meldung nicht gesendet: %s", CHANNEL_LABELS[name], part.subject())
            continue
        mark_sent(conn, part, now, name)
    if not parts:
        log.info("Alarme: %d aktiv, nichts zu melden", len(findings))
    return _merge(parts)
