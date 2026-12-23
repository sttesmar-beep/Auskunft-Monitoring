"""Einstellungen aus dem Dashboard: Alarme, Mail-Empfänger, Takt und Betriebszeit.

- Gespeichert in der Datenbank (Tabelle `settings`, Wert als JSON); sie überschreiben `monitor.toml`.
  Was nicht gespeichert ist, kommt aus der Datei („Standard“).
- Jede Änderung landet im Änderungsprotokoll (`settings_log`), das das Dashboard anzeigt.
- Geprüft wird mit denselben Regeln wie die Datei (config.validate_*), zusätzlich mit den Grenzen hier.
- Zugangsdaten für den Mailversand (SMTP) gehören **nicht** hierher: sie bleiben in monitor.env (chmod 600).
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from dataclasses import dataclass, replace
from datetime import datetime, time
from typing import Any

from rmv_monitor import config
from rmv_monitor.alerts import KIND_LABELS
from rmv_monitor.config import Config, ConfigError, MailConfig
from rmv_monitor.db import from_db_ts, to_db_ts

log = logging.getLogger(__name__)

WEEKDAYS = {1: "Mo", 2: "Di", 3: "Mi", 4: "Do", 5: "Fr", 6: "Sa", 7: "So"}
MAX_RECIPIENTS = 20
_EMAIL_RE = re.compile(r'^[^\s@<>,;"]+@[^\s@<>,;"]+\.[^\s@<>,;".]{2,}$')
_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


class SettingError(ValueError):
    """Ungültige Eingabe; Text ist für das Dashboard gedacht."""


@dataclass(frozen=True)
class Setting:
    key: str
    label: str
    kind: str  # int, bool, pct, time, weekdays, kinds, emails, lines
    lo: int = 0
    hi: int = 0


SETTINGS: tuple[Setting, ...] = (
    Setting("schedule.interval_min", "Messtakt in Minuten", "int", 10, 240),
    Setting("schedule.start", "Betriebszeit von", "time"),
    Setting("schedule.end", "Betriebszeit bis", "time"),
    Setting("schedule.weekdays", "Wochentage", "weekdays"),
    Setting(
        "schedule.parallel", "Gleichzeitige Abfragen (versetzt gestartet)", "int", 1, config.MAX_PARALLEL
    ),
    Setting("schedule.direct_query", "Mischbetrieb (übrige Haltestellen direkt, ohne Browser)", "bool"),
    Setting("schedule.browser_sample", "Stichprobe im Browser je Runde", "int", 1, config.MAX_BROWSER_SAMPLE),
    Setting("schedule.keep_days", "Messdaten aufbewahren in Tagen (0 = unbegrenzt)", "int", 0, 3650),
    Setting(
        "alerts.no_rt_all_minutes",
        "Keine Echtzeit an allen Haltestellen: nach Minuten (0 = aus)",
        "int",
        0,
        1440,
    ),
    Setting(
        "alerts.no_rt_stop_minutes", "Keine Echtzeit an Haltestelle: nach Minuten (0 = aus)", "int", 0, 1440
    ),
    Setting("alerts.collector_failed_runs", "Erfassung gestört: nach Messungen in Folge", "int", 1, 100),
    Setting(
        "alerts.outage_window_min",
        "Ausfall Betreiber: Minuten ohne Prognose an allen Haltestellen",
        "int",
        10,
        1440,
    ),
    Setting(
        "alerts.outage_min_trips", "Ausfall Betreiber: mindestens Fahrten in dieser Zeit", "int", 1, 1000
    ),
    Setting("alerts.outage_baseline_quote", "Ausfall Betreiber: sonst mindestens diese Quote", "pct"),
    Setting(
        "alerts.outage_baseline_days",
        "Ausfall Betreiber: Vergleichszeitraum in Tagen",
        "int",
        1,
        config.ALERT_DAYS_MAX,
    ),
    Setting(
        "alerts.outage_baseline_min_trips",
        "Ausfall Betreiber: Vergleich mindestens Fahrten",
        "int",
        1,
        100_000,
    ),
    Setting("alerts.low_quote_threshold", "Quote niedrig: Schwelle (0 = aus)", "pct"),
    Setting("alerts.low_quote_window_min", "Quote niedrig: Zeitfenster in Minuten", "int", 10, 1440),
    Setting("alerts.low_quote_min_trips", "Quote niedrig: mindestens Fahrten", "int", 1, 100_000),
    Setting("alerts.never_rt_days", "Nie Echtzeit: Zeitraum in Tagen", "int", 1, config.ALERT_DAYS_MAX),
    Setting("alerts.never_rt_min_trips", "Nie Echtzeit: mindestens Fahrten", "int", 1, 100_000),
    Setting(
        "alerts.always_on_time_days",
        "Prognose = Soll: Zeitraum in Tagen (0 = aus)",
        "int",
        0,
        config.ALERT_DAYS_MAX,
    ),
    Setting("alerts.always_on_time_min_trips", "Prognose = Soll: mindestens Fahrten", "int", 1, 100_000),
    Setting(
        "alerts.implausible_runs", "Erfassung unplausibel: nach Messungen in Folge (0 = aus)", "int", 0, 100
    ),
    Setting(
        "alerts.implausible_min_share", "Erfassung unplausibel: weniger Abfahrten als üblich, Anteil", "pct"
    ),
    Setting("alerts.slow_cycle_share", "Messrunde zu lang: Anteil des Messtakts (0 = aus)", "pct"),
    Setting("alerts.reminder_hours", "Erinnerung an aktive Alarme nach Stunden", "int", 1, 168),
    Setting("alerts.off_kinds", "Abgeschaltete Alarmarten", "kinds"),
    Setting("alerts.mail_kinds", "Alarmarten per Mail", "kinds"),
    Setting("alerts.teams_kinds", "Alarmarten per Teams", "kinds"),
    Setting("alerts.watched_lines", "Überwachte Linien", "lines"),
    Setting("mail.recipients", "Mail-Empfänger", "emails"),
)
BY_KEY = {s.key: s for s in SETTINGS}
# Früher einstellbar, heute ohne Wirkung: gespeicherte Werte still übergehen (kein Fehler, keine Warnung)
RETIRED = frozenset({"alerts.outage_consecutive_runs"})


def _spec(key: str) -> Setting:
    try:
        return BY_KEY[key]
    except KeyError:
        raise SettingError(f"Unbekannte Einstellung: {key}") from None


def _parse_time(s: Setting, value: Any) -> time:
    if isinstance(value, time):
        t = value.replace(second=0, microsecond=0, tzinfo=None)
    else:
        m = _TIME_RE.match(str(value).strip())
        if not m or int(m[1]) > 23 or int(m[2]) > 59:
            raise SettingError(f"{s.label}: keine gültige Uhrzeit (HH:MM)")
        t = time(int(m[1]), int(m[2]))
    return time(23, 59, 59) if t == time(23, 59) else t  # 23:59 = bis Betriebsende (wie „24:00“ in der Datei)


def _parse_emails(s: Setting, value: Any) -> tuple[str, ...]:
    items = re.split(r"[,;\s]+", value) if isinstance(value, str) else list(value)
    out: list[str] = []
    for raw in items:
        addr = str(raw).strip()
        if not addr:
            continue
        if len(addr) > 254 or not _EMAIL_RE.match(addr):
            raise SettingError(f"„{addr[:80]}“ ist keine gültige Mailadresse.")
        if addr.casefold() not in {a.casefold() for a in out}:
            out.append(addr)
    if len(out) > MAX_RECIPIENTS:
        raise SettingError(f"{s.label}: höchstens {MAX_RECIPIENTS} Adressen.")
    return tuple(out)


def parse_value(key: str, value: Any) -> Any:
    """Eingabe prüfen und in die Form der Konfiguration bringen (Tupel statt Listen, time statt Text)."""
    s = _spec(key)
    if s.kind == "int":
        if isinstance(value, bool) or not isinstance(value, int | float) or int(value) != value:
            raise SettingError(f"{s.label}: bitte eine ganze Zahl von {s.lo} bis {s.hi}.")
        if not s.lo <= value <= s.hi:
            raise SettingError(f"{s.label}: bitte eine ganze Zahl von {s.lo} bis {s.hi}.")
        if key == "schedule.keep_days" and 0 < value < config.KEEP_DAYS_MIN:
            raise SettingError(
                f"{s.label}: 0 (unbegrenzt) oder mindestens {config.KEEP_DAYS_MIN} – Alarme vergleichen mit "
                f"bis zu {config.ALERT_DAYS_MAX} Tagen."
            )
        return int(value)
    if s.kind == "bool":
        if not isinstance(value, bool):
            raise SettingError(f"{s.label}: an oder aus.")
        return value
    if s.kind == "pct":
        if isinstance(value, bool) or not isinstance(value, int | float) or not 0 <= value <= 1:
            raise SettingError(f"{s.label}: Anteil von 0 bis 100 %.")
        return round(float(value), 4)
    if s.kind == "time":
        return _parse_time(s, value)
    if s.kind == "weekdays":
        if not isinstance(value, list | tuple) or not value or any(d not in WEEKDAYS for d in value):
            raise SettingError(f"{s.label}: mindestens ein Wochentag (Mo–So).")
        return tuple(sorted(set(value)))
    if s.kind == "kinds":
        if not isinstance(value, list | tuple) or any(k not in config.ALERT_KINDS for k in value):
            raise SettingError(f"{s.label}: unbekannte Alarmart.")
        return tuple(k for k in config.ALERT_KINDS if k in value)
    if s.kind == "lines":
        try:
            return config.watched_lines(value)
        except ConfigError as exc:
            raise SettingError(str(exc)) from None
    return _parse_emails(s, value)


def _line_dict(w: config.WatchedLine) -> dict[str, Any]:
    d: dict[str, Any] = {f: getattr(w, f) for f in config.WATCH_FIELDS}
    for f in ("active_from", "active_to"):
        d[f] = d[f].strftime("%H:%M") if d[f] else None
    return d


def describe_line(w: config.WatchedLine) -> str:
    via = {(True, True): "Mail und Teams", (True, False): "nur Mail", (False, True): "nur Teams"}.get(
        (w.mail, w.teams), "nur Dashboard"
    )
    when = (
        f"{w.active_from:%H:%M}–{w.active_to:%H:%M}"
        if w.active_from and w.active_to and w.active_from != w.active_to
        else "ganztags"
    )
    return f"{w.line} ({w.window_min} min, {w.min_trips} Fahrten, {via}, {when})"


def _encode(value: Any) -> str:
    if isinstance(value, tuple) and value and isinstance(value[0], config.WatchedLine):
        return json.dumps([_line_dict(w) for w in value], ensure_ascii=False)
    if isinstance(value, time):
        return json.dumps(value.strftime("%H:%M"))
    if isinstance(value, tuple):
        return json.dumps(list(value), ensure_ascii=False)
    return json.dumps(value)


def describe(key: str, value: Any) -> str:
    """Wert lesbar für Dashboard und Änderungsprotokoll; None = Standard aus der Datei."""
    if value is None:
        return "Standard"
    s = BY_KEY.get(key)
    if s is None:
        return str(value)
    if s.kind == "bool":
        return "an" if value else "aus"
    if s.kind == "pct":
        return f"{value * 100:.0f} %"
    if s.kind == "time":
        return str(value.strftime("%H:%M"))
    if s.kind == "weekdays":
        return ", ".join(WEEKDAYS[d] for d in value)
    if s.kind == "kinds":
        return ", ".join(KIND_LABELS.get(k, k) for k in value) or "–"
    if s.kind == "emails":
        return ", ".join(value) or "–"
    if s.kind == "lines":
        return "; ".join(describe_line(w) for w in value) or "keine"
    return str(value)


def _has_tables(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = 'settings'"
    ).fetchone()
    return bool(row[0] == 1)


def stored(conn: sqlite3.Connection) -> dict[str, Any]:
    """Gespeicherte, gültige Einstellungen; Ungültiges wird protokolliert und ignoriert."""
    if not _has_tables(conn):
        return {}
    out: dict[str, Any] = {}
    for row in conn.execute("SELECT key, value FROM settings ORDER BY key"):
        if row["key"] in RETIRED:
            continue
        try:
            out[row["key"]] = parse_value(row["key"], json.loads(row["value"]))
        except (ValueError, TypeError) as exc:  # json.JSONDecodeError ist ein ValueError
            log.warning("Einstellung %s in der Datenbank ignoriert: %s", row["key"], exc)
    return out


def _write_log(conn: sqlite3.Connection, key: str, old: str | None, new: str | None, now: datetime) -> None:
    conn.execute(
        "INSERT INTO settings_log (ts, key, old_value, new_value) VALUES (?, ?, ?, ?)",
        (to_db_ts(now), key, old, new),
    )


def _set(conn: sqlite3.Connection, key: str, value: Any, old: Any, now: datetime) -> None:
    conn.execute(
        "INSERT INTO settings (key, value, updated_ts) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_ts = excluded.updated_ts",
        (key, _encode(value), to_db_ts(now)),
    )
    _write_log(conn, key, None if old is None else _encode(old), _encode(value), now)
    log.info("Einstellung %s: %s -> %s", key, describe(key, old), describe(key, value))


def _delete(conn: sqlite3.Connection, key: str, now: datetime) -> bool:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if row is None:
        return False
    conn.execute("DELETE FROM settings WHERE key = ?", (key,))
    _write_log(conn, key, row["value"], None, now)
    log.info("Einstellung %s: zurück auf Standard", key)
    return True


def set_value(conn: sqlite3.Connection, key: str, value: Any, now: datetime) -> bool:
    """Eine Einstellung speichern; False, wenn sie schon so gespeichert war."""
    new = parse_value(key, value)
    old = stored(conn).get(key)
    if old == new:
        return False
    with conn:
        _set(conn, key, new, old, now)
    return True


def reset(conn: sqlite3.Connection, key: str, now: datetime) -> bool:
    """Auf den Wert aus der Datei zurücksetzen; False, wenn nichts gespeichert war."""
    with conn:
        return _delete(conn, key, now)


def reset_all(conn: sqlite3.Connection, now: datetime) -> int:
    keys = [r[0] for r in conn.execute("SELECT key FROM settings ORDER BY key")]
    with conn:
        return sum(_delete(conn, k, now) for k in keys)


def current_values(cfg: Config, mail: MailConfig | None = None) -> dict[str, Any]:
    """Werte einer Konfiguration je Einstellung (für das Formular und den Vergleich mit der Datei)."""
    out: dict[str, Any] = {}
    for s in SETTINGS:
        section, name = s.key.split(".", 1)
        if section == "mail":
            out[s.key] = (mail or config.mail_config()).recipients
        else:
            out[s.key] = getattr(getattr(cfg, section), name)
    return out


def save_form(
    conn: sqlite3.Connection,
    file_cfg: Config,
    values: dict[str, Any],
    now: datetime,
    file_mail: MailConfig | None = None,
) -> list[str]:
    """Formular speichern: alles prüfen, dann alles oder nichts. Wert wie in der Datei = kein Eintrag.

    Liefert die geänderten Schlüssel (Reihenfolge wie SETTINGS).
    """
    defaults = current_values(file_cfg, file_mail)
    parsed: dict[str, Any] = {}
    for s in SETTINGS:
        if s.key not in values:
            continue
        raw = values[s.key]
        # unverändert wie in der Datei: nicht prüfen (die Datei darf z. B. einen kürzeren Takt haben)
        parsed[s.key] = None if raw == defaults[s.key] else parse_value(s.key, raw)
        if parsed[s.key] is not None and parsed[s.key] == defaults[s.key]:
            parsed[s.key] = None
    current = stored(conn)
    stored_keys = {r[0] for r in conn.execute("SELECT key FROM settings")}
    changed: list[str] = []
    with conn:
        for key, new in parsed.items():
            if new is None:
                if key in stored_keys:
                    _delete(conn, key, now)
                    changed.append(key)
            elif current.get(key) != new or key not in stored_keys:
                _set(conn, key, new, current.get(key), now)
                changed.append(key)
    return changed


def apply(conn: sqlite3.Connection, cfg: Config) -> Config:
    """Konfiguration mit den Einstellungen aus der Datenbank; ungültige Kombinationen -> Datei gilt."""
    values = stored(conn)
    if not values:
        return cfg
    sched = {k.split(".", 1)[1]: v for k, v in values.items() if k.startswith("schedule.")}
    alert = {k.split(".", 1)[1]: v for k, v in values.items() if k.startswith("alerts.")}
    schedule, alerts = cfg.schedule, cfg.alerts
    try:
        schedule = config.validate_schedule(replace(cfg.schedule, **sched))
    except ConfigError as exc:
        log.warning("Einstellungen zum Takt ignoriert: %s", exc)
    try:
        alerts = config.validate_alerts(replace(cfg.alerts, **alert))
    except ConfigError as exc:
        log.warning("Einstellungen zu den Alarmen ignoriert: %s", exc)
    return replace(cfg, schedule=schedule, alerts=alerts)


def mail_config(conn: sqlite3.Connection, base: MailConfig) -> MailConfig:
    """Mail-Zugang aus monitor.env, Empfänger aus dem Dashboard (falls dort eingetragen)."""
    recipients = stored(conn).get("mail.recipients")
    return base if recipients is None else replace(base, recipients=recipients)


@dataclass(frozen=True)
class LogEntry:
    ts: datetime
    key: str
    label: str
    old: str
    new: str


def _describe_json(key: str, raw: str | None) -> str:
    if raw is None:
        return "Standard"
    try:
        return describe(key, parse_value(key, json.loads(raw)))
    except (ValueError, TypeError):
        return raw


def history(conn: sqlite3.Connection, limit: int = 100) -> list[LogEntry]:
    """Änderungsprotokoll, neueste zuerst."""
    if not _has_tables(conn):
        return []
    rows = conn.execute(
        "SELECT ts, key, old_value, new_value FROM settings_log ORDER BY id DESC LIMIT ?", (limit,)
    ).fetchall()
    return [
        LogEntry(
            ts=from_db_ts(r["ts"]),
            key=r["key"],
            label=BY_KEY[r["key"]].label if r["key"] in BY_KEY else r["key"],
            old=_describe_json(r["key"], r["old_value"]),
            new=_describe_json(r["key"], r["new_value"]),
        )
        for r in rows
    ]
