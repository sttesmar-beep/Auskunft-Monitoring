"""Dashboard hinter Traefik: Basispfad, Gesundheitsprüfung, Zugangsdatei (tools/zugang.sh)."""

import os
import stat
import subprocess
from pathlib import Path

import pytest

from rmv_monitor import web

ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, ""),
        ("", ""),
        ("rmv-monitor", "rmv-monitor"),
        ("/rmv-monitor/", "rmv-monitor"),
        ("a/b_1", "a/b_1"),
    ],
)
def test_base_path(monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: str) -> None:
    if raw is None:
        monkeypatch.delenv("RMV_MONITOR_BASE_PATH", raising=False)
    else:
        monkeypatch.setenv("RMV_MONITOR_BASE_PATH", raw)
    assert web.base_path() == expected


@pytest.mark.parametrize("bad", ["../x", "rmv monitor", "x?y=1", "ä", "a//b", "x'"])
def test_base_path_rejects_garbage(monkeypatch: pytest.MonkeyPatch, bad: str) -> None:
    monkeypatch.setenv("RMV_MONITOR_BASE_PATH", bad)
    with pytest.raises(ValueError, match="RMV_MONITOR_BASE_PATH"):
        web.base_path()


def test_health_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RMV_MONITOR_BASE_PATH", raising=False)
    assert web.health_url() == "http://127.0.0.1:8501/_stcore/health"
    monkeypatch.setenv("RMV_MONITOR_BASE_PATH", "/rmv-monitor")
    assert web.health_url() == "http://127.0.0.1:8501/rmv-monitor/_stcore/health"


def test_streamlit_args(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("RMV_MONITOR_BASE_PATH", raising=False)
    assert not any(a.startswith("--server.baseUrlPath") for a in web.streamlit_args())
    monkeypatch.setenv("RMV_MONITOR_BASE_PATH", "rmv-monitor")
    assert "--server.baseUrlPath=rmv-monitor" in web.streamlit_args()


def test_compose_healthcheck_uses_web_module() -> None:
    text = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    assert '"python", "-m", "rmv_monitor.web"' in text


def _fake_htpasswd(tmp_path: Path) -> Path:
    """Statt docker/httpd: liest das Passwort von stdin und gibt einen bcrypt-artigen Eintrag aus."""
    fake = tmp_path / "htpasswd"
    fake.write_text(
        "#!/usr/bin/env bash\n"
        'read -r pw; [[ "$1 $2 $3" == "-niB -C 10" ]] || exit 9\n'
        'echo "$4:\\$2y\\$10\\$Kq/X.y${#pw}zz"\n',
        encoding="utf-8",
    )
    fake.chmod(0o755)
    return fake


def _zugang(tmp_path: Path, args: list[str], stdin: str) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "RMV_MONITOR_ETC_DIR": str(tmp_path / "etc"),
        "RMV_MONITOR_VAR_DIR": str(tmp_path / "var"),
        "RMV_MONITOR_HTPASSWD": str(_fake_htpasswd(tmp_path)),
    }
    (tmp_path / "etc").mkdir(exist_ok=True)
    return subprocess.run(
        ["bash", str(ROOT / "tools" / "zugang.sh"), *args],
        input=stdin,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def test_zugang_writes_override(tmp_path: Path) -> None:
    pw = "Sehr-geheim 'x' %_;ä"
    res = _zugang(tmp_path, ["team", "srv1.example.org"], f"{pw}\n{pw}\n")
    assert res.returncode == 0, res.stderr
    out = tmp_path / "etc" / "compose.override.yaml"
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    text = out.read_text(encoding="utf-8")
    assert "team:$$2y$$10$$Kq/X.y" in text  # $ für Compose verdoppelt
    assert "Host(`srv1.example.org`) && PathPrefix(`/rmv-monitor`)" in text
    assert "RMV_MONITOR_BASE_PATH: rmv-monitor" in text
    assert "rmv-monitor-bremse,rmv-monitor-auth" in text
    # im Browser über Traefik geprüft: mit 3/s und Polster 100 scheiterte der erste Seitenaufbau (429)
    assert 'ratelimit.average: "20"' in text and 'ratelimit.burst: "400"' in text
    assert pw not in text and pw not in res.stdout + res.stderr
    assert "$$2y" not in res.stdout + res.stderr and "$2y" not in res.stdout + res.stderr  # Hash nie anzeigen


@pytest.mark.parametrize(
    ("args", "stdin", "msg"),
    [
        (["team", "srv1.example.org"], "Passwort-lang-1\nPasswort-lang-2\n", "stimmen nicht"),
        (["team", "srv1.example.org"], "kurz\nkurz\n", "mindestens 12"),
        (["te am", "srv1.example.org"], "Passwort-lang-1\nPasswort-lang-1\n", "Benutzername"),
        (["team", "srv1.example.org`)||Host(`x"], "Passwort-lang-1\nPasswort-lang-1\n", "Servername"),
        ([], "", "Aufruf"),
    ],
)
def test_zugang_rejects(tmp_path: Path, args: list[str], stdin: str, msg: str) -> None:
    res = _zugang(tmp_path, args, stdin)
    assert res.returncode != 0 and msg in res.stderr, res.stderr
    assert not (tmp_path / "etc" / "compose.override.yaml").exists()


def test_compose_function_includes_override() -> None:
    text = (ROOT / "tools" / "gemeinsam.sh").read_text(encoding="utf-8")
    assert "compose.override.yaml" in text
