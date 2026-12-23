"""SQLite-Speicher. Zeiten werden in UTC als 'YYYY-MM-DDTHH:MM:SSZ' abgelegt (sortier- und vergleichbar)."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from rmv_monitor.models import Departure

log = logging.getLogger(__name__)

SCHEMA_VERSION = 15

_MIGRATIONS: dict[int, str] = {
    1: """
    CREATE TABLE runs (
        id           INTEGER PRIMARY KEY,
        run_ts       TEXT NOT NULL,
        stop_id      TEXT NOT NULL,
        source       TEXT,
        ok           INTEGER NOT NULL,
        n_departures INTEGER NOT NULL DEFAULT 0,
        error        TEXT,
        duration_s   REAL
    );
    CREATE INDEX runs_ts ON runs(run_ts);
    CREATE TABLE departures (
        id         INTEGER PRIMARY KEY,
        run_id     INTEGER NOT NULL REFERENCES runs(id),
        run_ts     TEXT NOT NULL,
        stop_id    TEXT NOT NULL,
        from_stop  TEXT NOT NULL,
        line       TEXT NOT NULL,
        direction  TEXT NOT NULL,
        operator   TEXT NOT NULL,
        planned    TEXT NOT NULL,
        realtime   TEXT,
        cancelled  INTEGER NOT NULL,
        delay_min  INTEGER,
        source     TEXT NOT NULL,
        trip_id    TEXT NOT NULL,
        lead_min   REAL NOT NULL
    );
    CREATE INDEX departures_run_ts ON departures(run_ts);
    CREATE INDEX departures_trip ON departures(trip_id, from_stop, planned);
    CREATE TABLE alerts (
        key           TEXT PRIMARY KEY,
        kind          TEXT NOT NULL,
        subject       TEXT NOT NULL,
        detail        TEXT NOT NULL,
        first_ts      TEXT NOT NULL,
        last_seen_ts  TEXT NOT NULL,
        last_sent_ts  TEXT,
        resolved_ts   TEXT
    );
    """,
    # 2: Haltestellen in der Datenbank (im Dashboard anlegen/deaktivieren). hafas_id NULL = wird bei der
    #    nächsten Messung ermittelt. name_key = Name in Kleinschreibung (Dubletten-Prüfung, mit Umlauten).
    2: """
    CREATE TABLE stops (
        id          INTEGER PRIMARY KEY,
        name        TEXT NOT NULL,
        name_key    TEXT NOT NULL UNIQUE,
        hafas_id    TEXT UNIQUE,
        active      INTEGER NOT NULL DEFAULT 1,
        note        TEXT NOT NULL DEFAULT '',
        created_ts  TEXT NOT NULL,
        updated_ts  TEXT NOT NULL
    );
    """,
    # 3: Einstellungen aus dem Dashboard (überschreiben monitor.toml, Wert als JSON) und Änderungsprotokoll.
    3: """
    CREATE TABLE settings (
        key         TEXT PRIMARY KEY,
        value       TEXT NOT NULL,
        updated_ts  TEXT NOT NULL
    );
    CREATE TABLE settings_log (
        id         INTEGER PRIMARY KEY,
        ts         TEXT NOT NULL,
        key        TEXT NOT NULL,
        old_value  TEXT,
        new_value  TEXT
    );
    """,
    # 4: Haltestellen löschen (ausgeblendet, Messdaten bleiben; Datei legt sie nicht wieder an) und
    #    still beendete Alarme (ohne OK-Mail, z. B. weil die Haltestelle entfernt wurde).
    4: """
    ALTER TABLE stops ADD COLUMN deleted INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE alerts ADD COLUMN end_note TEXT;
    """,
    # 5: Über welche Kanäle ein Alarm gemeldet wurde ("mail,teams"); die OK-Meldung geht genau dorthin.
    #    NULL bei vorher gemeldeten Alarmen = per Mail.
    5: """
    ALTER TABLE alerts ADD COLUMN sent_via TEXT;
    """,
    # 6: Alarm im Dashboard quittiert (bleibt aktiv und sichtbar, keine Erinnerungen bis zur Behebung).
    6: """
    ALTER TABLE alerts ADD COLUMN ack_ts TEXT;
    """,
    # 7: Betreiber ausblenden (keine Anzeige, keine Alarme; Messdaten bleiben) und Zuordnung Betreiber ->
    #    ITCS-System (rms = im Haus gehostet, „rms-RBL“); Pflege: „Betreiber & ITCS verwalten“.
    7: """
    CREATE TABLE operator_hidden (
        operator    TEXT PRIMARY KEY,
        reason      TEXT NOT NULL DEFAULT '',
        created_ts  TEXT NOT NULL
    );
    CREATE TABLE operator_itcs (
        itcs      TEXT NOT NULL,
        rms       INTEGER NOT NULL,
        operator  TEXT NOT NULL,
        PRIMARY KEY (itcs, operator)
    );
    """,
    # 8: Soll-Fahrplan (GTFS) für die Abdeckungsquote: Abfahrten je Fahrplan-Betreiber/Linie/Kreis am Stichtag
    #    (gtfs.py, `rmv-monitor fahrplan`) und Zuordnung Fahrplan-Betreiber -> Betreiber in der Auskunft
    #    ('' = nicht zählen); Pflege auf der Seite „Abdeckung“.
    8: """
    CREATE TABLE gtfs_volume (
        agency      TEXT NOT NULL,
        line        TEXT NOT NULL,
        district    TEXT NOT NULL,
        departures  INTEGER NOT NULL,
        PRIMARY KEY (agency, line, district)
    );
    CREATE TABLE gtfs_meta (
        key    TEXT PRIMARY KEY,
        value  TEXT NOT NULL
    );
    CREATE TABLE gtfs_agency_map (
        agency    TEXT PRIMARY KEY,
        operator  TEXT NOT NULL
    );
    """,
    # 9: Linien im Fahrplan wiederfinden: Lage der Abfahrtsorte aus der Auskunft (places), DLID je Linie
    #    (line_ids, nur gesammelt) und welche Fahrplan-Linien an welcher Fahrplan-Haltestelle halten
    #    (gtfs_stop_lines, mit `rmv-monitor fahrplan` ersetzt). Abgleich: metrics.line_operators.
    9: """
    CREATE TABLE places (
        stop_id  TEXT NOT NULL,
        name     TEXT NOT NULL,
        lon      REAL NOT NULL,
        lat      REAL NOT NULL,
        last_ts  TEXT NOT NULL,
        PRIMARY KEY (stop_id, name)
    );
    CREATE TABLE line_ids (
        operator  TEXT NOT NULL,
        line      TEXT NOT NULL,
        line_id   TEXT NOT NULL,
        last_ts   TEXT NOT NULL,
        PRIMARY KEY (operator, line, line_id)
    );
    CREATE TABLE gtfs_stop_lines (
        lon     REAL NOT NULL,
        lat     REAL NOT NULL,
        agency  TEXT NOT NULL,
        line    TEXT NOT NULL,
        PRIMARY KEY (lon, lat, agency, line)
    );
    """,
    # Tageswerte (metrics.summarize_day): bleiben, wenn alte Messdaten gelöscht werden (Verlauf, Trend).
    # Alle Betreiber, auch ausgeblendete – gefiltert wird beim Lesen.
    10: """
    CREATE TABLE daily_stats (
        day       TEXT NOT NULL,
        stop_id   TEXT NOT NULL,
        operator  TEXT NOT NULL,
        trips     INTEGER NOT NULL,
        with_rt   INTEGER NOT NULL,
        cancelled INTEGER NOT NULL,
        PRIMARY KEY (day, stop_id, operator)
    );
    """,
    # 11: Namen der Fahrplan-Haltestellen (Lage wie in gtfs_stop_lines, mit `rmv-monitor fahrplan` ersetzt):
    #     Vorschläge für neue Haltestellen (metrics.suggest_stops); dazu Abfahrten je Linie und Lage.
    11: """
    ALTER TABLE gtfs_stop_lines ADD COLUMN departures INTEGER NOT NULL DEFAULT 0;
    CREATE TABLE gtfs_stop_names (
        lon       REAL NOT NULL,
        lat       REAL NOT NULL,
        name      TEXT NOT NULL,
        district  TEXT NOT NULL,
        PRIMARY KEY (lon, lat)
    );
    """,
    # 12: Messungen und ihre Abfahrten verknüpfen (metrics.stop_runs): ohne Index baute SQLite bei jedem
    #     Seitenaufruf einen Hilfsindex über alle Abfahrten (Übersicht/Haltestellen je 1–5 s).
    12: """
    CREATE INDEX departures_run ON departures(run_id);
    """,
    # 13: „bekannt ohne Echtzeit“ (gaps.py): Betreiber (line = '') oder Linie eines Betreibers. Kein Alarm
    #     „Keine Echtzeit an Haltestelle“/„Nie Echtzeit“ dafür, zählt aber weiter in allen Quoten.
    13: """
    CREATE TABLE known_gaps (
        operator    TEXT NOT NULL,
        line        TEXT NOT NULL,
        note        TEXT NOT NULL,
        created_ts  TEXT NOT NULL,
        PRIMARY KEY (operator, line)
    );
    """,
    # 14: Tageswerte je Linie (metrics.summarize_day, zusammen mit daily_stats): Verlauf je Betreiber, ITCS
    #     und Linie (Seite „Verlauf“); bleiben unbegrenzt, auch wenn alte Messdaten gelöscht werden.
    #     rt_exact = Fahrten mit Echtzeit, deren Prognose nie vom Soll abwich (wie „Prognose immer = Soll“).
    14: """
    CREATE TABLE daily_line_stats (
        day       TEXT NOT NULL,
        stop_id   TEXT NOT NULL,
        operator  TEXT NOT NULL,
        line      TEXT NOT NULL,
        trips     INTEGER NOT NULL,
        with_rt   INTEGER NOT NULL,
        cancelled INTEGER NOT NULL,
        rt_exact  INTEGER NOT NULL,
        PRIMARY KEY (day, stop_id, operator, line)
    );
    """,
    # Messrunden (Mischbetrieb seit 23.12.2026): Art der Runde und Rückfall-Grund für Alarme und Dashboard
    15: """
    CREATE TABLE cycles (
        id         INTEGER PRIMARY KEY,
        ts         TEXT NOT NULL,
        mode       TEXT NOT NULL,
        sample_n   INTEGER NOT NULL,
        sample_ok  INTEGER NOT NULL,
        direct_n   INTEGER NOT NULL,
        direct_ok  INTEGER NOT NULL,
        browser_n  INTEGER NOT NULL,
        duration_s REAL NOT NULL,
        note       TEXT
    );
    CREATE INDEX idx_cycles_ts ON cycles (ts);
    """,
}


def to_db_ts(dt: datetime) -> str:
    if dt.tzinfo is None:
        raise ValueError("Zeitpunkt ohne Zeitzone")
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def from_db_ts(value: str) -> datetime:
    """Zeitpunkt aus der Datenbank (immer „JJJJ-MM-TTThh:mm:ssZ“). fromisoformat statt strptime: 30-mal
    schneller (Übersicht liest über 100.000 Zeitpunkte je Aufruf); andere Formate bleiben ein Fehler."""
    if len(value) != 20 or value[10] != "T" or value[19] != "Z":
        raise ValueError(f"Zeitpunkt nicht im Format JJJJ-MM-TTThh:mm:ssZ: {value!r}")
    return datetime.fromisoformat(value)


def connect(path: Path, readonly: bool = False) -> sqlite3.Connection:
    if readonly:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=30)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, timeout=30)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        migrate(conn)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


@contextmanager
def opened(path: Path, readonly: bool = False) -> Iterator[sqlite3.Connection]:
    conn = connect(path, readonly=readonly)
    try:
        yield conn
    finally:
        conn.close()


def migrate(conn: sqlite3.Connection) -> None:
    current = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if current > SCHEMA_VERSION:
        raise RuntimeError(f"Datenbank hat Schema {current}, Programm kennt nur {SCHEMA_VERSION}")
    for version in range(current + 1, SCHEMA_VERSION + 1):
        log.info("Datenbank: Schema %d anlegen", version)
        with conn:
            conn.executescript(_MIGRATIONS[version])
            conn.execute(f"PRAGMA user_version = {int(version)}")  # sql-ok: PRAGMA kennt keine Parameter


@dataclass(frozen=True)
class RunResult:
    stop_id: str
    run_ts: datetime
    ok: bool
    source: str | None
    departures: list[Departure]
    error: str | None = None
    duration_s: float = 0.0
    board_stop_ids: tuple[str, ...] = ()  # HAFAS-IDs, für die die Tafel angefragt wurde (nicht gespeichert)


CYCLE_MODES = ("browser", "mixed", "fallback")
CYCLES_KEEP_DAYS = 30


@dataclass(frozen=True)
class Cycle:
    """Eine Messrunde. mode: browser = alles im Browser (Direktabfrage aus), mixed = Stichprobe im Browser,
    übrige direkt, fallback = Direktabfrage nicht möglich, übrige im Browser nachgemessen (Grund in note)."""

    ts: datetime
    mode: str
    sample_n: int = 0  # Stichprobe im Browser (Endkundensicht)
    sample_ok: int = 0  # davon mit Tafel
    direct_n: int = 0  # direkt abgefragt
    direct_ok: int = 0  # davon mit Tafel
    browser_n: int = 0  # im Browser gemessen insgesamt (Stichprobe, neue Haltestellen, Rückfall)
    duration_s: float = 0.0
    note: str | None = None


def save_cycle(conn: sqlite3.Connection, c: Cycle) -> None:
    if c.mode not in CYCLE_MODES:
        raise ValueError(f"unbekannte Art der Messrunde: {c.mode}")
    with conn:
        conn.execute(
            "INSERT INTO cycles (ts, mode, sample_n, sample_ok, direct_n, direct_ok, browser_n, duration_s, "
            "note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                to_db_ts(c.ts),
                c.mode,
                c.sample_n,
                c.sample_ok,
                c.direct_n,
                c.direct_ok,
                c.browser_n,
                round(c.duration_s, 2),
                c.note,
            ),
        )
        conn.execute("DELETE FROM cycles WHERE ts < ?", (to_db_ts(c.ts - timedelta(days=CYCLES_KEEP_DAYS)),))


def recent_cycles(conn: sqlite3.Connection, n: int) -> list[Cycle]:
    """Die letzten n Messrunden, älteste zuerst (leer, solange die Tabelle fehlt: Dashboard vor dem Update
    des Collectors)."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'cycles'").fetchone():
        return []
    rows = conn.execute("SELECT * FROM cycles ORDER BY ts DESC, id DESC LIMIT ?", (n,)).fetchall()
    return [
        Cycle(
            from_db_ts(r["ts"]),
            r["mode"],
            r["sample_n"],
            r["sample_ok"],
            r["direct_n"],
            r["direct_ok"],
            r["browser_n"],
            r["duration_s"],
            r["note"],
        )
        for r in reversed(rows)
    ]


def save_run(conn: sqlite3.Connection, result: RunResult) -> int:
    run_ts = to_db_ts(result.run_ts)
    with conn:
        cur = conn.execute(
            "INSERT INTO runs (run_ts, stop_id, source, ok, n_departures, error, duration_s) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                run_ts,
                result.stop_id,
                result.source,
                int(result.ok),
                len(result.departures),
                result.error,
                round(result.duration_s, 2),
            ),
        )
        run_id = cur.lastrowid
        assert run_id is not None
        conn.executemany(
            "INSERT INTO departures (run_id, run_ts, stop_id, from_stop, line, direction, operator, planned, "
            "realtime, cancelled, delay_min, source, trip_id, lead_min) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    run_id,
                    run_ts,
                    d.stop_id,
                    d.from_stop,
                    d.line,
                    d.direction,
                    d.operator,
                    to_db_ts(d.planned),
                    to_db_ts(d.realtime) if d.realtime else None,
                    int(d.cancelled),
                    d.delay_min,
                    d.source,
                    d.trip_id,
                    round((d.planned - result.run_ts).total_seconds() / 60, 2),
                )
                for d in result.departures
            ],
        )
        places = sorted(
            {
                (d.stop_id, d.from_stop, d.lon, d.lat, run_ts)
                for d in result.departures
                if d.lon is not None and d.lat is not None
            }
        )
        if places:  # nur dann: DOM-Fallback und alte Testdaten haben keine Lage
            conn.executemany(
                "INSERT INTO places (stop_id, name, lon, lat, last_ts) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (stop_id, name) DO UPDATE SET lon = excluded.lon, lat = excluded.lat, "
                "last_ts = excluded.last_ts",
                places,
            )
        line_ids = sorted({(d.operator, d.line, d.line_id, run_ts) for d in result.departures if d.line_id})
        if line_ids:
            conn.executemany(
                "INSERT INTO line_ids (operator, line, line_id, last_ts) VALUES (?, ?, ?, ?) "
                "ON CONFLICT (operator, line, line_id) DO UPDATE SET last_ts = excluded.last_ts",
                line_ids,
            )
    return run_id


def has_table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = ?", (name,))
    return bool(row.fetchone()[0])


def load_places(conn: sqlite3.Connection) -> dict[tuple[str, str], tuple[float, float]]:
    """Lage der Abfahrtsorte: (abgefragte Haltestelle, Abfahrtsort) -> (Länge, Breite); leer vor Schema 9."""
    if not has_table(conn, "places"):
        return {}
    rows = conn.execute("SELECT stop_id, name, lon, lat FROM places ORDER BY stop_id, name")
    return {(r[0], r[1]): (float(r[2]), float(r[3])) for r in rows}


def load_line_ids(conn: sqlite3.Connection) -> dict[tuple[str, str], list[str]]:
    """DLID je (Betreiber, Linie) aus der Auskunft, sortiert; leer vor Schema 9."""
    if not has_table(conn, "line_ids"):
        return {}
    out: dict[tuple[str, str], list[str]] = {}
    for op, line, lid in conn.execute("SELECT operator, line, line_id FROM line_ids ORDER BY 1, 2, 3"):
        out.setdefault((op, line), []).append(lid)
    return out


def last_run_ts(conn: sqlite3.Connection) -> datetime | None:
    row = conn.execute("SELECT MAX(run_ts) FROM runs").fetchone()
    return from_db_ts(row[0]) if row and row[0] else None


_PURGE_SQL = (  # Abfahrten zuerst (verweisen auf runs)
    "DELETE FROM departures WHERE id IN (SELECT id FROM departures WHERE run_ts < ? LIMIT ?)",
    "DELETE FROM runs WHERE id IN (SELECT id FROM runs WHERE run_ts < ? LIMIT ?)",
)


def count_before(conn: sqlite3.Connection, before: datetime) -> tuple[int, int]:
    """Messungen und Abfahrten vor `before` (für den Probelauf)."""
    ts = to_db_ts(before)
    runs = conn.execute("SELECT COUNT(*) FROM runs WHERE run_ts < ?", (ts,)).fetchone()[0]
    deps = conn.execute("SELECT COUNT(*) FROM departures WHERE run_ts < ?", (ts,)).fetchone()[0]
    return int(runs), int(deps)


def purge_before(conn: sqlite3.Connection, before: datetime, batch: int = 20_000) -> tuple[int, int]:
    """Messungen und Abfahrten vor `before` löschen, in Portionen (je eine kurze Transaktion, damit Collector
    und Dashboard nicht warten). Liefert (Messungen, Abfahrten). Die Datei wird nicht kleiner; SQLite nutzt
    den frei gewordenen Platz für neue Messungen."""
    ts = to_db_ts(before)
    totals = [0, 0]
    fk = int(conn.execute("PRAGMA foreign_keys").fetchone()[0])
    try:
        for i, sql in enumerate(_PURGE_SQL):
            if i == 1:
                # Messungen: ohne Fremdschlüssel-Prüfung (sie durchsuchte je Messung alle Abfahrten, 65 ms je
                # Zeile). Sicher, weil ihre Abfahrten dieselbe Zeit tragen und eben gelöscht wurden.
                conn.execute("PRAGMA foreign_keys=OFF")
            while True:
                with conn:
                    n = conn.execute(sql, (ts, batch)).rowcount
                totals[i] += n
                if n < batch:
                    break
    finally:
        conn.execute("PRAGMA foreign_keys=ON" if fk else "PRAGMA foreign_keys=OFF")
    return totals[1], totals[0]


def backup(conn: sqlite3.Connection, target: Path) -> None:
    """Konsistente Kopie per SQLite-Backup-API (auch während der Collector schreibt)."""
    target.parent.mkdir(parents=True, exist_ok=True)
    dest = sqlite3.connect(target)
    try:
        conn.backup(dest)
    finally:
        dest.close()
