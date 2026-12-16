#!/usr/bin/env python3
"""Wächter auf dem Server – unabhängig vom Collector und von Docker.

Läuft per systemd-Timer mit dem Python des Servers (nur Standardbibliothek):
  waechter.py pruefen              alle 15 min: Container gesund? Sicherung frisch? Speicher frei?
                                   Jedes Problem einmal per Mail, nach 24 h erneut, „OK“ wenn behoben.
  waechter.py lagebericht          täglich: Lagebericht aus dem Container + Server-Zeilen, per Mail
  waechter.py melden BETREFF TEXT  Betriebsmeldung (Sicherung/Update fehlgeschlagen) direkt per Mail

Mail geht direkt vom Server (SMTP-Zugang aus monitor.env, Empfänger aus dem Dashboard bzw. MAIL_TO) –
so kommt eine Meldung auch an, wenn Docker oder der Collector nicht laufen.
„Letzte Messung zu alt“ erkennt die Gesundheitsprüfung des Collectors (rmv-monitor health); der Wächter
meldet, wenn der Container deshalb „unhealthy“ ist.

Pfade wie in tools/gemeinsam.sh, umlenkbar per RMV_MONITOR_ETC_DIR, RMV_MONITOR_VAR_DIR, RMV_MONITOR_REPO_DIR.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import smtplib
import socket
import sqlite3
import ssl
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any, NamedTuple
from zoneinfo import ZoneInfo

log = logging.getLogger("waechter")

SERVICES = ("collector", "dashboard")
BACKUP_MAX_AGE_H = 26
MIN_FREE_SHARE = 0.10
REMINDER_H = 24
PREFIX = "[RMV-Monitor]"
TZ = ZoneInfo("Europe/Berlin")


@dataclass(frozen=True)
class Paths:
    etc_dir: Path
    var_dir: Path
    repo_dir: Path

    @property
    def env_file(self) -> Path:
        return self.etc_dir / "monitor.env"

    @property
    def backup_dir(self) -> Path:
        return self.var_dir / "sicherungen"

    @property
    def db_file(self) -> Path:
        return self.var_dir / "daten" / "monitor.sqlite"

    @property
    def state_file(self) -> Path:
        return self.var_dir / "waechter.json"


def paths_from_env() -> Paths:
    return Paths(
        etc_dir=Path(os.environ.get("RMV_MONITOR_ETC_DIR", "/etc/rmv-monitor")),
        var_dir=Path(os.environ.get("RMV_MONITOR_VAR_DIR", "/var/lib/rmv-monitor")),
        repo_dir=Path(os.environ.get("RMV_MONITOR_REPO_DIR", Path(__file__).resolve().parent.parent)),
    )


# --- Mail ------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class MailSettings:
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


def read_env(path: Path) -> dict[str, str]:
    """monitor.env lesen (KEY=VALUE, wie docker compose env_file)."""
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for raw in path.read_text("utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        out[key.strip()] = value
    return out


def _dashboard_recipients(db_file: Path) -> tuple[str, ...] | None:
    """Empfänger aus dem Dashboard (Tabelle settings), nur lesend; None = dort nicht eingetragen."""
    if not db_file.exists():
        return None
    try:
        conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True, timeout=10)
        try:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", ("mail.recipients",)).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        log.info("Empfänger aus der Datenbank nicht lesbar (%s), nutze MAIL_TO", exc)
        return None
    if row is None:
        return None
    value = json.loads(row[0])
    return tuple(str(v) for v in value) if isinstance(value, list) else None


def mail_settings(paths: Paths) -> MailSettings:
    e = read_env(paths.env_file)
    recipients = _dashboard_recipients(paths.db_file)
    if recipients is None:
        recipients = tuple(r.strip() for r in e.get("MAIL_TO", "").split(",") if r.strip())
    return MailSettings(
        host=e.get("SMTP_HOST", ""),
        port=int(e.get("SMTP_PORT", "587") or "587"),
        user=e.get("SMTP_USER", ""),
        password=e.get("SMTP_PASSWORD", ""),
        starttls=e.get("SMTP_STARTTLS", "true").lower() not in ("0", "false", "nein", "no"),
        sender=e.get("MAIL_FROM", ""),
        recipients=recipients,
    )


def smtp_send(m: MailSettings, subject: str, body: str) -> None:
    """Wie rmv_monitor.mailer (Port 465 = SSL, sonst STARTTLS)."""
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = m.sender
    msg["To"] = ", ".join(m.recipients)
    msg.set_content(body)
    context = ssl.create_default_context()
    smtp: smtplib.SMTP
    if m.port == 465:
        smtp = smtplib.SMTP_SSL(m.host, m.port, timeout=30, context=context)
    else:
        smtp = smtplib.SMTP(m.host, m.port, timeout=30)
    with smtp:
        if m.port != 465 and m.starttls:
            smtp.starttls(context=context)
        if m.user:
            smtp.login(m.user, m.password)
        smtp.send_message(msg)
    log.info("Mail gesendet an %d Empfänger: %s", len(m.recipients), subject)


Sender = Callable[[MailSettings, str, str], None]
TeamsSender = Callable[[str, str, str], None]  # (Webhook-Adresse, Titel, Text)
Pinger = Callable[[str, str], None]  # (Adresse, Text)


def _secret_url(env: dict[str, str], name: str) -> str:
    """Geheime Adresse aus monitor.env (nur https, nie protokollieren)."""
    url = env.get(name, "").strip()
    if url and not url.startswith("https://"):
        log.warning("%s ignoriert: muss mit https:// beginnen", name)
        return ""
    return url


def load_teams() -> TeamsSender:
    """Teams-Versand aus dem Programm (rmv_monitor/teams.py, nur Standardbibliothek) – dieselbe Karte."""
    src = str(paths_from_env().repo_dir / "src")
    if src not in sys.path:
        sys.path.append(src)
    from rmv_monitor import teams

    return teams.send_teams


def http_ping(url: str, text: str) -> None:
    """Lebenszeichen an healthchecks.io (bzw. /fail mit Kurztext)."""
    import urllib.request

    req = urllib.request.Request(url, data=text.encode("utf-8")[:10_000], method="POST")  # noqa: S310 - nur https
    with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310 - nur https (geprüft)
        resp.read()


@dataclass(frozen=True)
class Outputs:
    mail: Sender
    teams: TeamsSender | None  # None = erst bei Bedarf laden
    ping: Pinger


def deliver(paths: Paths, out: Outputs, subject: str, body: str) -> bool | None:
    """Per Mail und Teams senden. None = nichts eingerichtet, True = mindestens ein Kanal hat zugestellt."""
    env = read_env(paths.env_file)
    mail = mail_settings(paths)
    url = _secret_url(env, "TEAMS_WEBHOOK_URL")
    if not (mail.configured or url):
        log.warning("Mail/Teams nicht eingerichtet – Meldung nur im Protokoll: %s\n%s", subject, body)
        return None
    ok = False
    if mail.configured:
        try:
            out.mail(mail, subject, body)
            ok = True
        except Exception:
            log.exception("Mail nicht gesendet: %s", subject)
    if url:
        try:
            (out.teams or load_teams())(url, subject, body)
            ok = True
        except Exception as exc:  # ohne Traceback: könnte die geheime Adresse enthalten
            log.error("Teams-Nachricht nicht gesendet: %s (%s)", subject, type(exc).__name__)
    return ok


def ping_healthcheck(paths: Paths, out: Outputs, problems: list[Problem]) -> None:
    url = _secret_url(read_env(paths.env_file), "HEALTHCHECK_URL")
    if not url:
        return
    text = "\n".join(f"{p.title}: {p.detail}" for p in problems) or "alles in Ordnung"
    try:
        out.ping(url + "/fail" if problems else url, text)
    except Exception as exc:  # ohne Adresse im Protokoll
        log.error("Lebenszeichen an healthchecks.io nicht gesendet (%s)", type(exc).__name__)


Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=600, check=False)


def compose_cmd(paths: Paths, *args: str) -> list[str]:
    """docker compose über tools/gemeinsam.sh (dieselben Dateien wie die anderen Betriebsskripte)."""
    return ["bash", "-c", 'source "$0"; compose "$@"', str(paths.repo_dir / "tools" / "gemeinsam.sh"), *args]


# --- Prüfungen -------------------------------------------------------------------------------------


class Problem(NamedTuple):
    key: str
    title: str
    detail: str


class DiskUsage(NamedTuple):
    total: int
    used: int
    free: int


DiskUsageFn = Callable[[Path], DiskUsage]


def _disk_usage(path: Path) -> DiskUsage:
    u = shutil.disk_usage(path)
    return DiskUsage(u.total, u.used, u.free)


def _tail(text: str, n: int = 300) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else "…" + text[-n:]


def check_containers(paths: Paths, run: Runner) -> tuple[list[Problem], list[str]]:
    res = run(compose_cmd(paths, "ps", "-a", "--format", "json"))
    if res.returncode != 0:
        return [Problem("docker", "Docker nicht erreichbar", _tail(res.stderr or res.stdout))], []
    rows: list[dict[str, Any]] = []
    for line in res.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        data = json.loads(line)
        rows += data if isinstance(data, list) else [data]  # ältere Compose-Versionen: eine Liste
    by_service = {str(r.get("Service")): r for r in rows}
    problems: list[Problem] = []
    states: list[str] = []
    for name in SERVICES:
        r = by_service.get(name)
        if r is None:
            problems.append(Problem(f"container:{name}", f"Container {name} fehlt", "nicht angelegt"))
            states.append(f"{name} fehlt")
            continue
        state, health = str(r.get("State", "")), str(r.get("Health", ""))
        states.append(f"{name} {health or state}")
        if state != "running":
            problems.append(
                Problem(f"container:{name}", f"Container {name} läuft nicht ({state})", "docker compose ps")
            )
        elif health == "unhealthy":
            problems.append(
                Problem(f"container:{name}", f"Container {name} nicht gesund", _health_log(run, str(r["ID"])))
            )
    return problems, ["Container: " + ", ".join(states)]


def _health_log(run: Runner, container_id: str) -> str:
    res = run(["docker", "inspect", "--format", "{{json .State.Health}}", container_id])
    try:
        logs = json.loads(res.stdout).get("Log") or []
        return _tail(str(logs[-1].get("Output", ""))) or "Gesundheitsprüfung fehlgeschlagen"
    except (ValueError, AttributeError, IndexError):
        return "Gesundheitsprüfung fehlgeschlagen"


def check_backup(paths: Paths, now: datetime) -> tuple[list[Problem], list[str]]:
    problems: list[Problem] = []
    status_file = paths.backup_dir / "letzter-status"
    status = status_file.read_text("utf-8").strip() if status_file.exists() else ""
    if status.startswith("FEHLER"):
        problems.append(
            Problem("sicherung:fehler", "Sicherung fehlgeschlagen", f"{status} – Protokoll sicherung.log")
        )
    files = sorted(paths.backup_dir.glob("rmv-monitor-*.tar.gz"), key=lambda f: (f.stat().st_mtime, f.name))
    if not files:
        problems.append(Problem("sicherung:alt", "keine Sicherung gefunden", str(paths.backup_dir)))
        return problems, ["Sicherung: keine vorhanden"]
    newest = files[-1]
    age_h = (now.timestamp() - newest.stat().st_mtime) / 3600
    if age_h > BACKUP_MAX_AGE_H:
        problems.append(
            Problem(
                "sicherung:alt",
                f"Letzte Sicherung ist {age_h:.0f} h alt",
                f"{newest.name} – läuft der Timer rmv-monitor-sicherung.timer?",
            )
        )
    return problems, [f"Sicherung: zuletzt vor {age_h:.0f} h ({newest.name}, {len(files)} Stände)"]


def check_disk(paths: Paths, usage: DiskUsageFn) -> tuple[list[Problem], list[str]]:
    seen: set[int] = set()
    low: list[str] = []
    notes: list[str] = []
    for path in (paths.var_dir, Path("/")):
        if not path.exists():
            continue
        dev = path.stat().st_dev
        if dev in seen:
            continue
        seen.add(dev)
        u = usage(path)
        share = u.free / u.total if u.total else 0.0
        text = f"{path}: {share * 100:.0f} % frei ({u.free / 1e9:.1f} GB)"
        notes.append("Speicher " + text)
        if share < MIN_FREE_SHARE:
            low.append(text)
    if low:
        return [Problem("speicher", "Speicher fast voll", "; ".join(low))], notes
    return [], notes


def all_checks(
    paths: Paths, run: Runner, now: datetime, usage: DiskUsageFn
) -> tuple[list[Problem], list[str]]:
    problems: list[Problem] = []
    notes: list[str] = []
    for found, info in (check_containers(paths, run), check_backup(paths, now), check_disk(paths, usage)):
        problems += found
        notes += info
    return problems, notes


# --- Zustand: einmal melden, erinnern, OK ----------------------------------------------------------


def duration_text(td: timedelta) -> str:
    """Wie rmv_monitor.alerts.duration_text (der Wächter läuft ohne das Paket)."""
    minutes = max(int(td.total_seconds() // 60), 0)
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} h {minutes} min" if minutes else f"{hours} h"
    days, hours = divmod(hours, 24)
    return f"{days} d {hours} h" if hours else f"{days} d"


def load_state(path: Path) -> dict[str, dict[str, Any]]:
    try:
        data = json.loads(path.read_text("utf-8"))
        problems = data["problems"]
        if isinstance(problems, dict):
            return problems
    except FileNotFoundError:
        pass
    except (ValueError, KeyError, TypeError):
        log.warning("Zustandsdatei %s unlesbar, beginne neu", path)
    return {}


def save_state(path: Path, problems: dict[str, dict[str, Any]]) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"problems": problems}, ensure_ascii=False, indent=1, sort_keys=True), "utf-8")
    tmp.replace(path)


def _ts(value: str) -> datetime:
    return datetime.fromisoformat(value)


def build_message(
    new: list[Problem], reminders: list[Problem], resolved: list[tuple[Problem, timedelta]], host: str
) -> tuple[str, str]:
    items = len(new) + len(reminders) + len(resolved)
    if items == 1 and resolved:
        subject = f"{PREFIX} OK: Server – {resolved[0][0].title}: behoben"
    elif items == 1:
        subject = (
            f"{PREFIX} {'ALARM' if new else 'ALARM (weiterhin)'}: Server – {(new or reminders)[0].title}"
        )
    elif not (new or reminders):
        subject = f"{PREFIX} OK: Server – {len(resolved)} Probleme behoben"
    else:
        parts = [
            f"{len(x)} {w}" for x, w in ((new, "neu"), (reminders, "weiterhin"), (resolved, "behoben")) if x
        ]
        subject = f"{PREFIX} ALARM: Server – " + ", ".join(parts)
    lines: list[str] = []
    for title, group in (("Neue Probleme:", new), ("Weiterhin:", reminders)):
        if group:
            lines += [title, *[f"  - {p.title}: {p.detail}" for p in group], ""]
    if resolved:
        lines += [
            "Wieder in Ordnung:",
            *[f"  - {p.title} – Dauer {duration_text(d)}" for p, d in resolved],
            "",
        ]
    lines.append(f"Geprüft vom Wächter auf {host} (alle 15 min, unabhängig von Docker).")
    return subject, "\n".join(lines)


def cmd_check(paths: Paths, run: Runner, out: Outputs, now: datetime, usage: DiskUsageFn) -> int:
    problems, _notes = all_checks(paths, run, now, usage)
    state = load_state(paths.state_file)
    current = {p.key: p for p in problems}
    new: list[Problem] = []
    reminders: list[Problem] = []
    resolved: list[tuple[Problem, timedelta]] = []
    next_state: dict[str, dict[str, Any]] = {}
    for key, p in sorted(current.items()):
        old = state.get(key)
        entry = {"title": p.title, "since": old["since"] if old else now.isoformat(), "sent": None}
        if old and old.get("sent"):
            entry["sent"] = old["sent"]
            if now - _ts(old["sent"]) >= timedelta(hours=REMINDER_H):
                reminders.append(p)
        else:
            new.append(p)
        next_state[key] = entry
    for key, old in sorted(state.items()):
        if key not in current and old.get("sent"):
            resolved.append((Problem(key, str(old.get("title", key)), ""), now - _ts(old["since"])))
    for p in problems:
        log.warning("Problem: %s – %s", p.title, p.detail)
    if new or reminders or resolved:
        subject, body = build_message(new, reminders, resolved, socket.gethostname())
        if deliver(paths, out, subject, body) is False:
            log.error("Meldung über keinen Kanal zugestellt; nächster Versuch beim nächsten Lauf")
            ping_healthcheck(paths, out, problems)
            return 1  # Zustand bleibt, damit dieselbe Meldung beim nächsten Lauf erneut versucht wird
        for p in new + reminders:
            next_state[p.key]["sent"] = now.isoformat()
    save_state(paths.state_file, next_state)
    ping_healthcheck(paths, out, problems)
    return 0


def cmd_report(paths: Paths, run: Runner, out: Outputs, now: datetime, usage: DiskUsageFn) -> int:
    problems, notes = all_checks(paths, run, now, usage)
    args = ["run", "--rm", "--no-deps", "-T", "collector", "rmv-monitor", "--log-level", "WARNING"]
    args += ["lagebericht", "--json"]
    for p in problems:
        args += ["--problem", f"{p.title}: {p.detail}"]
    for n in notes:
        args += ["--hinweis", n]
    res = run(compose_cmd(paths, *args))
    try:
        if res.returncode != 0:
            raise ValueError(_tail(res.stderr or res.stdout) or f"Rückgabewert {res.returncode}")
        last = [line for line in res.stdout.splitlines() if line.strip()][-1]
        data = json.loads(last)
        subject, body = str(data["subject"]), str(data["body"])
    except (ValueError, IndexError, KeyError, TypeError) as exc:
        subject = f"{PREFIX} Lagebericht {now.astimezone(TZ):%d.%m.}: Auswertung nicht möglich"
        body = "\n".join(
            [
                "Die Auswertung aus dem Container ist fehlgeschlagen:",
                f"  {exc}",
                "",
                "Zu prüfen:",
                *([f"  - {p.title}: {p.detail}" for p in problems] or ["  (vom Server aus nichts)"]),
                "",
                "Server:",
                *[f"  - {n}" for n in notes],
            ]
        )
    return 1 if deliver(paths, out, subject, body) is False else 0


def cmd_notify(paths: Paths, out: Outputs, subject: str, body: str) -> int:
    return 1 if deliver(paths, out, f"{PREFIX} {subject}", body) is False else 0


def main(
    argv: list[str] | None = None,
    run: Runner = _run,
    send: Sender = smtp_send,
    now: datetime | None = None,
    disk_usage: DiskUsageFn = _disk_usage,
    teams: TeamsSender | None = None,
    ping: Pinger = http_ping,
) -> int:
    p = argparse.ArgumentParser(prog="waechter.py", description="Wächter des RMV-Monitors")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("pruefen", help="Container, Sicherung, Speicher prüfen und Änderungen melden")
    sub.add_parser("lagebericht", help="täglichen Lagebericht senden")
    m = sub.add_parser("melden", help="Betriebsmeldung direkt per Mail und Teams senden")
    m.add_argument("betreff")
    m.add_argument("text")
    args = p.parse_args(argv)
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    paths = paths_from_env()
    at = now or datetime.now(UTC)
    out = Outputs(mail=send, teams=teams, ping=ping)
    if args.cmd == "pruefen":
        return cmd_check(paths, run, out, at, disk_usage)
    if args.cmd == "lagebericht":
        return cmd_report(paths, run, out, at, disk_usage)
    return cmd_notify(paths, out, args.betreff, args.text)


if __name__ == "__main__":
    sys.exit(main())
