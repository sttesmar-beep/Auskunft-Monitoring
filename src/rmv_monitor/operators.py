"""Betreiber: Ausblendliste und Zuordnung zu ITCS-Systemen (Dashboard: „Betreiber & ITCS verwalten“).

- Ausgeblendete Betreiber fehlen in allen Ansichten, Quoten und Alarmen; ihre Messdaten bleiben gespeichert
  (wieder einblenden zeigt auch die Vergangenheit). Gefiltert wird in `metrics` (eine Stelle).
- ITCS-Zuordnung: je Zeile ITCS-System, „rms-RBL“ (im Haus gehostet: Ja/Nein) und Betreiber, eingefügt als
  Text aus der Tabellenkalkulation (Tabulator oder Semikolon). Doppellieferungen werden übergangen.
- Ein Betreiber kann zu mehreren Systemen gehören; dann ist er keinem einzelnen zuzuordnen
  (Wabe „mehrere Systeme“) und zählt im Filter rms-RBL nur, wenn alle seine Systeme gleich sind.
- Jede Änderung landet im Änderungsprotokoll (settings_log) wie die Einstellungen.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime

from rmv_monitor.db import to_db_ts

log = logging.getLogger(__name__)

MULTI = "mehrere Systeme"
UNASSIGNED = "ohne Zuordnung"
RMS_ALL, RMS_ONLY, RMS_WITHOUT = "alle", "nur rms-RBL", "ohne rms-RBL"
RMS_FILTERS = (RMS_ALL, RMS_ONLY, RMS_WITHOUT)
LOG_HIDDEN = "betreiber.ausgeblendet"
LOG_ITCS = "betreiber.itcs"
MAX_NAME = 200


@dataclass(frozen=True)
class Assignment:
    itcs: str
    rms: bool
    operator: str


@dataclass(frozen=True)
class OperatorView:
    """Ausblendliste und ITCS-Zuordnung, wie sie für Filter und Waben gebraucht werden."""

    hidden: frozenset[str] = frozenset()
    systems: dict[str, tuple[str, ...]] = field(default_factory=dict)  # Betreiber -> ITCS-Systeme
    rms: dict[str, bool] = field(default_factory=dict)  # ITCS-System -> im Haus

    @property
    def has_itcs(self) -> bool:
        return bool(self.systems)

    def itcs_group(self, operator: str) -> str:
        """Das eine ITCS-System des Betreibers, sonst MULTI bzw. UNASSIGNED."""
        found = self.systems.get(operator, ())
        if len(found) == 1:
            return found[0]
        return MULTI if found else UNASSIGNED

    def rms_class(self, operator: str) -> bool | None:
        """True = alle Systeme im Haus, False = keins, None = gemischt oder ohne Zuordnung."""
        flags = {self.rms[s] for s in self.systems.get(operator, ())}
        return next(iter(flags)) if len(flags) == 1 else None

    def allowed(self, rms_filter: str) -> frozenset[str] | None:
        """Betreiber, die der Filter rms-RBL zulässt; None = alle."""
        if rms_filter == RMS_ALL or not self.systems:
            return None
        want = rms_filter == RMS_ONLY
        return frozenset(op for op in self.systems if self.rms_class(op) is want)

    def itcs_allowed(self, rms_filter: str, group: str) -> bool:
        """ITCS-Wabe: ein System passt zum Filter (MULTI/UNASSIGNED nur bei „alle“)."""
        if rms_filter == RMS_ALL:
            return True
        if group not in self.rms:
            return False
        return self.rms[group] is (rms_filter == RMS_ONLY)


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = ?", (name,))
    return bool(row.fetchone()[0])


def hidden(conn: sqlite3.Connection) -> dict[str, str]:
    """Ausgeblendete Betreiber -> Grund (alphabetisch); leer bei einer Datenbank vor Schema 7."""
    if not _has_table(conn, "operator_hidden"):
        return {}
    rows = conn.execute("SELECT operator, reason FROM operator_hidden ORDER BY operator")
    return {r[0]: r[1] for r in rows}


def hidden_names(conn: sqlite3.Connection) -> frozenset[str]:
    return frozenset(hidden(conn))


def _log(conn: sqlite3.Connection, key: str, old: object, new: object, now: datetime) -> None:
    conn.execute(
        "INSERT INTO settings_log (ts, key, old_value, new_value) VALUES (?, ?, ?, ?)",
        (
            to_db_ts(now),
            key,
            None if old is None else json.dumps(old, ensure_ascii=False),
            None if new is None else json.dumps(new, ensure_ascii=False),
        ),
    )


def _clean_name(operator: str) -> str:
    name = " ".join(str(operator).split())
    if not name:
        raise ValueError("Bitte einen Betreiber angeben.")
    if len(name) > MAX_NAME:
        raise ValueError(f"Betreibername zu lang (höchstens {MAX_NAME} Zeichen).")
    return name


def hide(conn: sqlite3.Connection, operator: str, reason: str, now: datetime) -> bool:
    """Betreiber ausblenden; False, wenn er schon ausgeblendet war."""
    name = _clean_name(operator)
    reason = " ".join(str(reason).split())[:MAX_NAME]
    with conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO operator_hidden (operator, reason, created_ts) VALUES (?, ?, ?)",
            (name, reason, to_db_ts(now)),
        )
        if cur.rowcount:
            _log(conn, LOG_HIDDEN, None, {"betreiber": name, "grund": reason}, now)
            log.info("Betreiber ausgeblendet: %s", name)
    return bool(cur.rowcount)


def unhide(conn: sqlite3.Connection, operator: str, now: datetime) -> bool:
    """Betreiber wieder einblenden; False, wenn er nicht ausgeblendet war."""
    row = conn.execute("SELECT reason FROM operator_hidden WHERE operator = ?", (operator,)).fetchone()
    if row is None:
        return False
    with conn:
        conn.execute("DELETE FROM operator_hidden WHERE operator = ?", (operator,))
        _log(conn, LOG_HIDDEN, {"betreiber": operator, "grund": row[0]}, None, now)
    log.info("Betreiber wieder eingeblendet: %s", operator)
    return True


def assignments(conn: sqlite3.Connection) -> list[Assignment]:
    """ITCS-Zuordnung, sortiert nach System-Nummer, dann Betreiber."""
    if not _has_table(conn, "operator_itcs"):
        return []
    rows = conn.execute("SELECT itcs, rms, operator FROM operator_itcs ORDER BY itcs, operator").fetchall()
    out = [Assignment(r[0], bool(r[1]), r[2]) for r in rows]
    return sorted(out, key=lambda a: (itcs_sort_key(a.itcs), a.operator.casefold()))


def itcs_sort_key(itcs: str) -> tuple[int, str]:
    m = re.match(r"\s*(\d+)", itcs)
    return (int(m[1]) if m else 10**9, itcs.casefold())


def load_view(conn: sqlite3.Connection) -> OperatorView:
    systems: dict[str, list[str]] = defaultdict(list)
    rms: dict[str, bool] = {}
    for a in assignments(conn):
        if a.itcs not in systems[a.operator]:
            systems[a.operator].append(a.itcs)
        rms[a.itcs] = a.rms
    return OperatorView(hidden=hidden_names(conn), systems={k: tuple(v) for k, v in systems.items()}, rms=rms)


# Umlaute, die beim Kopieren als UTF-8 im falschen Zeichensatz gelesen wurden („GieÃen“, „SÃ¼dwest“).
_MOJIBAKE = {
    "Ã¤": "ä",
    "Ã¶": "ö",
    "Ã¼": "ü",
    "Ã„": "Ä",
    "Ã–": "Ö",
    "Ãœ": "Ü",
    "ÃŸ": "ß",
    "Ã©": "é",
    "Ã¨": "è",
}


def repair_text(text: str) -> str:
    """Kaputte Umlaute reparieren; ein einzelnes „Ã“ (zweites Byte beim Kopieren verloren) ist meist „ß“."""
    if "Ã" not in text and "ï»¿" not in text:
        return text
    try:
        fixed = text.encode("cp1252").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        fixed = text.replace("ï»¿", "")
        for bad, good in _MOJIBAKE.items():
            fixed = fixed.replace(bad, good)
        fixed = re.sub("Ã[\x80-\x9f]?", "ß", fixed)
    return fixed.lstrip("\ufeff")


_YES = {"ja", "j", "yes", "y", "1", "x", "true", "wahr"}
_NO = {"nein", "n", "no", "0", "", "false", "falsch"}


def parse_itcs_text(text: str) -> tuple[list[Assignment], list[str]]:
    """Text aus der Tabellenkalkulation lesen: ITCS-System, rms-RBL (Ja/Nein), Betreiber.

    Liefert die Zuordnungen (sortiert, ohne Dubletten) und Hinweise zu übergangenen Zeilen.
    Fehler (z. B. ein System mal mit „Ja“, mal mit „Nein“) -> ValueError, nichts wird übernommen.
    """
    rows: dict[tuple[str, str], Assignment] = {}
    rms_of: dict[str, bool] = {}
    notes: list[str] = []
    for no, raw in enumerate(repair_text(text).splitlines(), start=1):
        if not raw.strip():
            continue
        parts = [p.strip() for p in (raw.split("\t") if "\t" in raw else raw.split(";"))]
        parts = [p for p in parts if p] if len(parts) > 3 else parts
        if len(parts) < 3 or not parts[0] or not parts[2]:
            if any(parts):
                notes.append(f"Zeile {no} übergangen (nicht drei Spalten): {raw.strip()[:80]}")
            continue
        itcs, flag, operator = " ".join(parts[0].split()), parts[1].casefold(), _clean_name(parts[2])
        if no == 1 and ("betreiber" in operator.casefold() or "itcs" in itcs.casefold()):
            continue  # Kopfzeile
        if "doppellieferung" in itcs.casefold():
            notes.append(f"Zeile {no} übergangen (Doppellieferung): {itcs} – {operator}")
            continue
        if flag in _YES:
            rms = True
        elif flag in _NO:
            rms = False
        else:
            raise ValueError(f"Zeile {no}: rms-RBL muss Ja oder Nein sein, nicht „{parts[1][:20]}“.")
        if len(itcs) > MAX_NAME:
            raise ValueError(f"Zeile {no}: ITCS-Name zu lang.")
        if rms_of.setdefault(itcs, rms) != rms:
            raise ValueError(f"ITCS {itcs} steht einmal mit „Ja“ und einmal mit „Nein“ (Zeile {no}).")
        rows[(itcs, operator)] = Assignment(itcs, rms, operator)
    out = sorted(rows.values(), key=lambda a: (itcs_sort_key(a.itcs), a.operator.casefold()))
    return out, notes


def replace_assignments(conn: sqlite3.Connection, rows: list[Assignment], now: datetime) -> int:
    """Ganze Zuordnung ersetzen (alles oder nichts); Anzahl Zeilen."""
    old = [[a.itcs, a.rms, a.operator] for a in assignments(conn)]
    new = [[a.itcs, a.rms, a.operator] for a in rows]
    with conn:
        conn.execute("DELETE FROM operator_itcs")
        conn.executemany(
            "INSERT INTO operator_itcs (itcs, rms, operator) VALUES (?, ?, ?)",
            [(a.itcs, int(a.rms), a.operator) for a in rows],
        )
        if old != new:
            _log(conn, LOG_ITCS, {"zeilen": len(old)}, {"zeilen": len(new)}, now)
    log.info("ITCS-Zuordnung ersetzt: %d Zeilen (vorher %d)", len(new), len(old))
    return len(rows)


def as_text(rows: list[Assignment]) -> str:
    """Zuordnung als Text zum Kopieren (gleiches Format wie die Eingabe)."""
    return "\n".join(f"{a.itcs}\t{'Ja' if a.rms else 'Nein'}\t{a.operator}" for a in rows)


def seen_operators(conn: sqlite3.Connection, since: datetime, until: datetime | None = None) -> list[str]:
    """Alle Betreiber, die seit `since` (bis vor `until`) an einer Haltestelle vorkamen (alphabetisch, ohne
    leere)."""
    # Obergrenze nur, wenn gesetzt: „? IS NULL OR run_ts < ?“ ließe SQLite bis zum Tabellenende lesen
    end = to_db_ts(until) if until else "9999"
    rows = conn.execute(
        "SELECT DISTINCT operator FROM departures WHERE run_ts >= ? AND run_ts < ? AND operator != '' "
        "ORDER BY operator",
        (to_db_ts(since), end),
    )
    return [r[0] for r in rows]
