"""Wächter auf dem Server (tools/waechter.py): Prüfungen, einmal melden + OK, Mail ohne Docker, Lagebericht.

Alle Pfade zeigen in tmp_path; Docker und SMTP sind Attrappen.
"""

import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("waechter", ROOT / "tools" / "waechter.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["waechter"] = mod
    spec.loader.exec_module(mod)
    return mod


w = _load()
NOW = datetime(2026, 12, 16, 9, 0, tzinfo=UTC)


class Docker:
    """Attrappe für `docker compose …` und `docker inspect …`."""

    def __init__(self) -> None:
        self.containers: list[dict[str, str]] = [
            {"ID": "c1", "Service": "collector", "State": "running", "Health": "healthy"},
            {"ID": "d1", "Service": "dashboard", "State": "running", "Health": "healthy"},
        ]
        self.ps_fails = False
        self.health_log = "Letzte Messung zu alt: 2026-12-16 07:00"
        self.report: str | None = json.dumps(
            {"subject": "[RMV-Monitor] Lagebericht 16.12.: alles in Ordnung", "body": "Text 'ä'"}
        )
        self.calls: list[list[str]] = []

    def __call__(self, cmd: list[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(cmd)
        args = cmd[4:] if cmd[0] == "bash" else cmd
        if args[:2] == ["ps", "-a"]:
            if self.ps_fails:
                return subprocess.CompletedProcess(cmd, 1, "", "Cannot connect to the Docker daemon")
            return subprocess.CompletedProcess(cmd, 0, "\n".join(json.dumps(c) for c in self.containers), "")
        if args[:2] == ["docker", "inspect"]:
            health = {"Status": "unhealthy", "Log": [{"Output": "alt"}, {"Output": self.health_log + "\n"}]}
            return subprocess.CompletedProcess(cmd, 0, json.dumps(health), "")
        if "lagebericht" in args:
            if self.report is None:
                return subprocess.CompletedProcess(cmd, 1, "", "no such image")
            return subprocess.CompletedProcess(cmd, 0, "Protokollzeile\n" + self.report + "\n", "")
        raise AssertionError(f"unerwarteter Aufruf {cmd}")


class Outbox:
    def __init__(self) -> None:
        self.mails: list[tuple[Any, str, str]] = []
        self.fail = False

    def __call__(self, mail: Any, subject: str, body: str) -> None:
        if self.fail:
            raise OSError("SMTP nicht erreichbar")
        self.mails.append((mail, subject, body))


@pytest.fixture
def paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    etc, var = tmp_path / "etc", tmp_path / "var"
    (var / "daten").mkdir(parents=True)
    (var / "sicherungen").mkdir()
    etc.mkdir()
    (etc / "monitor.env").write_text(
        "# Kommentar\nSMTP_HOST=smtp.example.org\nSMTP_PORT=465\nSMTP_USER=u\nSMTP_PASSWORD='geheim=1'\n"
        'MAIL_FROM="monitor@example.org"\nMAIL_TO=a@example.org, b@example.org\n',
        "utf-8",
    )
    monkeypatch.setenv("RMV_MONITOR_ETC_DIR", str(etc))
    monkeypatch.setenv("RMV_MONITOR_VAR_DIR", str(var))
    monkeypatch.setenv("RMV_MONITOR_REPO_DIR", str(ROOT))
    p = w.paths_from_env()
    backup(p, hours_ago=3)
    yield p


def backup(p: Any, hours_ago: float, status: str = "OK") -> None:
    f = p.backup_dir / "rmv-monitor-20261216-024000.tar.gz"
    f.write_bytes(b"x")
    ts = NOW.timestamp() - hours_ago * 3600
    os.utime(f, (ts, ts))
    (p.backup_dir / "letzter-status").write_text(f"{status} 2026-12-16T02:40:00+01:00 {f}\n", "utf-8")


def roomy(_path: Path) -> Any:
    return w.DiskUsage(total=100, used=50, free=50)


def full(_path: Path) -> Any:
    return w.DiskUsage(total=100, used=95, free=5)


def check(p: Any, docker: Docker, outbox: Outbox, now: datetime = NOW, usage: Any = roomy) -> int:
    return int(w.main(["pruefen"], run=docker, send=outbox, now=now, disk_usage=usage))


def test_paths_default_like_gemeinsam_sh(monkeypatch: pytest.MonkeyPatch) -> None:
    for v in ("RMV_MONITOR_ETC_DIR", "RMV_MONITOR_VAR_DIR", "RMV_MONITOR_REPO_DIR"):
        monkeypatch.delenv(v, raising=False)
    p = w.paths_from_env()
    assert p.etc_dir == Path("/etc/rmv-monitor")
    assert p.backup_dir == Path("/var/lib/rmv-monitor/sicherungen")
    assert p.db_file == Path("/var/lib/rmv-monitor/daten/monitor.sqlite")
    assert p.state_file == Path("/var/lib/rmv-monitor/waechter.json")
    assert p.repo_dir == ROOT


def test_mail_settings_from_env_file(paths: Any) -> None:
    m = w.mail_settings(paths)
    assert (m.host, m.port, m.user, m.password, m.sender) == (
        "smtp.example.org",
        465,
        "u",
        "geheim=1",
        "monitor@example.org",
    )
    assert m.recipients == ("a@example.org", "b@example.org")
    assert m.configured


def test_recipients_from_dashboard_settings(paths: Any) -> None:
    with sqlite3.connect(paths.db_file) as c:
        c.execute(
            "CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_ts TEXT NOT NULL)"
        )
        c.execute(
            "INSERT INTO settings VALUES ('mail.recipients', ?, 'x')", (json.dumps(["team@example.org"]),)
        )
    before = paths.db_file.read_bytes()
    assert w.mail_settings(paths).recipients == ("team@example.org",)
    assert paths.db_file.read_bytes() == before


def test_recipients_fallback_on_old_database(paths: Any) -> None:
    with sqlite3.connect(paths.db_file) as c:
        c.execute("CREATE TABLE runs (id INTEGER)")
    assert w.mail_settings(paths).recipients == ("a@example.org", "b@example.org")


def test_all_fine_sends_nothing(paths: Any) -> None:
    docker, outbox = Docker(), Outbox()
    assert check(paths, docker, outbox) == 0
    assert outbox.mails == []
    assert json.loads(paths.state_file.read_text("utf-8"))["problems"] == {}


def test_unhealthy_collector_once_then_ok(paths: Any) -> None:
    docker, outbox = Docker(), Outbox()
    docker.containers[0]["Health"] = "unhealthy"
    assert check(paths, docker, outbox) == 0
    assert len(outbox.mails) == 1
    _m, subject, body = outbox.mails[0]
    assert subject == "[RMV-Monitor] ALARM: Server – Container collector nicht gesund"
    assert "Letzte Messung zu alt" in body
    # 15 min später: weiterhin, aber keine zweite Mail
    assert check(paths, docker, outbox, NOW + timedelta(minutes=15)) == 0
    assert len(outbox.mails) == 1
    # nach 24 h Erinnerung (Sicherung läuft weiter täglich)
    backup(paths, hours_ago=-22)
    check(paths, docker, outbox, NOW + timedelta(hours=24))
    assert outbox.mails[-1][1] == "[RMV-Monitor] ALARM (weiterhin): Server – Container collector nicht gesund"
    # wieder gesund -> OK
    docker.containers[0]["Health"] = "healthy"
    check(paths, docker, outbox, NOW + timedelta(hours=25))
    _m, subject, body = outbox.mails[-1]
    assert subject == "[RMV-Monitor] OK: Server – Container collector nicht gesund: behoben"
    assert "Dauer 1 d 1 h" in body
    assert len(outbox.mails) == 3


def test_starting_container_is_fine(paths: Any) -> None:
    docker, outbox = Docker(), Outbox()
    docker.containers[0]["Health"] = "starting"
    check(paths, docker, outbox)
    assert outbox.mails == []


def test_stopped_and_missing_containers(paths: Any) -> None:
    docker, outbox = Docker(), Outbox()
    docker.containers = [{"ID": "c1", "Service": "collector", "State": "exited", "Health": ""}]
    check(paths, docker, outbox)
    _m, subject, body = outbox.mails[0]
    assert subject == "[RMV-Monitor] ALARM: Server – 2 neu"
    assert "Container collector läuft nicht (exited)" in body
    assert "Container dashboard fehlt" in body


def test_docker_unreachable(paths: Any) -> None:
    docker, outbox = Docker(), Outbox()
    docker.ps_fails = True
    check(paths, docker, outbox)
    assert "Docker nicht erreichbar" in outbox.mails[0][1]
    assert "Cannot connect" in outbox.mails[0][2]


def test_old_or_failed_backup(paths: Any) -> None:
    docker, outbox = Docker(), Outbox()
    backup(paths, hours_ago=27)
    check(paths, docker, outbox)
    assert "Letzte Sicherung ist 27 h alt" in outbox.mails[0][1]
    backup(paths, hours_ago=1, status="FEHLER")
    check(paths, docker, outbox, NOW + timedelta(minutes=15))
    assert "Sicherung fehlgeschlagen" in outbox.mails[-1][2]


def test_no_backup_at_all(paths: Any) -> None:
    for f in paths.backup_dir.iterdir():
        f.unlink()
    docker, outbox = Docker(), Outbox()
    check(paths, docker, outbox)
    assert "keine Sicherung gefunden" in outbox.mails[0][1]


def test_disk_almost_full(paths: Any) -> None:
    docker, outbox = Docker(), Outbox()
    check(paths, docker, outbox, usage=full)
    assert "Speicher fast voll" in outbox.mails[0][1]
    assert "5 % frei" in outbox.mails[0][2]


def test_mail_failure_retries_next_run(paths: Any) -> None:
    docker, outbox = Docker(), Outbox()
    docker.containers[0]["Health"] = "unhealthy"
    outbox.fail = True
    assert check(paths, docker, outbox) == 1
    outbox.fail = False
    check(paths, docker, outbox, NOW + timedelta(minutes=15))
    assert len(outbox.mails) == 1
    assert outbox.mails[0][1].startswith("[RMV-Monitor] ALARM: ")


def test_without_mail_only_logs(paths: Any, caplog: pytest.LogCaptureFixture) -> None:
    (paths.etc_dir / "monitor.env").write_text("SMTP_HOST=\n", "utf-8")
    docker, outbox = Docker(), Outbox()
    docker.containers[0]["Health"] = "unhealthy"
    assert check(paths, docker, outbox) == 0
    assert outbox.mails == []
    assert "nicht gesund" in caplog.text


def test_broken_state_file_is_replaced(paths: Any) -> None:
    paths.state_file.write_text("{kaputt", "utf-8")
    docker, outbox = Docker(), Outbox()
    assert check(paths, docker, outbox) == 0
    assert json.loads(paths.state_file.read_text("utf-8")) == {"problems": {}}


def test_melden_sends_directly(paths: Any) -> None:
    outbox = Outbox()
    assert (
        w.main(["melden", "Sicherung fehlgeschlagen", "Text 50%_;"], run=Docker(), send=outbox, now=NOW) == 0
    )
    assert outbox.mails[0][1:] == ("[RMV-Monitor] Sicherung fehlgeschlagen", "Text 50%_;")
    outbox.fail = True
    assert w.main(["melden", "x", "y"], run=Docker(), send=outbox, now=NOW) == 1


def test_lagebericht_adds_server_lines(paths: Any) -> None:
    docker, outbox = Docker(), Outbox()
    assert w.main(["lagebericht"], run=docker, send=outbox, now=NOW, disk_usage=full) == 0
    cmd = next(c for c in docker.calls if "lagebericht" in c)
    assert "--json" in cmd
    i = cmd.index("--problem")
    assert "Speicher fast voll" in cmd[i + 1]
    assert any("Sicherung" in cmd[j + 1] for j, a in enumerate(cmd) if a == "--hinweis")
    assert outbox.mails[0][1:] == ("[RMV-Monitor] Lagebericht 16.12.: alles in Ordnung", "Text 'ä'")
    assert not paths.state_file.exists()  # Lagebericht ändert keinen Alarmzustand


def test_lagebericht_when_container_part_fails(paths: Any) -> None:
    docker, outbox = Docker(), Outbox()
    docker.report = None
    assert w.main(["lagebericht"], run=docker, send=outbox, now=NOW) == 0
    _m, subject, body = outbox.mails[0]
    assert subject == "[RMV-Monitor] Lagebericht 16.12.: Auswertung nicht möglich"
    assert "no such image" in body
    assert "Sicherung" in body


def test_compose_goes_through_gemeinsam_sh(paths: Any) -> None:
    docker = Docker()
    check(paths, docker, Outbox())
    assert docker.calls[0][:3] == ["bash", "-c", 'source "$0"; compose "$@"']
    assert docker.calls[0][3] == str(ROOT / "tools" / "gemeinsam.sh")


TEAMS_URL = "https://example.webhook.office.com/workflows/abc?sig=geheim"
HC_URL = "https://hc-ping.com/0000-aaaa"


class Calls:
    def __init__(self) -> None:
        self.items: list[tuple[str, ...]] = []
        self.fail = False

    def __call__(self, *args: str) -> None:
        if self.fail:
            raise OSError("nicht erreichbar")
        self.items.append(args)


def add_env(p: Any, text: str) -> None:
    with (p.etc_dir / "monitor.env").open("a", encoding="utf-8") as f:
        f.write(text)


def run_check(p: Any, docker: Docker, outbox: Outbox, team: Calls, ping: Calls, now: datetime = NOW) -> int:
    return int(w.main(["pruefen"], run=docker, send=outbox, now=now, disk_usage=roomy, teams=team, ping=ping))


def test_server_alarm_also_to_teams(paths: Any) -> None:
    add_env(paths, f"TEAMS_WEBHOOK_URL={TEAMS_URL}\n")
    docker, outbox, team, ping = Docker(), Outbox(), Calls(), Calls()
    docker.containers[0]["Health"] = "unhealthy"
    run_check(paths, docker, outbox, team, ping)
    assert len(outbox.mails) == 1
    assert team.items[0][:2] == (TEAMS_URL, "[RMV-Monitor] ALARM: Server – Container collector nicht gesund")


def test_mail_down_teams_up_counts_as_sent(paths: Any, caplog: pytest.LogCaptureFixture) -> None:
    add_env(paths, f"TEAMS_WEBHOOK_URL={TEAMS_URL}\n")
    docker, outbox, team, ping = Docker(), Outbox(), Calls(), Calls()
    docker.containers[0]["Health"] = "unhealthy"
    outbox.fail = True
    assert run_check(paths, docker, outbox, team, ping) == 0
    assert len(team.items) == 1
    outbox.fail = False
    run_check(paths, docker, outbox, team, ping, NOW + timedelta(minutes=15))
    assert outbox.mails == [] and len(team.items) == 1  # keine Wiederholung
    assert "sig=geheim" not in caplog.text


def test_teams_only(paths: Any) -> None:
    (paths.etc_dir / "monitor.env").write_text(f"TEAMS_WEBHOOK_URL={TEAMS_URL}\n", "utf-8")
    docker, outbox, team, ping = Docker(), Outbox(), Calls(), Calls()
    docker.containers[0]["Health"] = "unhealthy"
    run_check(paths, docker, outbox, team, ping)
    assert outbox.mails == [] and len(team.items) == 1


def test_teams_http_url_ignored(paths: Any) -> None:
    add_env(paths, "TEAMS_WEBHOOK_URL=http://unsicher.example/x\n")
    docker, outbox, team, ping = Docker(), Outbox(), Calls(), Calls()
    docker.containers[0]["Health"] = "unhealthy"
    run_check(paths, docker, outbox, team, ping)
    assert team.items == [] and len(outbox.mails) == 1


def test_melden_and_lagebericht_to_teams(paths: Any) -> None:
    add_env(paths, f"TEAMS_WEBHOOK_URL={TEAMS_URL}\n")
    outbox, team = Outbox(), Calls()
    assert (
        w.main(["melden", "Update fehlgeschlagen", "Text"], run=Docker(), send=outbox, now=NOW, teams=team)
        == 0
    )
    assert team.items[-1] == (TEAMS_URL, "[RMV-Monitor] Update fehlgeschlagen", "Text")
    outbox.fail = True  # Mail gestört, Teams geht: Meldung ist angekommen
    assert w.main(["lagebericht"], run=Docker(), send=outbox, now=NOW, disk_usage=roomy, teams=team) == 0
    assert [t[1] for t in team.items] == [
        "[RMV-Monitor] Update fehlgeschlagen",
        "[RMV-Monitor] Lagebericht 16.12.: alles in Ordnung",
    ]
    team.fail = True
    assert w.main(["melden", "x", "y"], run=Docker(), send=outbox, now=NOW, teams=team) == 1


def test_healthcheck_ping(paths: Any) -> None:
    add_env(paths, f"HEALTHCHECK_URL={HC_URL}\n")
    docker, outbox, team, ping = Docker(), Outbox(), Calls(), Calls()
    run_check(paths, docker, outbox, team, ping)
    assert ping.items[-1][0] == HC_URL
    docker.containers[0]["Health"] = "unhealthy"
    run_check(paths, docker, outbox, team, ping, NOW + timedelta(minutes=15))
    assert ping.items[-1][0] == HC_URL + "/fail"
    assert "Container collector nicht gesund" in ping.items[-1][1]


def test_healthcheck_ping_errors_do_not_break(paths: Any, caplog: pytest.LogCaptureFixture) -> None:
    add_env(paths, f"HEALTHCHECK_URL={HC_URL}\n")
    docker, outbox, team, ping = Docker(), Outbox(), Calls(), Calls()
    ping.fail = True
    assert run_check(paths, docker, outbox, team, ping) == 0
    assert "healthchecks" in caplog.text.lower()
    assert "0000-aaaa" not in caplog.text  # Adresse ist ein Geheimnis


def test_healthcheck_only_https_and_optional(paths: Any) -> None:
    docker, outbox, team, ping = Docker(), Outbox(), Calls(), Calls()
    run_check(paths, docker, outbox, team, ping)
    assert ping.items == []
    add_env(paths, "HEALTHCHECK_URL=http://hc-ping.com/x\n")
    run_check(paths, docker, outbox, team, ping)
    assert ping.items == []


def test_teams_card_from_package(paths: Any) -> None:
    """Der Wächter nutzt dieselbe Teams-Karte wie das Programm (rmv_monitor/teams.py, Standardbibliothek)."""
    sent = w.load_teams()
    assert sent.__module__ == "rmv_monitor.teams"


@pytest.mark.parametrize(("free", "warned"), [(19, True), (20, False)])
def test_disk_warning_below_20_percent(paths: Any, free: int, warned: bool) -> None:
    """Warnung schon unter 20 % frei: Datenbank, Sicherungen und Images brauchen auf Dauer ~10 GB mehr."""
    docker, outbox = Docker(), Outbox()
    check(paths, docker, outbox, usage=lambda _p: w.DiskUsage(total=100, used=100 - free, free=free))
    assert any("Speicher fast voll" in m[1] for m in outbox.mails) is warned
