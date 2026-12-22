"""Zwischenspeicher für das Dashboard: Seitenwechsel und Klicks rechnen nur neu, wenn sich etwas geändert hat.

Schlüssel = Datenbankdatei + Datenstand + Parameter der Berechnung. Datenstand:
- Messungen bis zum Beginn des laufenden 10-Minuten-Abschnitts (`stand`): neue Messungen zählen ab dem
  nächsten Abschnitt (höchstens 10 min später, wie der Messtakt);
- kleine Tabellen, die man im Dashboard oder per Befehl ändert (Haltestellen, Einstellungen, Betreiber/ITCS,
  Fahrplan-Zuordnung, eingelesener Fahrplan) – als Prüfsumme, jede Änderung rechnet sofort neu.

Fahrten (trip_states) zusätzlich je Stunde der Messung: ganze vergangene Stunden rechnet das Dashboard nur
einmal, je neuem Stand nur die angebrochenen Stunden (exakt gleiches Ergebnis, siehe metrics.merge_trips).

Gespeichert wird im Speicher des Dashboard-Prozesses (`st.cache_resource`: ohne Kopie, für alle Sitzungen);
Ergebnisse werden nur gelesen, nie verändert. Datenbank im Speicher (Tests): kein Zwischenspeicher.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any, cast

import streamlit as st

from rmv_monitor import db, metrics

KEEP_S = 15 * 60  # höchstens so lange gespeichert (Speicher begrenzen); danach neu
MAX_ENTRIES = 64
# Fahrten je Stunde der Messung: ändern sich nicht mehr, sobald die Stunde gespeichert ist (Kennzeichen siehe
# hour_marks); einen Tag behalten, Platz für 35 Tage (Löschfrist höchstens 30 Tage + Puffer)
HOUR = timedelta(hours=1)
HOUR_KEEP_S = 24 * 3600
HOUR_MAX_ENTRIES = 35 * 24
# Tabellen, die man von Hand ändert: Prüfsumme über den ganzen Inhalt (klein: höchstens einige hundert Zeilen)
_CONFIG_QUERIES = {
    "stops": "SELECT * FROM stops ORDER BY 1, 2",
    "settings": "SELECT * FROM settings ORDER BY 1, 2",
    "operator_hidden": "SELECT * FROM operator_hidden ORDER BY 1, 2",
    "operator_itcs": "SELECT * FROM operator_itcs ORDER BY 1, 2, 3",
    "gtfs_agency_map": "SELECT * FROM gtfs_agency_map ORDER BY 1, 2",
    "gtfs_meta": "SELECT * FROM gtfs_meta ORDER BY 1, 2",
    "known_gaps": "SELECT * FROM known_gaps ORDER BY 1, 2",
}


STAND_MIN = 10  # Messtakt: so lange gilt ein Ergebnis (auf dem Server kommt alle ~5 s ein Messlauf)


def stand(now: datetime) -> datetime:
    """Zeitpunkt, mit dem die Seiten rechnen: Beginn des laufenden 10-Minuten-Abschnitts. Neue Messungen
    zählen ab dem nächsten Abschnitt; Schreibaktionen nehmen die echte Uhrzeit, nicht diesen Stand."""
    return now.replace(minute=now.minute - now.minute % STAND_MIN, second=0, microsecond=0)


def db_file(conn: sqlite3.Connection) -> str | None:
    """Datei der Datenbank; None für eine Datenbank im Speicher."""
    for row in conn.execute("PRAGMA database_list"):
        if row[1] == "main":
            return str(row[2]) or None
    return None


def token(conn: sqlite3.Connection, at: datetime) -> tuple[Any, ...] | None:
    """Datenstand für Schlüssel; None = nicht zwischenspeichern (Datenbank im Speicher)."""
    path = db_file(conn)
    if path is None:
        return None
    first = conn.execute("SELECT MIN(id) FROM runs").fetchone()[0]  # ändert sich beim Löschen alter Daten
    last = conn.execute(
        "SELECT id FROM runs WHERE run_ts < ? ORDER BY run_ts DESC, id DESC LIMIT 1", (db.to_db_ts(at),)
    ).fetchone()
    digest = hashlib.sha256()
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    for table, query in _CONFIG_QUERIES.items():
        if table in names:
            rows = [tuple(r) for r in conn.execute(query)]  # Werte, nicht Row-Objekte (repr hätte Adressen)
            digest.update(repr((table, rows)).encode())
    return (path, first, last[0] if last else None, digest.hexdigest())


@st.cache_resource(ttl=KEEP_S, max_entries=MAX_ENTRIES, show_spinner=False)
def _memo(key: tuple[Any, ...], _compute: Callable[[], Any]) -> Any:
    return _compute()


def memo[T](tok: tuple[Any, ...] | None, key: tuple[Any, ...], compute: Callable[[], T]) -> T:
    """Ergebnis von `compute` für (Datenstand, Schlüssel) – einmal rechnen, danach aus dem Speicher.
    `key` muss alles enthalten, wovon das Ergebnis abhängt (außer dem Datenstand)."""
    if tok is None:
        return compute()
    return cast(T, _memo((tok, *key), compute))


def clear() -> None:
    _memo.clear()
    _hour_part.clear()
    _planned_hour.clear()
    _hour_set.clear()


def _hour(at: datetime) -> datetime:
    return at.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def hours(since: datetime, until: datetime) -> list[tuple[datetime, datetime, bool]]:
    """[since, until) in Abschnitte an vollen Stunden (UTC) geteilt; True = ganze Stunde."""
    out = []
    start = since.astimezone(UTC)
    end = until.astimezone(UTC)
    while start < end:
        nxt = min(_hour(start) + HOUR, end)
        out.append((start, nxt, start == _hour(start) and nxt - start == HOUR))
        start = nxt
    return out


def hour_marks(conn: sqlite3.Connection, since: datetime, until: datetime) -> dict[str, tuple[int, int]]:
    """Je Stunde (UTC, „JJJJ-MM-TTTHH“) Anzahl und höchste Nummer der Messläufe: Kennzeichen eines Stücks.
    Der Collector speichert eine Messrunde erst an ihrem Ende (bis zu einige Minuten nachträglich); ein
    nachgetragener oder gelöschter Lauf ändert das Kennzeichen genau dieser Stunde."""
    rows = conn.execute(
        "SELECT substr(run_ts, 1, 13), COUNT(*), MAX(id) FROM runs "
        "WHERE run_ts >= ? AND run_ts < ? GROUP BY 1",
        (db.to_db_ts(since), db.to_db_ts(until)),
    )
    return {r[0]: (r[1], r[2]) for r in rows}


@st.cache_resource(ttl=HOUR_KEEP_S, max_entries=HOUR_MAX_ENTRIES, show_spinner=False)
def _hour_part(key: tuple[Any, ...], _compute: Callable[[], metrics.TripPart]) -> metrics.TripPart:
    return _compute()


@st.cache_resource(ttl=HOUR_KEEP_S, max_entries=HOUR_MAX_ENTRIES, show_spinner=False)
def _planned_hour(
    key: tuple[Any, ...], _compute: Callable[[], tuple[list[metrics.TripState], bool]]
) -> tuple[tuple[metrics.TripState, ...], bool]:
    states, mixed = _compute()
    return tuple(states), mixed


@st.cache_resource(ttl=HOUR_KEEP_S, max_entries=4 * HOUR_MAX_ENTRIES, show_spinner=False)
def _hour_set(key: tuple[Any, ...], _compute: Callable[[], frozenset[Any]]) -> frozenset[Any]:
    return _compute()


def _frozen(
    collect: Callable[[datetime, datetime | None], Iterable[Any]], a: datetime, b: datetime | None
) -> frozenset[Any]:
    return frozenset(collect(a, b))


def hourly_union(
    conn: sqlite3.Connection,
    name: str,
    since: datetime,
    at: datetime,
    collect: Callable[[datetime, datetime | None], Iterable[Any]],
) -> frozenset[Any]:
    """Vereinigung von `collect(von, bis)` über alle Messungen ab `since` (auch nach `at`, wie ohne
    Obergrenze): ganze Stunden vor `at` einmal (Kennzeichen wie bei den Fahrten), Rest frisch. Exakt, weil die
    Vereinigung der Stundenmengen die Gesamtmenge ist. `name` benennt `collect` im Speicher."""
    path = db_file(conn)
    if path is None:
        return _frozen(collect, since, None)
    ident = (path, os.stat(path).st_ino)
    marks = hour_marks(conn, since, at)
    out: set[Any] = set()
    for start, end, whole in hours(since, at):
        if whole:
            mark = (start, marks.get(start.strftime("%Y-%m-%dT%H")))
            out |= _hour_set((ident, name, mark), partial(_frozen, collect, start, end))
        else:
            out |= _frozen(collect, start, end)
    return frozenset(out | _frozen(collect, at, None))


def _merged(
    conn: sqlite3.Connection, since: datetime, until: datetime, horizon_min: int, ops: metrics.OpFilter
) -> list[metrics.TripState]:
    """Fahrten aus Stücken der Messzeit: ganze Stunden aus dem Speicher (ohne Betreiberfilter, gelten
    für alle Seiten), angebrochene am Rand frisch. Zusammengesetzt je Stunde der Sollzeit: welche Stücke dazu
    beitragen, sagen ihre kleinste/größte Sollzeit (TripPart.touches). Tragen nur ganze, unveränderte Stunden
    bei, kommt die Sollzeit-Stunde fertig aus dem Speicher – je neuem Stand werden nur die Ränder neu gebaut.
    Stunden der Sollzeit aneinandergehängt ergeben die Reihenfolge nach Sollzeit (wie metrics.trip_states)."""
    path = db_file(conn)
    ident = (path, os.stat(path).st_ino if path else None)  # wiederhergestellte Datei = neue Datei
    marks = hour_marks(conn, since, until)
    everything = metrics.OpFilter()
    pieces: list[tuple[metrics.TripPart, tuple[Any, ...] | None]] = []  # (Stück, Kennzeichen falls ganz)
    for start, end, whole in hours(since, until):
        if whole:
            mark = (start, marks.get(start.strftime("%Y-%m-%dT%H")))
            part = _hour_part(
                (ident, horizon_min, mark),
                partial(metrics.trip_part, conn, start, end, horizon_min, everything),
            )
            pieces.append((part, mark))
        else:
            pieces.append((metrics.trip_part(conn, start, end, horizon_min, everything), None))
    pieces = [(p, m) for p, m in pieces if len(p)]
    if not pieces:
        return []
    filtered = ops != everything
    out: list[metrics.TripState] = []
    hour = datetime.fromisoformat(min(p.first for p, _ in pieces)[:13] + ":00:00+00:00")
    last = max(p.last for p, _ in pieces)
    while (lo := db.to_db_ts(hour)) <= last:
        hi = db.to_db_ts(hour + HOUR)
        hour += HOUR
        touching = [(p, m) for p, m in pieces if p.touches(lo, hi)]
        if not touching:
            continue
        parts = [p for p, _ in touching]
        if any(m is None for _, m in touching):  # Rand: frisch, mit Filter
            out.extend(metrics.merge_part(parts, ops, lo, hi)[0])
            continue
        key = (ident, horizon_min, lo, tuple(m for _, m in touching))
        states, mixed = _planned_hour(key, partial(metrics.merge_part, parts, everything, lo, hi))
        if not filtered:
            out.extend(states)
        elif not mixed:  # je Fahrt ein Betreiber: Filter auf das fertige Ergebnis ist exakt
            out.extend(s for s in states if ops.keep(s.operator))
        else:
            out.extend(metrics.merge_part(parts, ops, lo, hi)[0])
    return out


def trip_states(
    conn: sqlite3.Connection,
    tok: tuple[Any, ...] | None,
    since: datetime,
    until: datetime,
    horizon_min: int,
    ops: metrics.OpFilter,
) -> list[metrics.TripState]:
    """metrics.trip_states aus dem Zwischenspeicher (größter Posten jeder Auswertungsseite): ganzer Zeitraum
    je Datenstand, darunter die Fahrten je Stunde der Messung, die nur einmal gerechnet werden."""
    if tok is None:
        return metrics.trip_states(conn, since, until, horizon_min, ops)
    found = memo(
        tok,
        ("trip_states", since, until, horizon_min, ops.params()),
        lambda: tuple(_merged(conn, since, until, horizon_min, ops)),
    )
    return list(found)
