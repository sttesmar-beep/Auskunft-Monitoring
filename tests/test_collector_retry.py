"""Wiederholung nach Absturz der Seite (ohne Browser)."""

from datetime import datetime

import pytest

from rmv_monitor.collector import Collector
from rmv_monitor.config import Config, Stop
from rmv_monitor.db import RunResult
from tests.helpers import TZ

T0 = datetime(2026, 12, 16, 10, 20, tzinfo=TZ)


def _collector(
    cfg: Config, monkeypatch: pytest.MonkeyPatch, errors: list[str]
) -> tuple[Collector, list[int]]:
    calls: list[int] = []

    def attempt(self: Collector, stop: Stop, run_ts: datetime) -> RunResult:
        calls.append(1)
        if errors:
            raise RuntimeError(errors.pop(0))
        return RunResult(stop.id, run_ts, True, "net", [])

    monkeypatch.setattr(Collector, "_attempt", attempt)
    return Collector(cfg, clock=lambda: T0), calls


def test_retry_once_after_crash(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    c, calls = _collector(cfg, monkeypatch, ["Page.wait_for_timeout: Page crashed\nCall log: …"])
    res = c.collect(Stop("1", "A"))
    assert res.ok and len(calls) == 2


def test_gives_up_after_second_crash(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    c, calls = _collector(cfg, monkeypatch, ["Page crashed", "Page crashed"])
    res = c.collect(Stop("1", "A"))
    assert not res.ok and res.error == "Page crashed" and len(calls) == 2


def test_no_retry_for_other_errors(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    c, calls = _collector(cfg, monkeypatch, ["HTTP 403 beim Laden der Seite"])
    res = c.collect(Stop("1", "A"))
    assert not res.ok and res.error == "HTTP 403 beim Laden der Seite" and len(calls) == 1
