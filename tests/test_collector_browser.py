"""Collector Ende-zu-Ende mit echtem Chromium, aber ohne Internet: rmv.de wird per Routing nachgestellt."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path

import pytest
from playwright.sync_api import BrowserContext, Route

from rmv_monitor.collector import Collector
from rmv_monitor.config import Config, Stop
from tests.helpers import DATA_DIR, TZ

pytestmark = pytest.mark.browser

APP_HTML = """<!doctype html><html><body><div id="tafel">lädt …</div>
<script>
fetch('/auskunft/bin/jp/mgate.exe', {method: 'POST', body: '{"svcReqL":[{"meth":"StationBoard"}]}'})
  .then(r => r.text()).then(() => { document.getElementById('tafel').innerText = TAFEL; });
const TAFEL = %s;
</script></body></html>"""


def _hook(app_status: int, mgate_body: str, mgate_status: int = 200) -> Callable[[BrowserContext], None]:
    import json

    tafel = (DATA_DIR / "tafel.txt").read_text(encoding="utf-8")

    def app(route: Route) -> None:
        route.fulfill(status=app_status, content_type="text/html", body=APP_HTML % json.dumps(tafel))

    def mgate(route: Route) -> None:
        route.fulfill(status=mgate_status, content_type="application/json", body=mgate_body)

    def hook(ctx: BrowserContext) -> None:
        ctx.route("**/auskunft/bin/jp/mgate.exe*", mgate)
        ctx.route("https://www.rmv.de/auskunft/rmv/app/**", app)

    return hook


@pytest.fixture
def fast_cfg(cfg: Config) -> Iterator[Config]:
    from dataclasses import replace

    yield replace(cfg, collector=replace(cfg.collector, settle_s=0.2, page_timeout_s=15))


def _collect(cfg: Config, hook: Callable[[BrowserContext], None], debug: Path | None = None):  # type: ignore[no-untyped-def]
    clock = lambda: datetime(2026, 12, 16, 10, 20, tzinfo=TZ)  # noqa: E731
    try:
        with Collector(cfg, debug_dir=debug, context_hook=hook, clock=clock) as c:
            return c.collect(Stop("936433", "Gießen Bahnhof"))
    except Exception as exc:  # pragma: no cover - nur ohne Browser
        if "Executable doesn't exist" in str(exc):
            pytest.skip("Chromium für Playwright nicht installiert")
        raise


def test_network_capture(fast_cfg: Config, tmp_path: Path) -> None:
    body = (DATA_DIR / "stationboard.json").read_text(encoding="utf-8")
    res = _collect(fast_cfg, _hook(200, body), debug=tmp_path / "debug")
    assert res.ok and res.source == "net" and len(res.departures) == 6
    files = sorted(p.name.split("_", 3)[-1] for p in (tmp_path / "debug").iterdir())
    assert files == ["dom.html", "dom.txt", "net.json"] or len(files) == 4  # + Screenshot


def test_dom_fallback(fast_cfg: Config) -> None:
    res = _collect(fast_cfg, _hook(200, '{"svcResL": []}'))
    assert res.ok and res.source == "dom" and len(res.departures) == 5


def test_blocked(fast_cfg: Config) -> None:
    res = _collect(fast_cfg, _hook(403, ""))
    assert not res.ok and res.error and "403" in res.error and res.departures == []
