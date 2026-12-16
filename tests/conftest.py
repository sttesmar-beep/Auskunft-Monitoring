from __future__ import annotations

import shutil
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from rmv_monitor import db
from rmv_monitor.config import Config, load_config

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests fassen nie echte System- oder Geheimnisdateien an."""
    cfg = tmp_path / "monitor.toml"
    shutil.copy(ROOT / "config" / "monitor.beispiel.toml", cfg)
    monkeypatch.setenv("RMV_MONITOR_CONFIG", str(cfg))
    monkeypatch.setenv("RMV_MONITOR_DB", str(tmp_path / "monitor.sqlite"))
    monkeypatch.setenv("RMV_MONITOR_DEBUG_DIR", str(tmp_path / "debug"))
    for var in ("SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "MAIL_FROM", "MAIL_TO", "TEAMS_WEBHOOK_URL"):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def cfg() -> Config:
    return load_config()


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    c = db.connect(tmp_path / "monitor.sqlite")
    try:
        yield c
    finally:
        c.close()
