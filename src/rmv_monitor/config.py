"""Konfiguration: fachliche Einstellungen aus einer TOML-Datei, Geheimnisse aus Umgebungsvariablen.

Alle Pfade sind per Umgebungsvariable umlenkbar (für Tests und den Container):
- RMV_MONITOR_CONFIG    TOML-Datei mit Haltestellen, Takt, Alarmregeln
- RMV_MONITOR_DB        SQLite-Datei
- RMV_MONITOR_DEBUG_DIR Ordner für Debug-Mitschnitte
"""

from __future__ import annotations

import logging
import os
import re
import tomllib
from dataclasses import dataclass, field, replace
from datetime import time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = "/config/monitor.toml"
DEFAULT_DB_PATH = "/data/monitor.sqlite"
DEFAULT_DEBUG_DIR = "/data/debug"
DEFAULT_BOARD_URL = "https://www.rmv.de/auskunft/rmv/app/#!P|SQ!H|{stop_id}"

_STOP_ID_RE = re.compile(r"^[0-9]{3,12}$")


class ConfigError(ValueError):
    """Konfiguration ist unvollständig oder fehlerhaft."""


# Alarmarten (Bezeichnungen in alerts.KIND_LABELS; ein Test prüft, dass beide Listen übereinstimmen)
ALERT_KINDS = (
    "collector",
    "no_rt_stop",
    "no_rt_all",
    "outage",
    "outage_line",
    "low_quote",
    "never_rt",
    "always_on_time",
    "gap_rt",
    "implausible",
    "slow_cycle",
    "direct",
    "webapp",
)
DEFAULT_MAIL_KINDS = ("no_rt_all", "no_rt_stop", "collector", "implausible", "slow_cycle", "direct", "webapp")
MAX_BROWSER_SAMPLE = 20


@dataclass(frozen=True)
class Stop:
    id: str
    name: str


WATCH_FIELDS = ("line", "window_min", "min_trips", "mail", "teams", "active_from", "active_to")


@dataclass(frozen=True)
class WatchedLine:
    """Ausdrücklich überwachte Linie (Schlüssel wie in der Auswertung: „Linie · Betreiber“)."""

    line: str
    window_min: int = 30  # so lange keine Prognose …
    min_trips: int = 2  # … bei mindestens so vielen Fahrten
    mail: bool = True
    teams: bool = True
    active_from: time | None = None  # Überwachungszeit (lokal); None = ganztags
    active_to: time | None = None

    def active_at(self, t: time) -> bool:
        a, b = self.active_from, self.active_to
        if a is None or b is None or a == b:
            return True
        return a <= t < b if a < b else (t >= a or t < b)  # über Mitternacht

    @property
    def channels(self) -> tuple[str, ...]:
        return tuple(c for c, on in (("mail", self.mail), ("teams", self.teams)) if on)


def _watch_time(value: Any, name: str) -> time | None:
    if value is None or value == "":
        return None
    if isinstance(value, time):
        return value.replace(second=0, microsecond=0, tzinfo=None)
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(value).strip())
    if not m or int(m[1]) > 23 or int(m[2]) > 59:
        raise ConfigError(f"{name}: keine gültige Uhrzeit (HH:MM): {str(value)[:20]!r}")
    return time(int(m[1]), int(m[2]))


def _int(value: Any, name: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int | float) or int(value) != value:
        raise ConfigError(f"{name}: ganze Zahl von {lo} bis {hi}")
    if not lo <= value <= hi:
        raise ConfigError(f"{name}: ganze Zahl von {lo} bis {hi}")
    return int(value)


def watched_line(raw: Any) -> WatchedLine:
    """Eine überwachte Linie aus Datei/Dashboard prüfen (Dict oder WatchedLine)."""
    if isinstance(raw, WatchedLine):
        raw = {f: getattr(raw, f) for f in WATCH_FIELDS}
    if not isinstance(raw, dict):
        raise ConfigError("Überwachte Linie: Eintrag mit line, window_min, min_trips, …")
    unknown = sorted(set(raw) - set(WATCH_FIELDS))
    if unknown:
        raise ConfigError(f"Überwachte Linie: unbekannte Einträge: {', '.join(map(str, unknown))[:80]}")
    line = str(raw.get("line") or "").strip()
    if not line or len(line) > 200:
        raise ConfigError("Überwachte Linie: Linie fehlt (oder länger als 200 Zeichen)")
    start = _watch_time(raw.get("active_from"), f"{line}: Überwachungszeit von")
    end = _watch_time(raw.get("active_to"), f"{line}: Überwachungszeit bis")
    if (start is None) != (end is None):
        raise ConfigError(f"{line}: Überwachungszeit bitte mit von und bis angeben (oder beides leer)")
    for flag in ("mail", "teams"):
        if not isinstance(raw.get(flag, True), bool):
            raise ConfigError(f"{line}: {flag} ist ja/nein (true/false)")
    return WatchedLine(
        line=line,
        window_min=_int(raw.get("window_min", 30), f"{line}: Zeitraum in Minuten", 10, 1440),
        min_trips=_int(raw.get("min_trips", 2), f"{line}: mindestens Fahrten", 1, 1000),
        mail=raw.get("mail", True),
        teams=raw.get("teams", True),
        active_from=start,
        active_to=end,
    )


def watched_lines(value: Any) -> tuple[WatchedLine, ...]:
    if not isinstance(value, list | tuple):
        raise ConfigError("alerts.watched_lines: Liste überwachter Linien")
    out = tuple(watched_line(v) for v in value)
    names = [w.line for w in out]
    dup = sorted({n for n in names if names.count(n) > 1})
    if dup:
        raise ConfigError(f"Überwachte Linie doppelt: {dup[0][:80]}")
    return tuple(sorted(out, key=lambda w: w.line))


# Höchstens so viele gleichzeitige Abfragen (Server mit 1 Prozessorkern: mehr bringt nichts)
MAX_PARALLEL = 2


@dataclass(frozen=True)
class Schedule:
    interval_min: int = 10
    start: time = time(5, 0)
    end: time = time(23, 0)
    weekdays: tuple[int, ...] = (1, 2, 3, 4, 5, 6, 7)  # ISO: 1 = Montag
    pause_between_stops_s: float = 2.0
    parallel: int = 1  # gleichzeitige Abfragen (versetzt, siehe Collector.start_lock); 1 = nacheinander
    keep_days: int = 30  # Messdaten nach so vielen Tagen löschen (nachts); 0 = unbegrenzt aufbewahren
    direct_query: bool = True  # Mischbetrieb: Stichprobe im Browser, übrige direkt (siehe direct.py)
    browser_sample: int = 5  # so viele Haltestellen je Runde im Browser (reihum), nur im Mischbetrieb


@dataclass(frozen=True)
class MetricsConfig:
    horizon_min: int = 30


@dataclass(frozen=True)
class AlertConfig:
    outage_baseline_quote: float = 0.80
    outage_baseline_days: int = 7
    outage_baseline_min_trips: int = 10
    outage_window_min: int = 30  # Betreiber: so lange an allen Haltestellen keine Prognose …
    outage_min_trips: int = 3  # … bei mindestens so vielen Fahrten
    outage_consecutive_runs: int = (
        3  # veraltet (bis Dez. 2026), ohne Wirkung; alte monitor.toml bleibt gültig
    )
    low_quote_threshold: float = 0.0  # 0 = Regel aus
    low_quote_window_min: int = 60
    low_quote_min_trips: int = 20
    never_rt_days: int = 3
    never_rt_min_trips: int = 10
    always_on_time_days: int = 3
    always_on_time_min_trips: int = 20
    collector_failed_runs: int = 3
    no_rt_stop_minutes: int = 15  # 0 = Regel aus
    no_rt_all_minutes: int = 15  # 0 = Regel aus
    implausible_runs: int = 3  # „Erfassung unplausibel“ nach N Messungen in Folge (0 = aus)
    implausible_min_share: float = 0.3  # … mit weniger Abfahrten als dieser Anteil des Üblichen
    slow_cycle_share: float = 0.8  # „Messrunde zu lang“: über diesem Anteil des Takts (0 = aus)
    reminder_hours: int = 24
    off_kinds: tuple[str, ...] = ()  # abgeschaltete Alarmarten
    mail_kinds: tuple[str, ...] = DEFAULT_MAIL_KINDS  # nur diese per Mail, alle anderen nur im Dashboard
    teams_kinds: tuple[str, ...] = DEFAULT_MAIL_KINDS  # nur diese nach Teams (TEAMS_WEBHOOK_URL)
    watched_lines: tuple[WatchedLine, ...] = ()  # Linien-Alarme nur für diese (Mail/Teams je Linie)


@dataclass(frozen=True)
class CollectorConfig:
    board_url: str = DEFAULT_BOARD_URL
    page_timeout_s: float = 45.0
    settle_s: float = 1.0
    consent_wait_s: float = 8.0
    direct_wait_s: float = 0.0


@dataclass(frozen=True)
class Config:
    stops: tuple[Stop, ...]
    timezone: str = "Europe/Berlin"
    schedule: Schedule = field(default_factory=Schedule)
    metrics: MetricsConfig = field(default_factory=MetricsConfig)
    alerts: AlertConfig = field(default_factory=AlertConfig)
    collector: CollectorConfig = field(default_factory=CollectorConfig)

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def stop_name(self, stop_id: str) -> str:
        for stop in self.stops:
            if stop.id == stop_id:
                return stop.name
        return stop_id


@dataclass(frozen=True)
class MailConfig:
    host: str
    port: int
    user: str
    password: str
    starttls: bool
    sender: str
    recipients: tuple[str, ...]

    @property
    def configured(self) -> bool:
        return bool(self.host and self.sender and self.recipients)


def config_path() -> Path:
    return Path(os.environ.get("RMV_MONITOR_CONFIG", DEFAULT_CONFIG_PATH))


def db_path() -> Path:
    return Path(os.environ.get("RMV_MONITOR_DB", DEFAULT_DB_PATH))


def debug_dir() -> Path:
    return Path(os.environ.get("RMV_MONITOR_DEBUG_DIR", DEFAULT_DEBUG_DIR))


def mail_config(env: dict[str, str] | None = None) -> MailConfig:
    e = os.environ if env is None else env
    recipients = tuple(r.strip() for r in e.get("MAIL_TO", "").split(",") if r.strip())
    return MailConfig(
        host=e.get("SMTP_HOST", ""),
        port=int(e.get("SMTP_PORT", "587") or "587"),
        user=e.get("SMTP_USER", ""),
        password=e.get("SMTP_PASSWORD", ""),
        starttls=e.get("SMTP_STARTTLS", "true").lower() not in ("0", "false", "nein", "no"),
        sender=e.get("MAIL_FROM", ""),
        recipients=recipients,
    )


def teams_url(env: dict[str, str] | None = None) -> str:
    """Teams-Webhook aus monitor.env (Geheimnis: nie protokollieren); leer = Teams nicht eingerichtet."""
    e = os.environ if env is None else env
    url = e.get("TEAMS_WEBHOOK_URL", "").strip()
    if url and not url.startswith("https://"):
        log.warning("TEAMS_WEBHOOK_URL ignoriert: muss mit https:// beginnen")
        return ""
    return url


ALERT_DAYS_MAX = 28  # längster Vergleichszeitraum der Alarme, im Dashboard einstellbar
KEEP_DAYS_MIN = 30  # Vergleichszeiträume der Alarme (bis 28 Tage) und Abdeckung (14 Tage) mit Reserve


def validate_schedule(schedule: Schedule) -> Schedule:
    """Prüfen und vereinheitlichen (gilt für Datei und Dashboard)."""
    wd = schedule.weekdays
    if (
        not isinstance(wd, list | tuple)
        or not wd
        or any(isinstance(d, bool) or d not in range(1, 8) for d in wd)
    ):
        raise ConfigError("schedule.weekdays: Liste aus 1 (Mo) bis 7 (So)")
    if isinstance(schedule.interval_min, bool) or not isinstance(schedule.interval_min, int):
        raise ConfigError("schedule.interval_min muss eine ganze Zahl sein")
    if not 1 <= schedule.interval_min <= 240:
        raise ConfigError("schedule.interval_min muss zwischen 1 und 240 liegen")
    if not isinstance(schedule.direct_query, bool):
        raise ConfigError("schedule.direct_query muss true oder false sein")
    sample = schedule.browser_sample
    if isinstance(sample, bool) or not isinstance(sample, int) or not 1 <= sample <= MAX_BROWSER_SAMPLE:
        raise ConfigError(f"schedule.browser_sample muss eine ganze Zahl von 1 bis {MAX_BROWSER_SAMPLE} sein")
    if isinstance(schedule.parallel, bool) or not isinstance(schedule.parallel, int):
        raise ConfigError("schedule.parallel muss eine ganze Zahl sein")
    if not 1 <= schedule.parallel <= MAX_PARALLEL:
        raise ConfigError(f"schedule.parallel muss zwischen 1 und {MAX_PARALLEL} liegen")
    keep = schedule.keep_days
    if (
        isinstance(keep, bool)
        or not isinstance(keep, int)
        or not (keep == 0 or KEEP_DAYS_MIN <= keep <= 3650)
    ):
        raise ConfigError(
            f"schedule.keep_days: 0 (unbegrenzt) oder {KEEP_DAYS_MIN} bis 3650 Tage (Alarme vergleichen mit "
            f"bis zu {ALERT_DAYS_MAX} Tagen)"
        )
    return replace(schedule, weekdays=tuple(sorted(set(wd))))


def _kinds(value: Any, name: str) -> tuple[str, ...]:
    if not isinstance(value, list | tuple) or any(k not in ALERT_KINDS for k in value):
        raise ConfigError(f"alerts.{name}: Liste aus {', '.join(ALERT_KINDS)}")
    return tuple(k for k in ALERT_KINDS if k in value)  # feste Reihenfolge, ohne Dubletten


def validate_alerts(alerts: AlertConfig) -> AlertConfig:
    """Prüfen und vereinheitlichen (gilt für Datei und Dashboard)."""
    for name in ("outage_baseline_quote", "low_quote_threshold", "implausible_min_share", "slow_cycle_share"):
        if not 0 <= getattr(alerts, name) <= 1:
            raise ConfigError(f"alerts.{name} ist ein Anteil zwischen 0 und 1 (z. B. 0.85)")
    if alerts.outage_window_min < 10:
        raise ConfigError("alerts.outage_window_min: mindestens 10 Minuten")
    for name, value in vars(alerts).items():
        if isinstance(value, int | float) and not isinstance(value, bool) and value < 0:
            raise ConfigError(f"alerts.{name} darf nicht negativ sein")
    return replace(
        alerts,
        off_kinds=_kinds(alerts.off_kinds, "off_kinds"),
        mail_kinds=_kinds(alerts.mail_kinds, "mail_kinds"),
        teams_kinds=_kinds(alerts.teams_kinds, "teams_kinds"),
        watched_lines=watched_lines(alerts.watched_lines),
    )


def load_config(path: Path | None = None) -> Config:
    p = path or config_path()
    try:
        raw = tomllib.loads(p.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"Konfigurationsdatei fehlt: {p}") from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Konfigurationsdatei {p} ist kein gültiges TOML: {exc}") from exc
    return parse_config(raw)


def _parse_time(value: Any, name: str) -> time:
    if not isinstance(value, str) or not re.fullmatch(r"\d{1,2}:\d{2}", value):
        raise ConfigError(f"{name} muss als 'HH:MM' angegeben werden, nicht {value!r}")
    h, m = (int(x) for x in value.split(":"))
    if h == 24 and m == 0:
        return time(23, 59, 59)
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ConfigError(f"{name}: ungültige Uhrzeit {value!r}")
    return time(h, m)


def _section(raw: dict[str, Any], name: str) -> dict[str, Any]:
    value = raw.get(name, {})
    if not isinstance(value, dict):
        raise ConfigError(f"[{name}] muss ein Abschnitt sein")
    return value


def _fill[T](cls: type[T], values: dict[str, Any], section: str) -> T:
    known = set(cls.__dataclass_fields__)  # type: ignore[attr-defined]
    unknown = sorted(set(values) - known)
    if unknown:
        raise ConfigError(f"[{section}] unbekannte Einträge: {', '.join(unknown)}")
    return cls(**values)


def parse_config(raw: dict[str, Any]) -> Config:
    # Haltestellen in der Datei sind optional: sie werden in die Datenbank übernommen (siehe stops.py),
    # neue legt man im Dashboard an.
    stops_raw = raw.get("stops", [])
    if not isinstance(stops_raw, list):
        raise ConfigError("[[stops]] muss eine Liste von Haltestellen sein")
    stops: list[Stop] = []
    for i, s in enumerate(stops_raw, start=1):
        if not isinstance(s, dict):
            raise ConfigError(f"Haltestelle {i}: Eintrag muss id und name enthalten")
        stop_id = str(s.get("id", "")).strip()
        if not _STOP_ID_RE.match(stop_id):
            raise ConfigError(f"Haltestelle {i}: ungültige HAFAS-ID {stop_id!r} (nur Ziffern)")
        name = str(s.get("name") or stop_id).strip()
        stops.append(Stop(id=stop_id, name=name))
    ids = [s.id for s in stops]
    if len(ids) != len(set(ids)):
        raise ConfigError("Haltestellen-IDs doppelt eingetragen")

    sched_raw = dict(_section(raw, "schedule"))
    if "start" in sched_raw:
        sched_raw["start"] = _parse_time(sched_raw["start"], "schedule.start")
    if "end" in sched_raw:
        sched_raw["end"] = _parse_time(sched_raw["end"], "schedule.end")
    schedule = validate_schedule(_fill(Schedule, sched_raw, "schedule"))

    collector = _fill(CollectorConfig, _section(raw, "collector"), "collector")
    if not collector.board_url.startswith("https://") or "{stop_id}" not in collector.board_url:
        raise ConfigError("collector.board_url muss mit https:// beginnen und {stop_id} enthalten")

    metrics = _fill(MetricsConfig, _section(raw, "metrics"), "metrics")
    if not 1 <= metrics.horizon_min <= 180:
        raise ConfigError("metrics.horizon_min muss zwischen 1 und 180 liegen")
    alerts = validate_alerts(_fill(AlertConfig, _section(raw, "alerts"), "alerts"))

    timezone = str(raw.get("timezone", "Europe/Berlin"))
    try:
        ZoneInfo(timezone)
    except Exception as exc:
        raise ConfigError(f"Unbekannte Zeitzone {timezone!r}") from exc

    return Config(
        stops=tuple(stops),
        timezone=timezone,
        schedule=schedule,
        metrics=metrics,
        alerts=alerts,
        collector=collector,
    )
