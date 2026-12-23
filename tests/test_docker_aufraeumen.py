"""Aufräumen von Docker nach einem erfolgreichen Update (tools/gemeinsam.sh, tools/update.sh).

Läuft mit einem nachgestellten docker-Befehl: echte Images und Build-Zwischenspeicher bleiben unberührt.
"""

import os
import subprocess
from pathlib import Path

import pytest

TOOLS = Path(__file__).resolve().parents[1] / "tools"


def _run(tmp_path: Path, docker_exit: int) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    calls = tmp_path / "aufrufe.txt"
    fake = tmp_path / "bin" / "docker"
    fake.parent.mkdir()
    fake.write_text(
        f'#!/bin/sh\necho "$*" >> "{calls}"\necho "Total reclaimed space: 1.2GB"\nexit {docker_exit}\n'
    )
    fake.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{fake.parent}:{os.environ['PATH']}",
        "RMV_MONITOR_ETC_DIR": str(tmp_path / "etc"),  # nie die echte /etc/rmv-monitor lesen
        "RMV_MONITOR_VAR_DIR": str(tmp_path / "var"),
        "RMV_MONITOR_LOG_DIR": str(tmp_path / "log"),
    }
    script = (
        'set -Eeuo pipefail; trap "echo ERR-TRAP" ERR; '
        f'source "{TOOLS}/gemeinsam.sh"; docker_aufraeumen; echo FERTIG'
    )
    res = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, check=False)
    return res, calls.read_text().splitlines() if calls.exists() else []


def test_removes_unnamed_images_and_old_build_cache(tmp_path: Path) -> None:
    res, calls = _run(tmp_path, 0)
    assert res.returncode == 0 and "FERTIG" in res.stdout, res.stderr
    assert calls == ["image prune -f", "builder prune -f --filter until=168h"]
    assert "Docker aufgeräumt" in res.stdout


@pytest.mark.parametrize("code", [1, 125])
def test_failure_does_not_abort_update(tmp_path: Path, code: int) -> None:
    """Das neue Image läuft schon: ein Fehler beim Aufräumen darf keinen Rücksprung auslösen."""
    res, _calls = _run(tmp_path, code)
    assert res.returncode == 0 and "FERTIG" in res.stdout, res.stderr
    assert "ERR-TRAP" not in res.stdout
    assert "WARNUNG: Aufräumen von Docker fehlgeschlagen" in res.stdout


def test_update_cleans_up_only_after_success() -> None:
    """Erst nach Gesundheitsprüfung und selfcheck aufräumen, nie davor (Rücksprung braucht „vorher“)."""
    lines = (TOOLS / "update.sh").read_text().splitlines()
    calls = [i for i, line in enumerate(lines) if line.strip() == "docker_aufraeumen"]
    assert len(calls) == 1
    last_check = max(i for i, line in enumerate(lines) if "rmv-monitor selfcheck" in line)
    assert calls[0] > last_check
    assert not any("prune" in line for line in lines), "Aufräumen nur über docker_aufraeumen"


def test_cleanup_never_removes_named_images() -> None:
    """Nur Images ohne Namen: rmv-monitor:vorher (Rücksprung) und Images anderer Projekte bleiben."""
    text = (TOOLS / "gemeinsam.sh").read_text()
    assert "image prune -f" in text
    assert "prune -a" not in text and "prune --all" not in text and "system prune" not in text
