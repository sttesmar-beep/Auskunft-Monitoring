"""„Bekannt ohne Echtzeit“: Betreiber oder Linien, von denen man weiß, dass die Auskunft keine Prognose zeigt.

Wirkung (eine Stelle: `GapSet`):
- keine Alarme „Keine Echtzeit an Haltestelle“ (ihre Abfahrten zählen dort nicht mit) und „Nie Echtzeit“;
- sie zählen **weiter** in allen Quoten und Ansichten (anders als ausgeblendete Betreiber);
- zeigt die Auskunft für sie doch eine Prognose, meldet der Alarm „Echtzeit neu da“ (alerts.py).
Gepflegt im Dashboard (Abdeckung → Lücken); jede Änderung im Änderungsprotokoll (settings_log).
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from rmv_monitor.db import to_db_ts

log = logging.getLogger(__name__)

LOG_KEY = "luecke.bekannt"
MAX_TEXT = 200
SEP = " · "  # wie metrics.line_label: „Linie · Betreiber“


@dataclass(frozen=True)
class Gap:
    operator: str
    line: str  # leer = ganzer Betreiber
    note: str
    created: str  # Zeitstempel wie in der Datenbank

    @property
    def label(self) -> str:
        return f"Betreiber {self.operator}" if not self.line else f"Linie {self.line}{SEP}{self.operator}"


@dataclass(frozen=True)
class GapSet:
    """Bekannte Lücken für schnelle Abfragen."""

    operators: frozenset[str] = frozenset()
    lines: frozenset[tuple[str, str]] = frozenset()  # (Linie, Betreiber)

    def __bool__(self) -> bool:
        return bool(self.operators or self.lines)

    def covers(self, line: str, operator: str) -> bool:
        return operator in self.operators or (line, operator) in self.lines

    def covers_label(self, label: str) -> bool:
        """Für Schlüssel „Linie · Betreiber“ (metrics.DIMENSIONS['line'])."""
        line, _, operator = label.rpartition(SEP)
        return self.covers(line, operator) if line else self.covers(label, "")

    def line_labels(self) -> list[str]:
        """Linien als „Linie · Betreiber“ (für SQL-Filter), sortiert."""
        return sorted(f"{line}{SEP}{op}" if op else line for line, op in self.lines)


def _has_table(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'known_gaps'").fetchone()
        is not None
    )


def _clean(value: str) -> str:
    return " ".join(str(value).split())[:MAX_TEXT]


def listing(conn: sqlite3.Connection) -> list[Gap]:
    if not _has_table(conn):
        return []
    rows = conn.execute("SELECT operator, line, note, created_ts FROM known_gaps ORDER BY operator, line")
    return [Gap(r[0], r[1], r[2], r[3]) for r in rows]


def load(conn: sqlite3.Connection) -> GapSet:
    found = listing(conn)
    return GapSet(
        operators=frozenset(g.operator for g in found if not g.line),
        lines=frozenset((g.line, g.operator) for g in found if g.line),
    )


def _log(conn: sqlite3.Connection, old: object, new: object, now: datetime) -> None:
    conn.execute(
        "INSERT INTO settings_log (ts, key, old_value, new_value) VALUES (?, ?, ?, ?)",
        (
            to_db_ts(now),
            LOG_KEY,
            None if old is None else json.dumps(old, ensure_ascii=False),
            None if new is None else json.dumps(new, ensure_ascii=False),
        ),
    )


def mark(conn: sqlite3.Connection, items: Iterable[tuple[str, str]], note: str, now: datetime) -> int:
    """(Betreiber, Linie oder '') als bekannte Lücke eintragen; gibt die Zahl der neuen zurück."""
    n = 0
    text = _clean(note)
    with conn:
        for operator, line in items:
            op, ln = _clean(operator), _clean(line)
            if not op:
                continue
            cur = conn.execute(
                "INSERT OR IGNORE INTO known_gaps (operator, line, note, created_ts) VALUES (?, ?, ?, ?)",
                (op, ln, text, to_db_ts(now)),
            )
            if cur.rowcount:
                n += 1
                _log(conn, None, {"betreiber": op, "linie": ln, "notiz": text}, now)
                log.info("Bekannt ohne Echtzeit: %s %s", op, ln)
    return n


def unmark(conn: sqlite3.Connection, operator: str, line: str, now: datetime) -> bool:
    row = conn.execute(
        "SELECT note FROM known_gaps WHERE operator = ? AND line = ?", (operator, line)
    ).fetchone()
    if row is None:
        return False
    with conn:
        conn.execute("DELETE FROM known_gaps WHERE operator = ? AND line = ?", (operator, line))
        _log(conn, {"betreiber": operator, "linie": line, "notiz": row[0]}, None, now)
    log.info("Nicht mehr bekannt ohne Echtzeit: %s %s", operator, line)
    return True
