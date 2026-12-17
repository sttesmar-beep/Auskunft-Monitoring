"""Haltestellen: in der Datenbank verwaltet (Dashboard), Einträge aus monitor.toml werden übernommen.

- Neu im Dashboard angelegt: nur der Name (genau wie im RMV-Vorschlag). Die HAFAS-ID ermittelt der Collector
  bei der nächsten Messung aus der StationBoard-Anfrage; bis dahin „wird eingerichtet“.
- Einträge aus [[stops]] in monitor.toml werden übernommen, wenn es sie (gleiche ID oder gleicher Name) noch
  nicht gibt. Deaktivieren im Dashboard bleibt bestehen, auch wenn die Haltestelle noch in der Datei steht.
- Löschen blendet eine Haltestelle aus (nicht mehr gemessen, nicht mehr in der Liste); ihre Messdaten bleiben,
  und die Datei legt sie nicht wieder an. Wird derselbe Name neu angelegt, kommt sie mit ihrem Verlauf zurück.
  Haltestellen ohne HAFAS-ID (Tippfehler) werden wirklich entfernt.
- Deaktivieren/Löschen beendet ihre Alarme still (ohne OK-Mail; „Echtzeit wieder da“ wäre falsch).
"""

from __future__ import annotations

import logging
import sqlite3
import unicodedata
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from rmv_monitor import alerts
from rmv_monitor.config import Config, Stop
from rmv_monitor.db import RunResult, to_db_ts

log = logging.getLogger(__name__)

NAME_MIN, NAME_MAX = 2, 100


class StopError(ValueError):
    """Eingabe oder Aktion nicht möglich; Text ist für das Dashboard gedacht."""


@dataclass(frozen=True)
class StopEntry:
    rowid: int
    name: str
    hafas_id: str | None
    active: bool
    note: str

    @property
    def pending(self) -> bool:
        return self.hafas_id is None


def _clean(raw: str) -> str:
    """Leerraum zusammenfassen (ohne Prüfung; für Namen aus Datei und Messung)."""
    return " ".join(str(raw).split())


def normalize_name(raw: str) -> str:
    """Eingabe aus dem Dashboard prüfen und bereinigen."""
    name = _clean(raw)
    if any(unicodedata.category(ch) in ("Cc", "Cf") for ch in str(raw).replace("\t", "").replace(" ", "")):
        raise StopError("Der Name enthält unsichtbare oder Steuerzeichen.")
    if not NAME_MIN <= len(name) <= NAME_MAX:
        raise StopError(f"Der Name muss {NAME_MIN} bis {NAME_MAX} Zeichen haben.")
    return name


def _key(name: str) -> str:
    return _clean(name).casefold()


def _entry(r: sqlite3.Row) -> StopEntry:
    return StopEntry(r["id"], r["name"], r["hafas_id"], bool(r["active"]), r["note"])


def _has_table(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'stops'").fetchone()
    return row is not None


def _can_delete(conn: sqlite3.Connection) -> bool:
    """Spalte `deleted` vorhanden? Fehlt bei älterem Schema, wenn die Datenbank nur lesend geöffnet ist
    (Prüfung beim Update vor dem Umschalten) – dann gibt es auch noch keine gelöschten Haltestellen."""
    return any(r[1] == "deleted" for r in conn.execute("PRAGMA table_info(stops)"))


def list_stops(conn: sqlite3.Connection) -> list[StopEntry]:
    """Alle (nicht gelöschten) Haltestellen in Anlage-Reihenfolge."""
    if not _has_table(conn):
        return []
    if _can_delete(conn):
        sql = "SELECT id, name, hafas_id, active, note FROM stops WHERE deleted = 0 ORDER BY id"
    else:
        sql = "SELECT id, name, hafas_id, active, note FROM stops ORDER BY id"
    return [_entry(r) for r in conn.execute(sql).fetchall()]


_STUCK_SQL = (
    "SELECT id, name, hafas_id, active, note FROM stops WHERE hafas_id IS NULL AND active = 1 "
    "AND note != '' AND created_ts <= ? AND deleted = 0 ORDER BY id"
)


def stuck_setups(conn: sqlite3.Connection, now: datetime, min_age: timedelta) -> list[StopEntry]:
    """Aktive Haltestellen, die seit mindestens `min_age` angelegt sind und sich nicht einrichten lassen
    (noch keine HAFAS-ID, aber schon ein Fehlversuch mit Hinweis – meist passt der Name nicht genau)."""
    if not _has_table(conn):
        return []
    sql = _STUCK_SQL if _can_delete(conn) else _STUCK_SQL.replace(" AND deleted = 0", "")
    rows = conn.execute(sql, (to_db_ts(now - min_age),)).fetchall()
    return [_entry(r) for r in rows]


def get(conn: sqlite3.Connection, rowid: int) -> StopEntry:
    if _can_delete(conn):
        sql = "SELECT id, name, hafas_id, active, note FROM stops WHERE id = ? AND deleted = 0"
    else:
        sql = "SELECT id, name, hafas_id, active, note FROM stops WHERE id = ?"
    r = conn.execute(sql, (rowid,)).fetchone()
    if r is None:
        raise StopError("Diese Haltestelle gibt es nicht (mehr).")
    return _entry(r)


def _is_deleted(conn: sqlite3.Connection, rowid: int) -> bool:
    if not _can_delete(conn):
        return False
    r = conn.execute("SELECT deleted FROM stops WHERE id = ?", (rowid,)).fetchone()
    return bool(r and r["deleted"])


def _by_key(conn: sqlite3.Connection, name: str) -> StopEntry | None:
    """Auch gelöschte (damit die Datei sie nicht wieder anlegt)."""
    r = conn.execute(
        "SELECT id, name, hafas_id, active, note FROM stops WHERE name_key = ?", (_key(name),)
    ).fetchone()
    return _entry(r) if r else None


def _by_hafas_id(conn: sqlite3.Connection, hafas_id: str) -> StopEntry | None:
    r = conn.execute(
        "SELECT id, name, hafas_id, active, note FROM stops WHERE hafas_id = ?", (hafas_id,)
    ).fetchone()
    return _entry(r) if r else None


def _insert(conn: sqlite3.Connection, name: str, hafas_id: str | None, now: datetime) -> StopEntry:
    ts = to_db_ts(now)
    with conn:
        cur = conn.execute(
            "INSERT INTO stops (name, name_key, hafas_id, active, note, created_ts, updated_ts) "
            "VALUES (?, ?, ?, 1, '', ?, ?)",
            (name, _key(name), hafas_id, ts, ts),
        )
    assert cur.lastrowid is not None
    return get(conn, cur.lastrowid)


def add_stop(conn: sqlite3.Connection, raw_name: str, now: datetime) -> StopEntry:
    name = normalize_name(raw_name)
    existing = _by_key(conn, name)
    if existing and _is_deleted(conn, existing.rowid):
        ts = to_db_ts(now)
        with conn:
            conn.execute(
                "UPDATE stops SET deleted = 0, active = 1, note = '', updated_ts = ? WHERE id = ?",
                (ts, existing.rowid),
            )
        log.info("Gelöschte Haltestelle wieder angelegt: %s (%s)", existing.name, existing.hafas_id)
        return get(conn, existing.rowid)
    if existing:
        state = "" if existing.active else " (deaktiviert – dort wieder aktivieren)"
        raise StopError(f"„{existing.name}“ gibt es schon{state}.")
    entry = _insert(conn, name, None, now)
    log.info("Haltestelle angelegt: %s (HAFAS-ID wird bei der nächsten Messung ermittelt)", name)
    return entry


_UPDATES = {
    "hafas_id": "UPDATE stops SET hafas_id = ?, updated_ts = ? WHERE id = ?",
    "active": "UPDATE stops SET active = ?, updated_ts = ? WHERE id = ?",
    "note": "UPDATE stops SET note = ?, updated_ts = ? WHERE id = ?",
}


def _end_alarms(conn: sqlite3.Connection, entry: StopEntry, now: datetime) -> None:
    """Alarme einer abgeschalteten Haltestelle still beenden; Sammelalarm, wenn weniger als 2 übrig sind."""
    if entry.hafas_id:
        keys = [f"no_rt_stop:{entry.hafas_id}", f"collector:{entry.hafas_id}"]
        alerts.end_silently(conn, keys, now, "beendet (Haltestelle entfernt)")
    remaining = conn.execute(
        "SELECT COUNT(*) FROM stops WHERE active = 1 AND deleted = 0 AND hafas_id IS NOT NULL"
    ).fetchone()[0]
    if remaining < 2:
        alerts.end_silently(conn, ["no_rt_all"], now, "beendet (weniger als 2 Haltestellen aktiv)")


def _update(conn: sqlite3.Connection, rowid: int, now: datetime, **fields: object) -> None:
    unknown = set(fields) - set(_UPDATES)
    if not fields or unknown:
        raise ValueError(f"unbekannte Felder: {sorted(unknown)}")
    get(conn, rowid)  # gibt es sie?
    with conn:
        for column, value in sorted(fields.items()):
            conn.execute(_UPDATES[column], (value, to_db_ts(now), rowid))


def set_active(conn: sqlite3.Connection, rowid: int, active: bool, now: datetime) -> None:
    _update(conn, rowid, now, active=int(active))
    if not active:
        with conn:
            _end_alarms(conn, get(conn, rowid), now)
    log.info("Haltestelle %s: %s", get(conn, rowid).name, "aktiviert" if active else "deaktiviert")


def set_note(conn: sqlite3.Connection, rowid: int, note: str, now: datetime) -> None:
    _update(conn, rowid, now, note=note[:500])


def set_hafas_id(conn: sqlite3.Connection, rowid: int, hafas_id: str, now: datetime) -> None:
    _update(conn, rowid, now, hafas_id=hafas_id, note="")


def delete_stop(conn: sqlite3.Connection, rowid: int, now: datetime) -> None:
    """Löschen: ohne HAFAS-ID wirklich entfernen, sonst ausblenden (Messdaten bleiben erhalten)."""
    entry = get(conn, rowid)
    with conn:
        if entry.pending:
            conn.execute("DELETE FROM stops WHERE id = ? AND hafas_id IS NULL", (rowid,))
        else:
            conn.execute(
                "UPDATE stops SET deleted = 1, active = 0, updated_ts = ? WHERE id = ?",
                (to_db_ts(now), rowid),
            )
            _end_alarms(conn, entry, now)
    log.info(
        "Haltestelle gelöscht: %s%s", entry.name, "" if entry.pending else " (Messdaten bleiben erhalten)"
    )


def sync_from_config(conn: sqlite3.Connection, cfg: Config, now: datetime) -> int:
    """Haltestellen aus monitor.toml übernehmen, die es (gleiche ID oder gleicher Name) noch nicht gibt."""
    added = 0
    for stop in cfg.stops:
        if _by_hafas_id(conn, stop.id) or _by_key(conn, stop.name):
            continue
        _insert(conn, _clean(stop.name) or stop.id, stop.id, now)
        log.info("Haltestelle aus der Konfigurationsdatei übernommen: %s (%s)", stop.name, stop.id)
        added += 1
    return added


def effective(conn: sqlite3.Connection, cfg: Config, sync: bool = True) -> tuple[Config, list[StopEntry]]:
    """Konfiguration mit den aktiven, eingerichteten Haltestellen + Liste der noch einzurichtenden.

    sync=False liest nur (z. B. Prüfung vor dem Umschalten beim Update); ohne Tabelle gilt die Datei.
    """
    if not _has_table(conn):
        return cfg, []
    if sync:
        sync_from_config(conn, cfg, datetime.now(cfg.tz))
    entries = [e for e in list_stops(conn) if e.active]
    ready = tuple(Stop(e.hafas_id, e.name) for e in entries if e.hafas_id is not None)
    return replace(cfg, stops=ready), [e for e in entries if e.pending]


def as_stop(entry: StopEntry) -> Stop:
    """Messauftrag; ohne HAFAS-ID sucht der Collector nur über den Namen."""
    return Stop(entry.hafas_id or "", entry.name)


def record_result(conn: sqlite3.Connection, stop: Stop, result: RunResult, now: datetime) -> RunResult | None:
    """Messergebnis einer Haltestelle verbuchen; liefert das zu speichernde Ergebnis (oder None).

    Neue Haltestelle: HAFAS-ID aus der Tafel-Anfrage übernehmen, Messung unter dieser ID speichern.
    Ohne ID (Name passt nicht, Fehler) wird nichts gespeichert, der Grund steht als Hinweis im Dashboard.
    """
    entry = _by_key(conn, stop.name) if _has_table(conn) else None
    if entry is None:
        return result if stop.id else None
    ids = result.board_stop_ids
    if entry.pending:
        if not ids:
            set_note(conn, entry.rowid, result.error or "keine Abfahrtstafel gefunden", now)
            return None
        new_id = ids[0]
        other = _by_hafas_id(conn, new_id)
        if other and other.rowid != entry.rowid:
            gone = " – gelöscht, unter diesem Namen neu anlegen" if _is_deleted(conn, other.rowid) else ""
            set_note(
                conn,
                entry.rowid,
                f"Diese Haltestelle gibt es schon als „{other.name}“ ({new_id}{gone}).",
                now,
            )
            return None
        set_hafas_id(conn, entry.rowid, new_id, now)
        log.info("Haltestelle %s eingerichtet: HAFAS-ID %s", entry.name, new_id)
        departures = [replace(d, stop_id=new_id) for d in result.departures]
        return replace(result, stop_id=new_id, departures=departures)
    if ids and entry.hafas_id not in ids:
        set_note(conn, entry.rowid, f"RMV meldet für diesen Namen HAFAS-ID {', '.join(ids)}", now)
    elif result.ok and entry.note:
        set_note(conn, entry.rowid, "", now)
    return result
