"""Zwischenspeicher für das Dashboard: Seitenwechsel und Klicks rechnen nur neu, wenn sich etwas geändert hat.

Schlüssel = Datenbankdatei + Datenstand + Parameter der Berechnung. Datenstand:
- Messungen bis zum Beginn des laufenden 10-Minuten-Abschnitts (`stand`): neue Messungen zählen ab dem
  nächsten Abschnitt (höchstens 10 min später, wie der Messtakt);
- kleine Tabellen, die man im Dashboard oder per Befehl ändert (Haltestellen, Einstellungen, Betreiber/ITCS,
  Fahrplan-Zuordnung, eingelesener Fahrplan) – als Prüfsumme, jede Änderung rechnet sofort neu.

Gespeichert wird im Speicher des Dashboard-Prozesses (`st.cache_resource`: ohne Kopie, für alle Sitzungen);
Ergebnisse werden nur gelesen, nie verändert. Datenbank im Speicher (Tests): kein Zwischenspeicher.
"""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable
from datetime import datetime
from typing import Any, cast

import streamlit as st

from rmv_monitor import db, metrics

KEEP_S = 15 * 60  # höchstens so lange gespeichert (Speicher begrenzen); danach neu
MAX_ENTRIES = 64
# Tabellen, die man von Hand ändert: Prüfsumme über den ganzen Inhalt (klein: höchstens einige hundert Zeilen)
_CONFIG_QUERIES = {
    "stops": "SELECT * FROM stops ORDER BY 1, 2",
    "settings": "SELECT * FROM settings ORDER BY 1, 2",
    "operator_hidden": "SELECT * FROM operator_hidden ORDER BY 1, 2",
    "operator_itcs": "SELECT * FROM operator_itcs ORDER BY 1, 2, 3",
    "gtfs_agency_map": "SELECT * FROM gtfs_agency_map ORDER BY 1, 2",
    "gtfs_meta": "SELECT * FROM gtfs_meta ORDER BY 1, 2",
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


def trip_states(
    conn: sqlite3.Connection,
    tok: tuple[Any, ...] | None,
    since: datetime,
    until: datetime,
    horizon_min: int,
    ops: metrics.OpFilter,
) -> list[metrics.TripState]:
    """metrics.trip_states aus dem Zwischenspeicher (größter Posten jeder Auswertungsseite)."""
    found = memo(
        tok,
        ("trip_states", since, until, horizon_min, ops.params()),
        lambda: tuple(metrics.trip_states(conn, since, until, horizon_min, ops)),
    )
    return list(found)
