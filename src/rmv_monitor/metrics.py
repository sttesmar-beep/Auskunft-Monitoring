"""Kennzahlen – an genau einer Stelle berechnet, von Dashboard und Alarmregeln gemeinsam genutzt.

Echtzeitquote = Fahrten mit Prognose / nicht ausgefallene Fahrten.
- Ausgeblendete Betreiber (operators.py) zählen nirgends mit – auch nicht in Alarmen. trip_states und
  stop_runs filtern sie selbst (Standard); das Dashboard kann sie mit OpFilter wieder zeigen und nach
  rms-RBL filtern.
- Gezählt werden nur Beobachtungen, deren Sollzeit 0 … horizon_min Minuten nach der Messung liegt.
- Je Fahrt (trip_id, Abfahrtsort, Sollzeit) zählt der **beste Zustand** über alle Messungen:
  Prognose jemals vorhanden → mit Echtzeit. Ausfall jemals gemeldet → ausgefallen (nicht im Nenner).
"""

from __future__ import annotations

import heapq
import json
import math
import re
import sqlite3
import sys
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from rmv_monitor import operators
from rmv_monitor.db import from_db_ts, to_db_ts

UNKNOWN = "(unbekannt)"
NET_SOURCES = ("net", "direct")  # Datenabruf (JSON): im Browser mitgeschnitten bzw. direkt abgefragt


@dataclass(frozen=True, slots=True)  # slots: viele hunderttausend Stück im Zwischenspeicher des Dashboards
class TripState:
    trip_id: str
    from_stop: str
    planned: datetime
    stop_id: str
    line: str
    direction: str
    operator: str
    has_rt: bool
    cancelled: bool
    max_abs_delay: int | None
    source: str


@dataclass(frozen=True)
class QuoteRow:
    key: str
    trips: int
    with_rt: int
    cancelled: int

    @property
    def eligible(self) -> int:
        return self.trips - self.cancelled

    @property
    def without_rt(self) -> int:
        return self.eligible - self.with_rt

    @property
    def quote(self) -> float | None:
        return self.with_rt / self.eligible if self.eligible else None


@dataclass(frozen=True)
class OpFilter:
    """Welche Betreiber zählen: `exclude` nie, `include` (falls gesetzt) nur diese."""

    exclude: frozenset[str] = frozenset()
    include: frozenset[str] | None = None

    def keep(self, operator: str) -> bool:
        return operator not in self.exclude and (self.include is None or operator in self.include)

    def params(self) -> tuple[str, str | None, str | None]:
        """Parameter für die SQL-Bedingung (NOT IN …, ? IS NULL OR IN …) als JSON-Listen."""
        inc = None if self.include is None else json.dumps(sorted(self.include), ensure_ascii=False)
        return json.dumps(sorted(self.exclude), ensure_ascii=False), inc, inc


def default_filter(conn: sqlite3.Connection) -> OpFilter:
    """Standard überall (Alarme, Lagebericht, Dashboard): ausgeblendete Betreiber weglassen."""
    return OpFilter(exclude=operators.hidden_names(conn))


def dashboard_filter(
    view: operators.OperatorView, rms_filter: str = operators.RMS_ALL, show_hidden: bool = False
) -> OpFilter:
    return OpFilter(exclude=frozenset() if show_hidden else view.hidden, include=view.allowed(rms_filter))


def line_label(line: str, operator: str) -> str:
    return f"{line} · {operator}" if operator else line


DIMENSIONS: dict[str, Callable[[TripState], str]] = {
    "stop": lambda s: s.from_stop or s.stop_id,
    "line": lambda s: line_label(s.line, s.operator),
    "operator": lambda s: s.operator or UNKNOWN,
    "query_stop": lambda s: s.stop_id,  # abgefragte Haltestelle (HAFAS-ID)
}


# Je Fahrt (trip_id, from_stop, planned) und Betreiber nur Kleinst-/Höchstwerte: deshalb lässt sich das
# Ergebnis aus Teilen (z. B. je Stunde der Messung) exakt zusammensetzen, wie in einer einzigen Abfrage
# (merge_trips).
# Der Betreiber gehört zur Gruppe, damit ein Filter auf Betreiber auch nachträglich genau wirkt.
_TRIP_SQL = """
    SELECT trip_id, from_stop, planned, operator,
           MIN(stop_id), MAX(line), MAX(direction), MAX(cancelled),
           MAX(CASE WHEN realtime IS NOT NULL AND cancelled = 0 THEN 1 ELSE 0 END),
           MAX(CASE WHEN realtime IS NOT NULL AND cancelled = 0 THEN ABS(delay_min) END),
           MIN(source)
    FROM departures
    WHERE run_ts >= ? AND run_ts < ? AND lead_min >= 0 AND lead_min <= ?
      AND operator NOT IN (SELECT value FROM json_each(?))
      AND (? IS NULL OR operator IN (SELECT value FROM json_each(?)))
    GROUP BY trip_id, from_stop, planned, operator
"""


@dataclass(frozen=True, slots=True)
class TripPart:
    """Teilergebnis von trip_states für einen Abschnitt der Messzeit, spaltenweise und mit geteilten Texten
    (wenig Speicher). Spalten wie _TRIP_SQL; zusammensetzen mit merge_trips. `first`/`last`: kleinste und
    größte Sollzeit (Text wie in der Datenbank) – welche Sollzeiten das Teil überhaupt betrifft."""

    columns: tuple[tuple[Any, ...], ...]
    first: str = ""
    last: str = ""

    def __len__(self) -> int:
        return len(self.columns[0]) if self.columns else 0

    def touches(self, lo: str, hi: str) -> bool:
        """Enthält das Teil Fahrten mit lo <= Sollzeit < hi?"""
        return bool(self.columns) and self.last >= lo and self.first < hi


def trip_part(
    conn: sqlite3.Connection, since: datetime, until: datetime, horizon_min: int, ops: OpFilter
) -> TripPart:
    """Fahrten (je Betreiber) aus Messungen mit since <= Messzeit < until."""
    intern = sys.intern
    rows = [
        tuple(intern(v) if isinstance(v, str) else v for v in r)
        for r in conn.execute(_TRIP_SQL, (to_db_ts(since), to_db_ts(until), horizon_min, *ops.params()))
    ]
    if not rows:
        return TripPart(())
    columns = tuple(zip(*rows, strict=True))
    return TripPart(columns, min(columns[2]), max(columns[2]))


def _low(a: Any, b: Any) -> Any:  # MIN wie SQL: leere Werte zählen nicht
    return b if a is None else a if b is None or a <= b else b


def _high(a: Any, b: Any) -> Any:  # MAX wie SQL
    return b if a is None else a if b is None or a >= b else b


def _trip_order(item: tuple[tuple[str, str, str], Any]) -> tuple[str, str, str]:
    trip_id, from_stop, planned = item[0]
    return (planned, trip_id, from_stop)  # wie ORDER BY planned, trip_id, from_stop


def merge_part(
    parts: Iterable[TripPart], ops: OpFilter, lo: str = "", hi: str = "\uffff"
) -> tuple[list[TripState], bool]:
    """Wie merge_trips, nur Fahrten mit lo <= Sollzeit < hi (Text wie in der Datenbank); zusätzlich, ob eine
    Fahrt mehrere Betreiber hatte (dann wirkt ein Betreiberfilter nicht einfach auf das Ergebnis)."""
    acc: dict[tuple[str, str, str], list[Any]] = {}
    mixed = False
    for part in parts:
        if not part.touches(lo, hi):
            continue
        for trip_id, from_stop, planned, op, stop_id, line, direction, canc, rt, delay, source in zip(
            *part.columns, strict=True
        ):
            if not (lo <= planned < hi and ops.keep(op)):
                continue
            key = (trip_id, from_stop, planned)
            a = acc.get(key)
            if a is None:
                acc[key] = [stop_id, line, direction, op, canc, rt, delay, source]
            else:
                mixed = mixed or a[3] != op
                a[0] = _low(a[0], stop_id)
                a[1] = _high(a[1], line)
                a[2] = _high(a[2], direction)
                a[3] = _high(a[3], op)
                a[4] = _high(a[4], canc)
                a[5] = _high(a[5], rt)
                a[6] = _high(a[6], delay)
                a[7] = _low(a[7], source)
    when: dict[str, datetime] = {}  # gleiche Sollzeit = ein gemeinsames Objekt
    out = []
    for (trip_id, from_stop, planned), a in sorted(acc.items(), key=_trip_order):
        at = when.get(planned)
        if at is None:
            at = when[planned] = from_db_ts(planned)
        out.append(
            TripState(
                trip_id=trip_id,
                from_stop=from_stop,
                planned=at,
                stop_id=a[0],
                line=a[1],
                direction=a[2],
                operator=a[3],
                has_rt=bool(a[5]),
                cancelled=bool(a[4]),
                max_abs_delay=a[6],
                source=a[7],
            )
        )
    return out, mixed


def merge_trips(parts: Iterable[TripPart], ops: OpFilter) -> list[TripState]:
    """Teile zu Fahrten mit ihrem besten Zustand zusammensetzen – gleiches Ergebnis wie eine Abfrage über den
    ganzen Zeitraum (Text-Reihenfolge wie SQLite: Unicode-Codepunkte = Bytes in UTF-8)."""
    return merge_part(parts, ops)[0]


def trip_states(
    conn: sqlite3.Connection,
    since: datetime,
    until: datetime,
    horizon_min: int,
    ops: OpFilter | None = None,
) -> list[TripState]:
    """Fahrten mit ihrem besten Zustand; ohne `ops` ohne ausgeblendete Betreiber. Eine Abfrage (am schnellsten
    für einmalige Rechnungen, z. B. Alarme); das Dashboard setzt dasselbe Ergebnis aus Stunden zusammen
    (trip_part/merge_part, Test prüft die Gleichheit)."""
    ops = default_filter(conn) if ops is None else ops
    rows = conn.execute(
        """
        SELECT trip_id, from_stop, planned,
               MIN(stop_id) AS stop_id, MAX(line) AS line, MAX(direction) AS direction,
               MAX(operator) AS operator,
               MAX(cancelled) AS cancelled,
               MAX(CASE WHEN realtime IS NOT NULL AND cancelled = 0 THEN 1 ELSE 0 END) AS has_rt,
               MAX(CASE WHEN realtime IS NOT NULL AND cancelled = 0 THEN ABS(delay_min) END) AS max_abs_delay,
               MIN(source) AS source
        FROM departures
        WHERE run_ts >= ? AND run_ts < ? AND lead_min >= 0 AND lead_min <= ?
          AND operator NOT IN (SELECT value FROM json_each(?))
          AND (? IS NULL OR operator IN (SELECT value FROM json_each(?)))
        GROUP BY trip_id, from_stop, planned
        ORDER BY planned, trip_id, from_stop
        """,
        (to_db_ts(since), to_db_ts(until), horizon_min, *ops.params()),
    ).fetchall()
    return [
        TripState(
            trip_id=r["trip_id"],
            from_stop=r["from_stop"],
            planned=from_db_ts(r["planned"]),
            stop_id=r["stop_id"],
            line=r["line"],
            direction=r["direction"],
            operator=r["operator"],
            has_rt=bool(r["has_rt"]),
            cancelled=bool(r["cancelled"]),
            max_abs_delay=r["max_abs_delay"],
            source=r["source"],
        )
        for r in rows
    ]


def summarize(key: str, states: Iterable[TripState]) -> QuoteRow:
    trips = with_rt = cancelled = 0
    for s in states:
        trips += 1
        if s.cancelled:
            cancelled += 1
        elif s.has_rt:
            with_rt += 1
    return QuoteRow(key=key, trips=trips, with_rt=with_rt, cancelled=cancelled)


def _sort_key(r: QuoteRow) -> tuple[float, str]:
    return (r.quote if r.quote is not None else 2.0, r.key)


def quote_by(states: Iterable[TripState], dimension: str) -> list[QuoteRow]:
    """Quote je Haltestelle ('stop'), Linie ('line') oder Betreiber ('operator'), schlechteste zuerst."""
    key_fn = DIMENSIONS[dimension]
    groups: dict[str, list[TripState]] = defaultdict(list)
    for s in states:
        groups[key_fn(s)].append(s)
    return sorted((summarize(k, v) for k, v in groups.items()), key=_sort_key)


def first_seen(states: Iterable[TripState], dimension: str) -> dict[str, datetime]:
    """Früheste Sollzeit je Linie/Haltestelle/Betreiber in den geladenen Fahrten (= seit wann beobachtet)."""
    key_fn = DIMENSIONS[dimension]
    out: dict[str, datetime] = {}
    for s in states:
        k = key_fn(s)
        if k not in out or s.planned < out[k]:
            out[k] = s.planned
    return out


# Hinweise „seit N Tagen …“: die Linie muss schon am ersten Tag des Zeitraums vorkommen, sonst ist sie zu
# neu für eine Aussage (neue Haltestelle/Linie). Ein Tag Spielraum für Linien, die nicht täglich fahren.
OBSERVED_SLACK = timedelta(days=1)


def observed_whole_period(first: datetime | None, since: datetime) -> bool:
    return first is not None and first <= since + OBSERVED_SLACK


def overall(states: Iterable[TripState]) -> QuoteRow:
    return summarize("gesamt", states)


def timeseries(
    states: Iterable[TripState], tz: ZoneInfo, bucket: str = "day", dimension: str | None = None
) -> list[tuple[datetime, str, QuoteRow]]:
    """Quote je Zeitabschnitt (Sollzeit, lokale Zeit); bucket = 'day' oder 'hour'."""
    key_fn = DIMENSIONS[dimension] if dimension else (lambda _s: "gesamt")
    groups: dict[tuple[datetime, str], list[TripState]] = defaultdict(list)
    for s in states:
        local = s.planned.astimezone(tz)
        start = local.replace(minute=0, second=0, microsecond=0)
        if bucket == "day":
            start = start.replace(hour=0)
        groups[(start, key_fn(s))].append(s)
    return [(b, k, summarize(k, v)) for (b, k), v in sorted(groups.items())]


@dataclass(frozen=True)
class RtStreak:
    """Messungen einer Linie/eines Betreibers über **alle** Haltestellen seit der letzten Prognose."""

    last_rt: datetime | None  # letzte Beobachtung mit Prognose (None = keine im Zeitraum)
    first: datetime | None  # erste Beobachtung ohne Prognose danach (None = seitdem nichts beobachtet)
    last_obs: datetime  # letzte Beobachtung überhaupt
    trips: int  # verschiedene Fahrten ohne Prognose seit last_rt
    stops: int  # an so vielen abgefragten Haltestellen


def rt_streaks(
    conn: sqlite3.Connection, since: datetime, until: datetime, horizon_min: int, dimension: str
) -> dict[str, RtStreak]:
    """Je Linie ('line') oder Betreiber ('operator'): seit wann keine Prognose, über alle Haltestellen.

    Grundlage für „Ausfall Echtzeit“. Ausgefallene Fahrten zählen nicht; gezählt wird nur im Horizont.
    """
    if dimension not in ("line", "operator"):
        raise ValueError(dimension)
    ops = default_filter(conn)  # ausgeblendete Betreiber: kein Ausfall-Alarm
    rows = conn.execute(
        """
        SELECT run_ts, stop_id, trip_id, from_stop, planned, line, operator,
               CASE WHEN realtime IS NOT NULL THEN 1 ELSE 0 END AS rt
        FROM departures
        WHERE run_ts >= ? AND run_ts <= ? AND lead_min >= 0 AND lead_min <= ? AND cancelled = 0
          AND operator NOT IN (SELECT value FROM json_each(?))
          AND (? IS NULL OR operator IN (SELECT value FROM json_each(?)))
        ORDER BY run_ts, id
        """,
        (to_db_ts(since), to_db_ts(until), horizon_min, *ops.params()),
    ).fetchall()
    last_rt: dict[str, datetime] = {}
    last_obs: dict[str, datetime] = {}
    open_: dict[str, list[tuple[datetime, str, tuple[str, str, str]]]] = defaultdict(list)
    for r in rows:
        key = line_label(r["line"], r["operator"]) if dimension == "line" else (r["operator"] or UNKNOWN)
        ts = from_db_ts(r["run_ts"])
        last_obs[key] = ts
        if r["rt"]:
            last_rt[key] = ts
            open_[key] = []
        else:
            open_[key].append((ts, r["stop_id"], (r["trip_id"], r["from_stop"], r["planned"])))
    out: dict[str, RtStreak] = {}
    for key in sorted(last_obs):
        obs = open_.get(key, [])
        out[key] = RtStreak(
            last_rt=last_rt.get(key),
            first=obs[0][0] if obs else None,
            last_obs=last_obs[key],
            trips=len({o[2] for o in obs}),
            stops=len({o[1] for o in obs}),
        )
    return out


def line_pairs(
    conn: sqlite3.Connection, since: datetime, until: datetime | None = None
) -> set[tuple[str, str]]:
    """(Linie, Betreiber), gemessen seit `since` (bis vor `until`)."""
    end = to_db_ts(until) if until else "9999"  # Text-Obergrenze: Index bleibt nach oben begrenzt
    rows = conn.execute(
        "SELECT DISTINCT line, operator FROM departures WHERE run_ts >= ? AND run_ts < ?",
        (to_db_ts(since), end),
    )
    return {(r[0], r[1]) for r in rows}


def line_choices(pairs: Iterable[tuple[str, str]], ops: OpFilter) -> list[str]:
    """Auswahl „Linie · Betreiber“ (sortiert) aus line_pairs, ohne ausgefilterte Betreiber."""
    return sorted({line_label(line, op) for line, op in pairs if ops.keep(op)})


def known_lines(conn: sqlite3.Connection, since: datetime) -> list[str]:
    """Linien (Schlüssel „Linie · Betreiber“), die seit `since` gemessen wurden – für die Auswahl."""
    return line_choices(line_pairs(conn, since), default_filter(conn))


def last_run_times(conn: sqlite3.Connection, since: datetime) -> dict[str, datetime]:
    """Letzte Messung je Haltestelle seit `since` (wie die letzte Zeile aus recent_runs, aber ohne alle zu
    laden)."""
    rows = conn.execute(
        "SELECT stop_id, MAX(run_ts) FROM runs WHERE run_ts >= ? GROUP BY stop_id ORDER BY stop_id",
        (to_db_ts(since),),
    )
    return {r[0]: from_db_ts(r[1]) for r in rows}


@dataclass(frozen=True)
class RunStatus:
    stop_id: str
    run_ts: datetime
    ok: bool
    source: str | None
    n_departures: int
    error: str | None


def recent_runs(conn: sqlite3.Connection, since: datetime) -> list[RunStatus]:
    rows = conn.execute(
        "SELECT stop_id, run_ts, ok, source, n_departures, error FROM runs WHERE run_ts >= ? "
        "ORDER BY run_ts, id",
        (to_db_ts(since),),
    ).fetchall()
    return [
        RunStatus(
            r["stop_id"], from_db_ts(r["run_ts"]), bool(r["ok"]), r["source"], r["n_departures"], r["error"]
        )
        for r in rows
    ]


@dataclass(frozen=True)
class StopRun:
    """Eine Messung einer abgefragten Haltestelle aus Tafel-Sicht.

    Gezählt werden **alle** Abfahrten der Tafel, unabhängig vom Horizont: Frage ist hier nur,
    ob überhaupt eine Prognose angezeigt wird (läuft das Echtzeitsystem im Hintergrund?).
    """

    run_id: int
    stop_id: str
    run_ts: datetime
    ok: bool
    error: str | None
    departures: int  # nicht ausgefallen
    with_rt: int
    cancelled: int

    @property
    def rt_share(self) -> float | None:
        """Anteil der (nicht ausgefallenen) Abfahrten mit Prognose; None ohne Abfahrten."""
        return self.with_rt / self.departures if self.departures else None


def stop_runs(
    conn: sqlite3.Connection,
    since: datetime,
    ops: OpFilter | None = None,
    skip_lines: Iterable[str] = (),
) -> dict[str, list[StopRun]]:
    """Je abgefragter Haltestelle (stop_id) ihre Messungen seit `since`, älteste zuerst.

    Abfahrten zählen ohne ausgeblendete Betreiber (bzw. nach `ops`) und ohne die Linien `skip_lines`
    („Linie · Betreiber“, z. B. bekannt ohne Echtzeit); die Messung selbst bleibt.
    """
    ops = default_filter(conn) if ops is None else ops
    skip = json.dumps(sorted(skip_lines), ensure_ascii=False)
    rows = conn.execute(
        """
        SELECT r.id, r.stop_id, r.run_ts, r.ok, r.error,
               COALESCE(SUM(CASE WHEN d.cancelled = 0 THEN 1 ELSE 0 END), 0) AS departures,
               COALESCE(SUM(CASE WHEN d.cancelled = 0 AND d.realtime IS NOT NULL THEN 1 ELSE 0 END), 0)
                   AS with_rt,
               COALESCE(SUM(CASE WHEN d.cancelled = 1 THEN 1 ELSE 0 END), 0) AS cancelled
        FROM runs r LEFT JOIN departures d ON d.run_id = r.id
             AND d.operator NOT IN (SELECT value FROM json_each(?))
             AND (? IS NULL OR d.operator IN (SELECT value FROM json_each(?)))
             AND (CASE WHEN d.operator = '' THEN d.line ELSE d.line || ' · ' || d.operator END)
                 NOT IN (SELECT value FROM json_each(?))
        WHERE r.run_ts >= ?
        GROUP BY r.id
        ORDER BY r.stop_id, r.run_ts, r.id
        """,
        (*ops.params(), skip, to_db_ts(since)),
    ).fetchall()
    out: dict[str, list[StopRun]] = defaultdict(list)
    for r in rows:
        out[r["stop_id"]].append(
            StopRun(
                run_id=r["id"],
                stop_id=r["stop_id"],
                run_ts=from_db_ts(r["run_ts"]),
                ok=bool(r["ok"]),
                error=r["error"],
                departures=int(r["departures"]),
                with_rt=int(r["with_rt"]),
                cancelled=int(r["cancelled"]),
            )
        )
    return dict(out)


@dataclass(frozen=True)
class LineElsewhere:
    """Linie an einer Haltestelle und dieselbe Linie (Nummer + Betreiber) an den anderen Haltestellen."""

    key: str  # „Linie · Betreiber“
    here: QuoteRow
    elsewhere: QuoteRow


def lines_elsewhere(states: Iterable[TripState], stop_id: str, since: datetime) -> list[LineElsewhere]:
    """Je Linie an der abgefragten Haltestelle `stop_id` (Fahrten ab `since`): ihre Quote dort und an allen
    anderen Haltestellen im ganzen Zeitraum der `states` – „noch nie Echtzeit“ oder „anderswo x %“."""
    key_fn = DIMENSIONS["line"]
    here: dict[str, list[TripState]] = defaultdict(list)
    other: dict[str, list[TripState]] = defaultdict(list)
    for s in states:
        if s.stop_id == stop_id:
            if s.planned >= since:
                here[key_fn(s)].append(s)
        else:
            other[key_fn(s)].append(s)
    return [
        LineElsewhere(k, summarize(k, v), summarize(k, other.get(k, [])))
        for k, v in sorted(here.items(), key=lambda kv: name_key(kv[0]))
    ]


def rt_in_gaps(
    states: Iterable[TripState], operators: Iterable[str], lines: Iterable[tuple[str, str]]
) -> dict[tuple[str, str], QuoteRow]:
    """Quote je bekannter Lücke: Schlüssel (Betreiber, '') für ganze Betreiber, (Betreiber, Linie) für Linien;
    Lücken ohne Fahrten fehlen."""
    ops, pairs = set(operators), set(lines)
    groups: dict[tuple[str, str], list[TripState]] = defaultdict(list)
    for s in states:
        if s.operator in ops:
            groups[(s.operator, "")].append(s)
        if (s.line, s.operator) in pairs:
            groups[(s.operator, s.line)].append(s)
    return {k: summarize(" ".join(k), v) for k, v in sorted(groups.items())}


def counts_for_realtime(run: StopRun) -> bool:
    """Aussagekräftig für „Echtzeit da?“: Messung gelungen und mindestens eine nicht ausgefallene Abfahrt."""
    return run.ok and run.departures > 0


STATUS_LABELS = {
    "ok": "🟢 Echtzeit",
    "no_rt": "🔴 keine Echtzeit",
    "no_departures": "⚪ keine Abfahrten",
    "failed": "⚪ Messung gestört",
    "no_data": "⚪ noch keine Messung",
}
PENDING_LABEL = "⏳ wird eingerichtet"


def stop_status(run: StopRun | None) -> str:
    """Ampel einer Haltestelle nach ihrer letzten Messung.

    ok = mindestens eine Prognose, no_rt = Abfahrten, aber keine Prognose, no_departures = nur Ausfälle
    bzw. leere Tafel, failed = Messung fehlgeschlagen, no_data = noch keine Messung.
    """
    if run is None:
        return "no_data"
    if not run.ok:
        return "failed"
    if run.departures == 0:
        return "no_departures"
    return "ok" if run.with_rt else "no_rt"


def _last_runs(conn: sqlite3.Connection, since: datetime) -> dict[str, tuple[float, bool]]:
    """Dauer der letzten Messung je Haltestelle seit `since` (Sekunden) und ob sie direkt war."""
    rows = conn.execute(
        "SELECT r.stop_id, r.duration_s, r.source FROM runs r WHERE r.id IN "
        "(SELECT MAX(id) FROM runs WHERE run_ts >= ? GROUP BY stop_id) ORDER BY r.stop_id",
        (to_db_ts(since),),
    ).fetchall()
    return {r["stop_id"]: (r["duration_s"] or 0.0, r["source"] == "direct") for r in rows}


def cycle_estimate_s(
    conn: sqlite3.Connection, stop_ids: Iterable[str], pause_s: float, since: datetime, parallel: int = 1
) -> float | None:
    """Geschätzte Dauer einer Messrunde: letzte Messdauer je Haltestelle (seit `since`) + Pausen dazwischen,
    bei gleichzeitigen Abfragen auf die Stränge verteilt.

    Die Messdauer enthält bei mehreren Strängen auch das Warten auf die Startsperre; geteilt durch die
    Stränge ist das eine grobe Schätzung (die tatsächliche Dauer steht im Protokoll „Messrunde …“).
    None, wenn es seit `since` keine Messung dieser Haltestellen gibt.
    """
    ids = set(stop_ids)
    last = {sid: v for sid, v in _last_runs(conn, since).items() if sid in ids}
    if not last:
        return None
    direct = [d for d, is_direct in last.values() if is_direct]
    if not direct:
        lanes = max(min(parallel, len(ids)), 1)
        return round((sum(d for d, _ in last.values()) + pause_s * (len(ids) - lanes)) / lanes, 2)
    # Mischbetrieb: Browser-Stichprobe in Strängen, direkte Abfragen danach nacheinander mit Pause
    browser = [d for d, is_direct in last.values() if not is_direct]
    lanes = max(min(parallel, len(browser)), 1)
    n_direct = len(ids) - len(browser)  # noch nie gemessene zählen wie direkte
    return round(
        (sum(browser) + pause_s * max(len(browser) - lanes, 0)) / lanes
        + sum(direct) * n_direct / len(direct)
        + pause_s * n_direct,
        2,
    )


CYCLE_WARN_SHARE = 0.6  # ab diesem Anteil des Takts gelb (Grenze = Alarm „Messrunde zu lang“)


@dataclass(frozen=True)
class CycleLoad:
    """Auslastung des Messtakts: wie lange dauert eine Runde, wie viele Haltestellen passen noch hinein."""

    cycle_s: float  # geschätzte Messrunde (wie cycle_estimate_s)
    interval_s: float  # Messtakt
    stops: int  # abgefragte Haltestellen
    avg_stop_s: float  # Ø Dauer der letzten Messung je Haltestelle
    pause_s: float  # Pause zwischen zwei Haltestellen
    limit_share: float = 0.8  # Grenze als Anteil des Takts (= alerts.slow_cycle_share; aus → 100 %)
    parallel: int = 1  # gleichzeitige Abfragen (schedule.parallel)
    mixed: bool = False  # Mischbetrieb: weitere Haltestellen werden direkt (nacheinander) abgefragt

    @property
    def share(self) -> float:
        return self.cycle_s / self.interval_s

    @property
    def free_stops(self) -> int:
        """So viele Haltestellen passen noch hinein, bis die Runde die Grenze erreicht (nie negativ)."""
        lanes = 1 if self.mixed else max(self.parallel, 1)
        per_stop = max((self.avg_stop_s + self.pause_s) / lanes, 1.0)
        return max(int((self.limit_share * self.interval_s - self.cycle_s) // per_stop), 0)

    @property
    def level(self) -> str:
        """ok (unter 60 %), warn (bis zur Grenze), high (über der Grenze)."""
        if self.share > self.limit_share:
            return "high"
        return "warn" if self.share >= CYCLE_WARN_SHARE else "ok"


def cycle_load(
    conn: sqlite3.Connection,
    stop_ids: Iterable[str],
    pause_s: float,
    interval_min: int,
    limit_share: float,
    since: datetime,
    parallel: int = 1,
) -> CycleLoad | None:
    """Messrunde und freie Kapazität; None ohne Messung. limit_share 0 (Alarm aus) zählt als 100 %."""
    ids = set(stop_ids)
    cycle = cycle_estimate_s(conn, ids, pause_s, since, parallel)
    if cycle is None:
        return None
    last = {sid: v for sid, v in _last_runs(conn, since).items() if sid in ids}
    direct = [d for d, is_direct in last.values() if is_direct]
    durations = direct or [d for d, _ in last.values()]  # Mischbetrieb: neue Haltestellen kommen direkt dazu
    return CycleLoad(
        cycle_s=cycle,
        interval_s=interval_min * 60.0,
        stops=len(ids),
        avg_stop_s=round(sum(durations) / len(durations), 2),
        pause_s=pause_s,
        limit_share=limit_share or 1.0,
        parallel=parallel,
        mixed=bool(direct),
    )


def mean_durations(conn: sqlite3.Connection, since: datetime) -> dict[str, float]:
    """Ø Messdauer je Haltestelle (Sekunden) seit `since`."""
    rows = conn.execute(
        "SELECT stop_id, AVG(duration_s) AS avg_s FROM runs WHERE run_ts >= ? AND duration_s IS NOT NULL "
        "GROUP BY stop_id ORDER BY stop_id",
        (to_db_ts(since),),
    ).fetchall()
    return {r["stop_id"]: round(r["avg_s"], 1) for r in rows}


def window(now: datetime, days: float) -> tuple[datetime, datetime]:
    return now - timedelta(days=days), now + timedelta(seconds=1)


GROUP_WINDOW = timedelta(minutes=60)  # Waben Betreiber/ITCS: Fahrten der letzten 60 min
GROUP_SEEN = timedelta(days=1)  # Haltestellen, an denen der Betreiber in den letzten 24 h vorkam


@dataclass(frozen=True)
class GroupLight:
    """Eine Wabe für einen Betreiber oder ein ITCS-System, mit Zustand je Haltestelle (grün/rot/grau)."""

    key: str
    status: str  # ok / no_rt / no_data – wie bei den Haltestellen
    trips: int  # nicht ausgefallene Fahrten in den letzten 60 min
    with_rt: int
    stops: tuple[tuple[str, str], ...]  # (Haltestelle, ok / no_rt / no_data), sortiert

    @property
    def share(self) -> float | None:
        return self.with_rt / self.trips if self.trips else None

    def count(self, status: str) -> int:
        return sum(1 for _, s in self.stops if s == status)


def group_lights(
    recent: Iterable[TripState],
    seen: Iterable[TripState],
    key_fn: Callable[[TripState], str],
    order: Callable[[str], Any] | None = None,
) -> list[GroupLight]:
    """Waben je Gruppe (Betreiber oder ITCS-System).

    `recent`: Fahrten der letzten 60 min, `seen`: der letzten 24 h (beide schon gefiltert). Haltestelle =
    abgefragte Haltestelle. Je Haltestelle: grün = mindestens eine Fahrt mit Prognose, rot = Fahrten, aber
    keine mit Prognose, grau = in 24 h gesehen, in 60 min keine (nicht ausgefallene) Fahrt.
    """
    stops_seen: dict[str, set[str]] = defaultdict(set)
    for s in seen:
        stops_seen[key_fn(s)].add(s.stop_id)
    per_stop: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0])  # [Fahrten, mit Prognose]
    for s in recent:
        key = key_fn(s)
        stops_seen[key].add(s.stop_id)
        if s.cancelled:
            continue
        cell = per_stop[(key, s.stop_id)]
        cell[0] += 1
        cell[1] += int(s.has_rt)
    out = []
    for key, stop_ids in stops_seen.items():
        states = []
        trips = with_rt = 0
        for stop_id in sorted(stop_ids):
            n, rt = per_stop.get((key, stop_id), (0, 0))
            trips += n
            with_rt += rt
            states.append((stop_id, "ok" if rt else "no_rt" if n else "no_data"))
        status = "ok" if with_rt else "no_rt" if trips else "no_data"
        out.append(GroupLight(key, status, trips, with_rt, tuple(states)))
    return sorted(out, key=lambda g: order(g.key) if order else (g.key.casefold(), g.key))


# Abdeckung (Seite „Abdeckung“): Wie gut erfassen die abgefragten Haltestellen Betreiber und ITCS-Systeme?
THIN_MIN_STOPS = 2  # „dünn“: an weniger Haltestellen gesehen …
THIN_MIN_TRIPS_PER_DAY = 30.0  # … oder weniger Fahrten je Tag
COVERAGE_DAYS = (1, 7, 14)


@dataclass(frozen=True)
class CoverageRow:
    """Abdeckung eines Betreibers oder ITCS-Systems im Zeitraum."""

    key: str
    stops: tuple[str, ...]  # abgefragte Haltestellen (HAFAS-ID), an denen er vorkam
    quote: QuoteRow
    per_day: float  # Fahrten je Tag (mit Ausfällen)
    hours: int  # Stunden des Tages (Sollzeit), in denen er vorkam (0–24)
    last_seen: datetime | None

    def thin(self, min_stops: int = THIN_MIN_STOPS, min_per_day: float = THIN_MIN_TRIPS_PER_DAY) -> bool:
        return len(self.stops) < min_stops or self.per_day < min_per_day


def coverage_by(
    states: Iterable[TripState],
    days: float,
    tz: ZoneInfo,
    keys: Callable[[TripState], Iterable[str]],
) -> list[CoverageRow]:
    """Abdeckung je Schlüssel; `keys` liefert je Fahrt keinen, einen oder mehrere Schlüssel (ITCS: ein
    Betreiber kann zu mehreren Systemen gehören und zählt dann bei jedem). Sortiert nach Schlüssel."""
    groups: dict[str, list[TripState]] = defaultdict(list)
    for s in states:
        for key in keys(s):
            groups[key].append(s)
    out = []
    for key in sorted(groups, key=lambda k: (k.casefold(), k)):
        items = groups[key]
        out.append(
            CoverageRow(
                key=key,
                stops=tuple(sorted({s.stop_id for s in items})),
                quote=summarize(key, items),
                per_day=len(items) / days if days > 0 else 0.0,
                hours=len({s.planned.astimezone(tz).hour for s in items}),
                last_seen=max(s.planned for s in items),
            )
        )
    return out


GAP_MAX_QUOTE = 0.2  # Lückenliste: Standard „geringe Echtzeit“ = höchstens 20 %


@dataclass(frozen=True)
class GapRow:
    """Betreiber (line = "") oder Linie eines Betreibers ohne bzw. mit geringer Echtzeit (Lückenliste)."""

    operator: str
    line: str
    coverage: CoverageRow


def realtime_gaps(
    states: Iterable[TripState], days: float, tz: ZoneInfo, max_quote: float = GAP_MAX_QUOTE
) -> list[GapRow]:
    """Betreiber und Linien (Nummer + Betreiber) mit Echtzeitquote höchstens `max_quote` (ohne Fahrten
    ohne Ausfall: keine Aussage, fehlen). Linien eines Betreibers, der selbst in der Liste steht, kommen
    ebenfalls vor (für Rückfragen je Linie). Sortiert: Betreiber, dann seine Linien (Telefonbuch)."""
    items = list(states)
    out: list[GapRow] = []
    by_op = {r.key: r for r in operator_coverage(items, days, tz)}
    by_line = coverage_by(items, days, tz, lambda s: (json.dumps([s.operator, s.line], ensure_ascii=False),))
    lines: dict[str, list[GapRow]] = defaultdict(list)
    for row in by_line:
        op, line = json.loads(row.key)
        q = row.quote.quote
        if q is not None and q <= max_quote:
            lines[op].append(GapRow(op, line, replace(row, key=line_label(line, op))))
    for op in sorted(set(lines) | set(by_op), key=name_key):
        found = by_op.get(op)
        q = found.quote.quote if found else None
        if found is not None and q is not None and q <= max_quote:
            out.append(GapRow(op, "", found))
        out.extend(sorted(lines.get(op, []), key=lambda g: name_key(g.line)))
    return out


def first_days(conn: sqlite3.Connection) -> dict[str, date]:
    """Erster Tag mit Fahrten je Betreiber laut Tageswerten (bleiben nach dem Löschen alter Messdaten)."""
    rows = conn.execute(
        "SELECT operator, MIN(day) FROM daily_stats WHERE trips > 0 GROUP BY operator ORDER BY operator"
    )
    return {r[0]: date.fromisoformat(r[1]) for r in rows}


def operator_coverage(states: Iterable[TripState], days: float, tz: ZoneInfo) -> list[CoverageRow]:
    key_fn = DIMENSIONS["operator"]
    return coverage_by(states, days, tz, lambda s: (key_fn(s),))


@dataclass(frozen=True)
class StopCoverage:
    """Beitrag einer abgefragten Haltestelle zur Abdeckung der Betreiber."""

    stop_id: str
    operators: tuple[str, ...]
    quote: QuoteRow
    per_day: float
    only_here: tuple[str, ...]  # Betreiber, die nur hier vorkamen (Haltestelle unverzichtbar)
    covered_by: tuple[str, ...]  # andere Haltestellen, die jede für sich alle Betreiber von hier erfassen
    lines: int = 0  # verschiedene Linien (Betreiber + Liniennummer)
    lines_only_here: int = 0  # davon nur an dieser abgefragten Haltestelle gesehen


def stop_coverage(states: Iterable[TripState], days: float, stop_ids: Iterable[str]) -> list[StopCoverage]:
    """Je abgefragter Haltestelle (auch ohne Fahrten): Betreiber, die nur hier vorkommen, und Haltestellen,
    die dieselben Betreiber vollständig abdecken (Kandidat zum Einsparen). Sortiert nach HAFAS-ID."""
    key_fn = DIMENSIONS["operator"]
    per_stop: dict[str, list[TripState]] = defaultdict(list)
    for s in states:
        per_stop[s.stop_id].append(s)
    ops_at = {sid: {key_fn(s) for s in items} for sid, items in per_stop.items()}
    where: dict[str, set[str]] = defaultdict(set)
    for sid, ops in ops_at.items():
        for op in ops:
            where[op].add(sid)
    lines_at = {sid: {(s.operator, norm_line(s.line)) for s in items} for sid, items in per_stop.items()}
    line_where: dict[tuple[str, str], set[str]] = defaultdict(set)
    for sid, keys in lines_at.items():
        for k in keys:
            line_where[k].add(sid)
    out = []
    for sid in sorted(set(stop_ids) | set(per_stop)):
        ops = ops_at.get(sid, set())
        items = per_stop.get(sid, [])
        others = sorted(o for o, o_ops in ops_at.items() if o != sid and ops and ops <= o_ops)
        out.append(
            StopCoverage(
                stop_id=sid,
                operators=tuple(sorted(ops, key=lambda k: (k.casefold(), k))),
                quote=summarize(sid, items),
                per_day=len(items) / days if days > 0 else 0.0,
                only_here=tuple(
                    sorted((op for op in ops if where[op] == {sid}), key=lambda k: (k.casefold(), k))
                ),
                covered_by=tuple(others),
                lines=len(lines_at.get(sid, ())),
                lines_only_here=sum(1 for k in lines_at.get(sid, ()) if line_where[k] == {sid}),
            )
        )
    return out


# Abdeckungsquote im RMV-Gebiet: Grundgesamtheit = Abfahrten laut Soll-Fahrplan am Stichtag (gtfs.py).
# „Betreiber gemessen“: Fahrplan-Betreiber, dessen Betreiber im Zeitraum an einer Haltestelle vorkam (ein
# Betreiber nutzt in seinem Gebiet in der Regel ein ITCS; seine Quote gilt dann auch, wo wir nicht messen).
# „Linie gesehen“: strenger, die Linie selbst kam im Zeitraum vor (Name ohne Verkehrsmittel verglichen).
_LEGAL_FORMS = frozenset(
    {"gmbh", "mbh", "ag", "kg", "co", "ohg", "gbr", "ug", "se", "ev", "haftungsbeschränkt", "kgaa"}
)
_LINE_PREFIX = re.compile(r"^(?:bus|str|tram|alt|ast|ruf)\s*(?=\S)", re.IGNORECASE)


def name_key(name: str) -> tuple[str, str]:
    """Sortierschlüssel für Namen wie im Telefonbuch: Ä bei A, ß wie ss, Groß/klein egal; eindeutig."""
    plain = "".join(c for c in unicodedata.normalize("NFKD", name) if not unicodedata.combining(c))
    return plain.casefold(), name


def norm_operator(name: str) -> str:
    """Betreibername zum Vergleichen: ohne Rechtsform, Satzzeichen, Groß-/Kleinschreibung."""
    text = re.sub(r"\be\.\s?k\.?", " ", name.casefold()).replace("&", " und ").replace("+", " ")
    tokens = re.sub(r"[^\w]+", " ", text).split()
    return " ".join(t for t in tokens if t not in _LEGAL_FORMS)


def norm_line(line: str) -> str:
    """Liniennummer zum Vergleichen: „Bus 50“, „BusGI-21“, „50“ -> „50“, „gi-21“."""
    return "".join(_LINE_PREFIX.sub("", line.strip()).casefold().split())


@dataclass(frozen=True)
class FeedShare:
    """Abfahrten laut Fahrplan und wie viele davon erfasst sind."""

    key: str
    departures: int
    op_covered: int  # Betreiber im Zeitraum gemessen
    line_covered: int  # Linie im Zeitraum gesehen

    @property
    def op_share(self) -> float | None:
        return self.op_covered / self.departures if self.departures else None

    @property
    def line_share(self) -> float | None:
        return self.line_covered / self.departures if self.departures else None


@dataclass(frozen=True)
class AgencyMatch:
    """Fahrplan-Betreiber -> Betreiber in der Auskunft."""

    agency: str
    operator: str | None  # None = keine Entsprechung
    manual: bool  # von Hand zugeordnet (sonst gleicher Name erkannt)
    ignored: bool  # von Hand „nicht zählen“
    via_lines: tuple[str, ...] = ()  # Betreiber der Auskunft, deren Linien im Fahrplan wiedergefunden wurden


@dataclass(frozen=True)
class LineCoverage:
    agency: str
    line: str
    operator: str | None
    departures: int
    measured: bool  # Betreiber gemessen
    seen: bool  # Linie gesehen


@dataclass(frozen=True)
class FeedCoverage:
    total: FeedShare
    districts: list[FeedShare]  # key = Kreisschlüssel, Reihenfolge wie übergeben
    agencies: list[tuple[AgencyMatch, FeedShare]]  # meiste Abfahrten zuerst
    lines: list[LineCoverage]  # meiste Abfahrten zuerst
    excluded: int  # Abfahrten nicht gezählt („nicht zählen“ oder ausgeblendeter Betreiber)


LINE_RADIUS_M = (
    300.0  # gemessener Abfahrtsort und Fahrplan-Haltestelle gelten bis zu diesem Abstand als gleich
)


def _distance_m(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    """Abstand in Metern (flach gerechnet; genau genug für einige hundert Meter)."""
    dx = (lon2 - lon1) * 111_320.0 * math.cos(math.radians((lat1 + lat2) / 2))
    dy = (lat2 - lat1) * 110_540.0
    return math.hypot(dx, dy)


def line_operators(
    states: Iterable[TripState],
    places: dict[tuple[str, str], tuple[float, float]],
    stop_lines: Iterable[Any],
    radius_m: float = LINE_RADIUS_M,
) -> dict[tuple[str, str], frozenset[str]]:
    """Gemessene Linien im Fahrplan wiederfinden: Eine Fahrplan-Linie (agency, line) gilt als gesehen, wenn
    eine gemessene Fahrt mit derselben Liniennummer (norm_line) an einem Abfahrtsort im Umkreis `radius_m`
    einer Fahrplan-Haltestelle dieser Linie abfuhr. Ergebnis: Fahrplan-Linie -> Betreiber der Auskunft.
    `places`: (abgefragte Haltestelle, Abfahrtsort) -> (Länge, Breite); `stop_lines`: gtfs.StopLine."""
    seen: dict[tuple[str, str, str], set[str]] = defaultdict(
        set
    )  # (Haltestelle, Ort, norm. Linie) -> Betreiber
    for s in states:
        if s.operator and (s.stop_id, s.from_stop) in places:
            seen[(s.stop_id, s.from_stop, norm_line(s.line))].add(s.operator)
    if not seen:
        return {}
    by_line: dict[str, list[Any]] = defaultdict(list)
    for sl in stop_lines:
        by_line[norm_line(sl.line)].append(sl)
    deg = radius_m / 110_000.0  # Vorfilter (Breite; Länge großzügig mit Faktor 2)
    out: dict[tuple[str, str], set[str]] = defaultdict(set)
    for (stop_id, name, line), ops in seen.items():
        lon, lat = places[(stop_id, name)]
        for sl in by_line.get(line, ()):
            if (
                abs(sl.lat - lat) <= deg
                and abs(sl.lon - lon) <= 2 * deg
                and (_distance_m(lon, lat, sl.lon, sl.lat) <= radius_m)
            ):
                out[(sl.agency, sl.line)] |= ops
    return {k: frozenset(v) for k, v in sorted(out.items())}


def match_agencies(
    agencies: Iterable[str],
    known: Iterable[str],
    manual: dict[str, str],
    ignore: str = "",
    line_ops: dict[tuple[str, str], frozenset[str]] | None = None,
) -> dict[str, AgencyMatch]:
    """Zuordnung: von Hand gepflegt geht vor, sonst gleicher Name (normiert; bei mehreren Treffern der erste
    nach Alphabet), sonst der eine Betreiber, dessen Linien im Fahrplan wiedergefunden wurden
    (line_operators; bei mehreren keiner – Aufgabenträger wie traffiQ bündeln Linien mehrerer Betreiber)."""
    found: dict[str, set[str]] = defaultdict(set)
    for (agency, _line), ops in (line_ops or {}).items():
        found[agency] |= ops
    by_norm: dict[str, str] = {}
    for op in sorted(set(known), key=lambda k: (k.casefold(), k)):
        by_norm.setdefault(norm_operator(op), op)
    out = {}
    for agency in agencies:
        via = tuple(sorted(found.get(agency, ()), key=lambda k: (k.casefold(), k)))
        if agency in manual:
            op = manual[agency]
            out[agency] = AgencyMatch(agency, op if op != ignore else None, True, op == ignore, via)
        else:
            op_auto = by_norm.get(norm_operator(agency)) or (via[0] if len(via) == 1 else None)
            out[agency] = AgencyMatch(agency, op_auto, False, False, via)
    return out


def feed_coverage(
    volume: Iterable[Any],
    matches: dict[str, AgencyMatch],
    states: Iterable[TripState],
    excluded_ops: frozenset[str],
    districts: Iterable[str],
    line_ops: dict[tuple[str, str], frozenset[str]] | None = None,
) -> FeedCoverage:
    """Abdeckungsquote je Kreis, Fahrplan-Betreiber und Linie. `volume`: gtfs.Volume (agency, line, district,
    departures); `states`: gemessene Fahrten im Zeitraum (ohne ausgeblendete Betreiber, wie angezeigt);
    `line_ops` aus line_operators über ALLE Fahrten: Linien, die nur ausgeblendete Betreiber fahren, zählen
    nicht zur Grundgesamtheit (wie ausgeblendete Fahrplan-Betreiber).

    Linie gesehen: im Fahrplan an einer gemessenen Haltestelle wiedergefunden (`line_ops` aus line_operators)
    oder – bei zugeordnetem Betreiber – dieselbe Liniennummer gemessen. Alle Abfahrten der Linie im Gebiet
    zählen dann. Betreiber gemessen: Linie gesehen oder ihr (zugeordneter) Betreiber kam im Zeitraum vor."""
    geo = line_ops or {}
    seen_ops: set[str] = set()
    seen_lines: set[tuple[str, str]] = set()
    for s in states:
        seen_ops.add(s.operator)
        seen_lines.add((s.operator, norm_line(s.line)))
    per_district: dict[str, list[int]] = {d: [0, 0, 0] for d in districts}
    per_agency: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
    per_line: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0, 0])
    excluded = 0
    for v in volume:
        m = matches.get(v.agency) or AgencyMatch(v.agency, None, False, False)
        line_by = geo.get((v.agency, v.line), frozenset())
        if (
            m.ignored
            or (m.operator is not None and m.operator in excluded_ops)
            or (line_by and line_by <= excluded_ops)
        ):
            excluded += v.departures
            continue
        op_seen = m.operator is not None and m.operator in seen_ops
        seen = (v.agency, v.line) in geo or (op_seen and (m.operator, norm_line(v.line)) in seen_lines)
        measured = seen or op_seen
        add = (v.departures, v.departures if measured else 0, v.departures if seen else 0)
        for cell in (
            per_district.setdefault(v.district, [0, 0, 0]),
            per_agency[v.agency],
            per_line[(v.agency, v.line)],
        ):
            for i, n in enumerate(add):
                cell[i] += n

    def share(key: str, c: list[int]) -> FeedShare:
        return FeedShare(key, c[0], c[1], c[2])

    total = share("RMV-Gebiet", [sum(c[i] for c in per_district.values()) for i in range(3)])
    agencies = sorted(
        ((matches.get(a) or AgencyMatch(a, None, False, False), share(a, c)) for a, c in per_agency.items()),
        key=lambda t: (-t[1].departures, t[0].agency.casefold(), t[0].agency),
    )
    lines = sorted(
        (
            LineCoverage(
                agency=a,
                line=ln,
                operator=", ".join(sorted(geo[(a, ln)], key=lambda k: (k.casefold(), k)))
                if (a, ln) in geo
                else (matches.get(a) or AgencyMatch(a, None, False, False)).operator,
                departures=c[0],
                measured=c[1] > 0,
                seen=c[2] > 0,
            )
            for (a, ln), c in per_line.items()
        ),
        key=lambda r: (-r.departures, r.agency.casefold(), r.line.casefold(), r.agency, r.line),
    )
    return FeedCoverage(
        total=total,
        districts=[share(d, c) for d, c in per_district.items()],
        agencies=agencies,
        lines=lines,
        excluded=excluded,
    )


# --- Haltestellen tauschen: was lässt sich weglassen, was bringt eine neue Haltestelle ---


def spare_stops(states: Iterable[TripState], order: Iterable[str]) -> list[str]:
    """Haltestellen, die man **gemeinsam** weglassen kann, ohne einen Betreiber oder eine Linie zu verlieren.
    Geprüft in der Reihenfolge `order` (z. B. längste Messdauer zuerst); jede weggelassene zählt für die
    folgenden nicht mehr mit. Einzeln „nichts Eigenes“ reicht nicht: zwei Haltestellen können sich
    gegenseitig abdecken."""
    have: dict[str, set[tuple[str, str]]] = defaultdict(set)  # Haltestelle -> Betreiber und Linien
    for s in states:
        have[s.stop_id] |= {("", s.operator), (s.operator, norm_line(s.line))}
    count: Counter[tuple[str, str]] = Counter(k for keys in have.values() for k in keys)
    out = []
    for sid in order:
        keys = have.get(sid)
        if not keys or any(count[k] < 2 for k in keys):
            continue
        out.append(sid)
        count.subtract(keys)
    return out


@dataclass(frozen=True)
class Gap:
    """Betreiber oder ITCS, der noch nie oder nur dünn gemessen wird (Ziel für eine neue Haltestelle)."""

    stops: int  # abgefragte Haltestellen, an denen er vorkam (0 = nie gemessen)
    per_day: float  # gemessene Fahrten je Tag
    rms: bool  # rms-RBL (im Haus): zuerst


@dataclass(frozen=True)
class SuggestGoals:
    """Was eine neue Haltestelle für gültige Daten bringen soll (Seite „Abdeckung“, Abschnitt 4)."""

    targets: dict[tuple[str, str], tuple[str, ...]]  # (Fahrplan-Betreiber, Linie) -> Betreiber/ITCS
    gaps: dict[str, Gap]  # nur Ziele, die nie oder dünn gemessen werden
    min_stops: int = THIN_MIN_STOPS
    min_per_day: float = THIN_MIN_TRIPS_PER_DAY


@dataclass(frozen=True)
class StopSuggestion:
    """Fahrplan-Haltestelle: was sie gegenüber den Messungen (und den Vorschlägen davor) dazubringt."""

    name: str
    district: str
    new_lines: tuple[tuple[str, str], ...]  # (Fahrplan-Betreiber, Linie), noch von keinem Vorschlag davor
    departures: int  # Abfahrten/Tag dieser Linien im ganzen Gebiet (Gewicht, nicht nur an dieser Haltestelle)
    new_targets: tuple[str, ...] = ()  # Betreiber/ITCS, die hier erstmals gemessen würden (rms-RBL zuerst)
    thin_targets: tuple[str, ...] = ()  # dünne Betreiber/ITCS, die hier einen Messpunkt dazubekommen


SUGGEST_LIMIT = 50  # Top 50: als CSV herunterladbar (Symbol an der Tabelle)
SUGGEST_RADIUS_M = 200.0  # Steige im Umkreis gehören zur selben Abfahrtstafel
_NAME_JUNK = (
    re.compile(r"^[NV](?=[A-ZÄÖÜ][a-zäöüß])"),  # „NGießen“, „VLich“: Richtungskennung vorn (gtfs.de)
    re.compile(r"\s+[NV]xxx$"),  # „… Nxxx“: Platzhalter (nicht „… Nsteinbach“: wie „Nord“ nicht erkennbar)
    re.compile(r"\s*\(null\)"),
)


def clean_stop_name(name: str) -> str:
    """Name einer Fahrplan-Haltestelle ohne Platzhalter und Richtungskennung aus gtfs.de."""
    for pattern in _NAME_JUNK:
        name = pattern.sub("", name)
    return " ".join(name.split())


def suggest_stops(
    stop_lines: Iterable[Any],
    stop_names: Iterable[Any],
    unseen: dict[tuple[str, str], int],
    skip_names: Iterable[str] = (),
    district: str | None = None,
    limit: int = SUGGEST_LIMIT,
    radius_m: float = SUGGEST_RADIUS_M,
    skip_places: Iterable[tuple[float, float]] = (),
    goals: SuggestGoals | None = None,
) -> list[StopSuggestion]:
    """Neue Haltestellen, die die Messung am meisten verbessern. Eine Haltestelle = alle Steige mit demselben
    (bereinigten) Namen im Kreis; dazu zählen die Linien aller Steige im Umkreis `radius_m` um ihre Mitte (wie
    die Abfahrtstafel der Auskunft). Schrittweise: jeder Vorschlag zählt nur, was die Vorschläge davor nicht
    schon bringen.

    Rang ohne `goals`: neue Linien, dann deren Abfahrten. Mit `goals` (gültige Daten) zuerst: Betreiber/ITCS,
    die hier erstmals gemessen würden (rms-RBL zuerst), dann dünne, die einen Messpunkt dazubekommen (rms-RBL
    zuerst; dünn = weniger als `min_stops` Haltestellen oder weniger als `min_per_day` Fahrten – nach jedem
    Vorschlag mit dessen Abfahrten laut Fahrplan fortgeschrieben), dann neue Linien und Abfahrten.

    `unseen`: (Fahrplan-Betreiber, Linie) -> Abfahrten/Tag (aus feed_coverage, nur gezählte Linien);
    `stop_names`: gtfs.StopName; `stop_lines`: gtfs.StopLine (mit Abfahrten je Lage); schon abgefragt:
    `skip_names` (Namen, ohne Satzzeichen verglichen) und `skip_places` (gemessene Abfahrtsorte: nichts im
    Umkreis vorschlagen)."""

    def plain(name: str) -> str:
        return re.sub(r"[\W_]+", "", name_key(clean_stop_name(name))[0])

    targets = goals.targets if goals else {}
    skip = {plain(n) for n in skip_names}
    measured = list(skip_places)
    lines_at: dict[tuple[float, float], Counter[tuple[str, str]]] = defaultdict(Counter)
    for sl in stop_lines:
        key = (sl.agency, sl.line)
        if key in unseen or key in targets:
            lines_at[(sl.lon, sl.lat)][key] += sl.departures
    cell = radius_m / 110_000.0  # Raster in Grad; Nachbarn liegen in den 3×3 Zellen drumherum (Länge: 2×)
    grid: dict[tuple[int, int], list[tuple[float, float]]] = defaultdict(list)
    for lon, lat in lines_at:
        grid[(int(lon // (2 * cell)), int(lat // cell))].append((lon, lat))
    done: dict[tuple[int, int], list[tuple[float, float]]] = defaultdict(list)  # gemessene Orte, ebenso
    for lon, lat in measured:
        done[(int(lon // (2 * cell)), int(lat // cell))].append((lon, lat))

    def near(
        index: dict[tuple[int, int], list[tuple[float, float]]], lon: float, lat: float
    ) -> list[tuple[float, float]]:
        gx, gy = int(lon // (2 * cell)), int(lat // cell)
        return [
            c
            for dx in (-1, 0, 1)
            for dy in (-1, 0, 1)
            for c in index.get((gx + dx, gy + dy), ())
            if _distance_m(lon, lat, *c) <= radius_m
        ]

    groups: dict[tuple[str, str], list[tuple[float, float]]] = defaultdict(list)
    for n in stop_names:
        name = clean_stop_name(n.name)
        if name and plain(name) not in skip and (district is None or n.district == district):
            groups[(name, n.district)].append((n.lon, n.lat))
    candidates: dict[tuple[str, str], Counter[tuple[str, str]]] = {}  # Linie -> Abfahrten an diesem Ort
    for key, coords in groups.items():
        lon = sum(c[0] for c in coords) / len(coords)
        lat = sum(c[1] for c in coords) / len(coords)
        if near(done, lon, lat):
            continue
        places = (set(coords) & lines_at.keys()) | set(near(grid, lon, lat))
        found: Counter[tuple[str, str]] = Counter()
        for c in places:
            found.update(lines_at[c])
        if found:
            candidates[key] = found
    gap_list = goals.gaps.items() if goals else ()
    n_stops = {k: g.stops for k, g in gap_list}  # fortgeschrieben mit jedem Vorschlag
    per_day = {k: g.per_day for k, g in gap_list}
    rms = {k: g.rms for k, g in gap_list}
    min_stops = goals.min_stops if goals else THIN_MIN_STOPS
    min_per_day = goals.min_per_day if goals else THIN_MIN_TRIPS_PER_DAY

    def thin(t: str) -> bool:
        return n_stops[t] < min_stops or per_day[t] < min_per_day

    def by_rms(ts: Iterable[str]) -> tuple[str, ...]:
        return tuple(sorted(ts, key=lambda t: (not rms[t], *name_key(t))))

    def gain(found: Counter[tuple[str, str]]) -> dict[str, int]:
        """Ziel -> Abfahrten an diesem Ort, nur Ziele, die noch Lücken haben."""
        out: Counter[str] = Counter()
        for line, deps in found.items():
            for t in targets.get(line, ()):
                if t in n_stops and thin(t):
                    out[t] += deps
        return out

    def score(key: tuple[str, str]) -> tuple[tuple[int, ...], set[tuple[str, str]], dict[str, int]]:
        new = {k for k in candidates[key] if k in unseen} - taken
        hit = gain(candidates[key])
        fresh = [t for t in hit if n_stops[t] == 0]
        weak = [t for t in hit if n_stops[t] > 0]
        rank = (
            sum(rms[t] for t in fresh),
            len(fresh),
            sum(rms[t] for t in weak),
            len(weak),
            len(new),
            sum(unseen[k] for k in new),
        )
        return tuple(-x for x in rank), new, hit  # kleiner = besser (für heapq)

    # Bester Ort je Schritt, Gleichstand: erster nach Name. Ein Rang kann durch frühere Vorschläge nur sinken
    # (Linien genommen, Betreiber nicht mehr neu oder nicht mehr dünn) – darum reicht es, jeweils nur den
    # bisher Besten neu zu bewerten (gleiches Ergebnis wie alle neu bewerten, viel schneller).
    order = sorted(candidates, key=lambda k: (*name_key(k[0]), k[1]))
    taken: set[tuple[str, str]] = set()
    heap = [(score(key)[0], i) for i, key in enumerate(order)]
    heapq.heapify(heap)
    out: list[StopSuggestion] = []
    while heap and len(out) < limit:
        _old, i = heapq.heappop(heap)
        rank, new, hit = score(order[i])
        if not (new or hit):
            continue  # bringt nichts mehr; jeder Ort nur einmal
        if heap and (rank, i) > heap[0]:
            heapq.heappush(heap, (rank, i))  # inzwischen schlechter als der nächste: später erneut prüfen
            continue
        name, dist = order[i]
        lines = tuple(sorted(new, key=lambda k: (-unseen[k], k[1].casefold(), k)))

        out.append(
            StopSuggestion(
                name,
                dist,
                lines,
                sum(unseen[k] for k in new),
                by_rms(t for t in hit if n_stops[t] == 0),
                by_rms(t for t in hit if n_stops[t] > 0),
            )
        )
        taken |= new
        for t, deps in hit.items():
            n_stops[t] += 1
            per_day[t] += deps
    return out


# --- Tageswerte (Tabelle daily_stats): Verlauf und Trend auch nach dem Löschen alter Messdaten ---
# Ein Tag = Messungen von 0 bis 24 Uhr Ortszeit (wie der Zeitraum-Filter), Summe der Tage = Zeitraum.


def day_window(day: date, tz: ZoneInfo) -> tuple[datetime, datetime]:
    start = datetime.combine(day, time.min, tz)
    return start, datetime.combine(day + timedelta(days=1), time.min, tz)


def summarize_day(conn: sqlite3.Connection, day: date, tz: ZoneInfo, horizon_min: int) -> int:
    """Tageswerte je Haltestelle und Betreiber (daily_stats) und je Linie (daily_line_stats) für alle
    Betreiber neu schreiben; liefert die Zahl der Zeilen in daily_stats (ein Tag ohne Fahrten bekommt in
    beiden Tabellen eine leere Merkzeile, die beim Lesen übersprungen wird).

    Beide Tabellen kommen aus denselben Fahrten: Summe der Linien = Wert des Betreibers."""
    groups: dict[tuple[str, str, str], list[TripState]] = defaultdict(list)
    for s in trip_states(conn, *day_window(day, tz), horizon_min, OpFilter()):
        groups[(s.stop_id, s.operator, s.line)].append(s)
    iso = day.isoformat()
    line_rows = []
    per_op: dict[tuple[str, str], list[int]] = defaultdict(lambda: [0, 0, 0])
    for (stop_id, operator, line), items in sorted(groups.items()):
        q = summarize("", items)
        exact = sum(1 for s in items if not s.cancelled and s.has_rt and s.max_abs_delay == 0)
        line_rows.append((iso, stop_id, operator, line, q.trips, q.with_rt, q.cancelled, exact))
        acc = per_op[(stop_id, operator)]
        acc[0] += q.trips
        acc[1] += q.with_rt
        acc[2] += q.cancelled
    rows = [(iso, stop_id, operator, *acc) for (stop_id, operator), acc in sorted(per_op.items())]
    if not rows:  # Tag ohne Fahrten merken, sonst würde er jede Nacht neu gerechnet
        rows.append((iso, "", "", 0, 0, 0))
        line_rows.append((iso, "", "", "", 0, 0, 0, 0))
    with conn:
        conn.execute("DELETE FROM daily_stats WHERE day = ?", (iso,))
        conn.executemany("INSERT INTO daily_stats VALUES (?, ?, ?, ?, ?, ?)", rows)
        conn.execute("DELETE FROM daily_line_stats WHERE day = ?", (iso,))
        conn.executemany("INSERT INTO daily_line_stats VALUES (?, ?, ?, ?, ?, ?, ?, ?)", line_rows)
    return len(rows)


def days_to_summarize(conn: sqlite3.Connection, today: date, tz: ZoneInfo) -> list[date]:
    """Abgeschlossene Tage mit Messungen, für die Tageswerte (je Betreiber oder je Linie) fehlen
    (aufsteigend); nach dem Update auf Schema 14 werden so die Linienwerte nachgetragen."""
    first = conn.execute("SELECT MIN(run_ts) FROM runs").fetchone()[0]
    if first is None:
        return []
    done = {r[0] for r in conn.execute("SELECT DISTINCT day FROM daily_stats")} & {
        r[0] for r in conn.execute("SELECT DISTINCT day FROM daily_line_stats")
    }
    day = from_db_ts(first).astimezone(tz).date()
    out = []
    while day < today:
        if day.isoformat() not in done:
            out.append(day)
        day += timedelta(days=1)
    return out


def daily_quotes(
    conn: sqlite3.Connection,
    first: date,
    last: date,
    ops: OpFilter | None = None,
    stop_ids: Iterable[str] | None = None,
) -> list[tuple[date, QuoteRow]]:
    """Quote je Tag aus den Tageswerten (nur Tage mit Werten), gefiltert wie die Ansicht."""
    ops = default_filter(conn) if ops is None else ops
    wanted = None if stop_ids is None else set(stop_ids)
    acc: dict[str, list[int]] = {}
    for r in conn.execute(
        "SELECT day, stop_id, operator, trips, with_rt, cancelled FROM daily_stats "
        "WHERE day >= ? AND day <= ? ORDER BY day, stop_id, operator",
        (first.isoformat(), last.isoformat()),
    ):
        if (
            not r["trips"]
            or not ops.keep(r["operator"])
            or (wanted is not None and r["stop_id"] not in wanted)
        ):
            continue
        cell = acc.setdefault(r["day"], [0, 0, 0])
        cell[0] += r["trips"]
        cell[1] += r["with_rt"]
        cell[2] += r["cancelled"]
    return [(date.fromisoformat(d), QuoteRow(d, *c)) for d, c in sorted(acc.items())]


@dataclass(frozen=True)
class Trend:
    """Vergleich mit dem gleich langen Zeitraum davor (Prozentpunkte)."""

    previous: QuoteRow
    first: date
    last: date
    delta_pp: float  # aktuelle Quote − vorige Quote, in Prozentpunkten
    label: str = ""  # Text statt der Daten, z. B. „24 h davor“


MIN_TREND_TRIPS = 50  # darunter kein Vergleich (Zufall)


def trend(
    current: QuoteRow,
    conn: sqlite3.Connection,
    start: date,
    end: date,
    ops: OpFilter | None = None,
    stop_ids: Iterable[str] | None = None,
) -> Trend | None:
    """Quote des Zeitraums [start, end] gegen die gleich vielen Tage davor (aus den Tageswerten)."""
    n = (end - start).days + 1
    first, last = start - timedelta(days=n), start - timedelta(days=1)
    rows = daily_quotes(conn, first, last, ops, stop_ids)
    prev = QuoteRow(
        "vorher",
        sum(q.trips for _d, q in rows),
        sum(q.with_rt for _d, q in rows),
        sum(q.cancelled for _d, q in rows),
    )
    return compare(current, prev, first, last)


def compare(current: QuoteRow, prev: QuoteRow, first: date, last: date, label: str = "") -> Trend | None:
    """Trend aus zwei Quoten; ohne Vergleich (zu wenige Fahrten vorher, keine Quote) None."""
    if current.quote is None or prev.quote is None or prev.eligible < MIN_TREND_TRIPS:
        return None
    return Trend(prev, first, last, round((current.quote - prev.quote) * 100, 1), label)


def trend_rolling(
    current: QuoteRow, previous: Iterable[TripState], since: datetime, hours: int
) -> Trend | None:
    """Quote der letzten `hours` Stunden gegen die gleich lange Zeit davor (aus den Messdaten, nicht aus den
    Tageswerten: die rechnen in ganzen Tagen). `previous` = Fahrten von since − hours bis since."""
    prev = overall(previous)
    start = since - timedelta(hours=hours)
    return compare(current, prev, start.date(), since.date(), f"{hours} h davor")


# --- Verlauf je Betreiber, ITCS und Linie (Tabelle daily_line_stats, Seite „Verlauf“) ---
# ITCS nach der aktuellen Zuordnung (rückwirkend): eine korrigierte Zuordnung gilt auch für alte Tage.

HISTORY_STEPS = ("day", "week", "month")
HistoryKey = Callable[[str, str], str | None]  # (Betreiber, Linie) -> Gruppe; None = weglassen


def period_start(day: date, step: str) -> date:
    """Erster Tag der Periode: der Tag selbst, der Montag der Woche (ISO) oder der Monatserste."""
    if step == "week":
        return day - timedelta(days=day.weekday())
    if step == "month":
        return day.replace(day=1)
    if step == "day":
        return day
    raise ValueError(f"unbekannte Auflösung: {step}")


@dataclass(frozen=True)
class HistoryRow:
    period: date  # erster Tag der Periode
    row: QuoteRow  # key = Gruppe (Betreiber, ITCS-System oder Linie)
    rt_exact: int  # davon mit Echtzeit, Prognose nie vom Soll abweichend


@dataclass(frozen=True)
class HistorySummary:
    """Eine Gruppe über den ganzen Zeitraum, dazu die letzte Periode und ihre Veränderung."""

    total: QuoteRow
    rt_exact: int
    periods: int  # Perioden mit Fahrten
    last: HistoryRow | None
    change: float | None  # Punkte: letzte gegen vorletzte Periode (None: keine oder zu wenige Fahrten)

    @property
    def exact_share(self) -> float | None:
        """Anteil der Echtzeit-Fahrten, deren Prognose immer = Soll war (Hinweis auf Scheinechtzeit)."""
        return self.rt_exact / self.total.with_rt if self.total.with_rt else None


def history_days(conn: sqlite3.Connection) -> tuple[date, date] | None:
    """Erster und letzter Tag mit Linien-Tageswerten (mit Fahrten); None ohne Werte."""
    first, last = conn.execute("SELECT MIN(day), MAX(day) FROM daily_line_stats WHERE trips > 0").fetchone()
    return (date.fromisoformat(first), date.fromisoformat(last)) if first else None


def group_key(view: operators.OperatorView, by: str) -> HistoryKey:
    """Gruppe je Betreiber ('operator') oder ITCS-System ('itcs', ein Betreiber mit mehreren Systemen
    zählt als „mehrere Systeme“, ohne Zuordnung als „ohne Zuordnung“ – wie die Waben)."""
    if by == "operator":
        return lambda op, _line: op or UNKNOWN
    if by == "itcs":
        return lambda op, _line: view.itcs_group(op)
    raise ValueError(f"unbekannte Gruppe: {by}")


def line_key(view: operators.OperatorView, by: str, selected: str) -> HistoryKey:
    """Linien („Linie · Betreiber“) nur der gewählten Gruppe."""
    outer = group_key(view, by)
    return lambda op, line: line_label(line, op or UNKNOWN) if outer(op, line) == selected else None


def history(
    conn: sqlite3.Connection,
    first: date,
    last: date,
    step: str,
    key: HistoryKey,
    ops: OpFilter | None = None,
) -> list[HistoryRow]:
    """Fahrten, Echtzeit und Ausfälle je Periode und Gruppe aus den Linien-Tageswerten [first, last],
    sortiert nach Periode und Gruppe. Ausgeblendete Betreiber fehlen (wie überall), wenn `ops` sie
    ausschließt (Standard)."""
    ops = default_filter(conn) if ops is None else ops
    acc: dict[tuple[date, str], list[int]] = defaultdict(lambda: [0, 0, 0, 0])
    for r in conn.execute(
        "SELECT day, operator, line, SUM(trips), SUM(with_rt), SUM(cancelled), SUM(rt_exact) "
        "FROM daily_line_stats WHERE day >= ? AND day <= ? AND trips > 0 "
        "GROUP BY day, operator, line ORDER BY day, operator, line",
        (first.isoformat(), last.isoformat()),
    ):
        if not ops.keep(r[1]):
            continue
        k = key(r[1], r[2])
        if k is None:
            continue
        a = acc[(period_start(date.fromisoformat(r[0]), step), k)]
        for i in range(4):
            a[i] += r[3 + i]
    return [
        HistoryRow(period, QuoteRow(k, a[0], a[1], a[2]), a[3])
        for (period, k), a in sorted(acc.items(), key=lambda x: (x[0][0], name_key(x[0][1])))
    ]


def history_summary(rows: Iterable[HistoryRow]) -> list[HistorySummary]:
    """Je Gruppe: Summe über alle Perioden, letzte Periode und Veränderung gegen die vorletzte
    (wie der Trendpfeil: erst ab MIN_TREND_TRIPS Fahrten in der vorletzten Periode); schlechteste zuerst."""
    by_key: dict[str, list[HistoryRow]] = defaultdict(list)
    for h in rows:
        by_key[h.row.key].append(h)
    out = []
    for k, items in by_key.items():
        items.sort(key=lambda h: h.period)
        total = QuoteRow(
            k,
            sum(h.row.trips for h in items),
            sum(h.row.with_rt for h in items),
            sum(h.row.cancelled for h in items),
        )
        last = items[-1]
        change = None
        if len(items) > 1:
            t = compare(last.row, items[-2].row, items[-2].period, items[-2].period)
            change = t.delta_pp if t else None
        out.append(HistorySummary(total, sum(h.rt_exact for h in items), len(items), last, change))
    return sorted(out, key=lambda s: _sort_key(s.total))


HISTORY_OTHER = "Sonstige"


def history_top(rows: Iterable[HistoryRow], n: int) -> list[HistoryRow]:
    """Für das Diagramm: die `n` Gruppen mit den meisten Fahrten einzeln, alle übrigen je Periode als
    „Sonstige“ zusammengefasst (Summe der Fahrten, nicht Mittel der Quoten)."""
    rows = list(rows)
    size: Counter[str] = Counter()
    for h in rows:
        size[h.row.key] += h.row.trips
    top = {k for k, _ in sorted(size.items(), key=lambda x: (-x[1], name_key(x[0])))[:n]}
    out = [h for h in rows if h.row.key in top]
    rest: dict[date, list[int]] = defaultdict(lambda: [0, 0, 0, 0])
    for h in rows:
        if h.row.key not in top:
            a = rest[h.period]
            a[0] += h.row.trips
            a[1] += h.row.with_rt
            a[2] += h.row.cancelled
            a[3] += h.rt_exact
    out += [HistoryRow(p, QuoteRow(HISTORY_OTHER, *a[:3]), a[3]) for p, a in sorted(rest.items())]
    return out
