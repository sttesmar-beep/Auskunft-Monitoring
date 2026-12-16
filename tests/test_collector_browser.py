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

# Nachbildung der RMV-Auskunft (HAFAS Lyra) mit Cookie-Dialog, Stand 16.12.2026:
# Der Dialog erscheint verzögert; die Tafel aus der URL wird nur geladen, wenn beim Seitenaufruf bereits
# eine Einwilligung gespeichert ist. „Alle bestätigen“ lädt zusätzlich die Webanalyse (Matomo).
CONSENT_HTML = """<!doctype html><html><body>
<div>Abfahrten</div><div>Haltestelle/Ort</div><div id="tafel"></div>
<div id="cookies" hidden><p>Cookie Einstellungen</p>
  <label><input type="checkbox" id="perf"> Performance Cookies</label>
  <button id="auswahl">Auswahl bestätigen</button><button id="alle">Alle bestätigen</button></div>
<script>
const TAFEL = %s;
function speichern(wahl) {
  localStorage.setItem('consent', wahl);
  document.getElementById('cookies').hidden = true;
  if (wahl === 'alle') {
    const s = document.createElement('script'); s.src = '/matomo.js'; document.body.appendChild(s);
  }
}
document.getElementById('auswahl').onclick = () => speichern('auswahl');
document.getElementById('alle').onclick = () => speichern('alle');
if (localStorage.getItem('consent')) {
  fetch('/auskunft/bin/jp/mgate.exe', {method: 'POST', body: '{"svcReqL":[{"meth":"StationBoard"}]}'})
    .then(r => r.text()).then(() => { document.getElementById('tafel').innerText = TAFEL; });
} else {
  setTimeout(() => { document.getElementById('cookies').hidden = false; }, 300);
}
</script></body></html>"""

# Nachbildung der RMV-Auskunft (HAFAS Lyra) nach dem Serverlauf vom 16.12.2026:
# - Daten per POST an /auskunft/gate?rnd=… (nicht mgate), zuerst ServerInfo, dann StationBoard
# - registriert einen Service Worker, der die Badge-Schnittstelle nutzt (ließ Headless-Chromium abstürzen)
# - lädt Ballast: Bilder, Kartenkachel, Schrift, Werbebanner von rmv.trm.digital
# - Cookie-Dialog erscheint erst nach der Tafel
LYRA_HTML = """<!doctype html><html><head><style>
@font-face { font-family: Rmv; src: url('/auskunft/rmv/app/fonts/rmv.woff2'); }
body { font-family: Rmv, sans-serif; }
</style></head><body>
<div id="tafel"></div>
<img src="/auskunft/rmv/app/img/logo.png"><img src="https://tile.openstreetmap.org/12/2138/1388.png">
<div id="cookies" hidden><p>Cookie Einstellungen</p>
  <button>Auswahl bestätigen</button><button>Alle bestätigen</button></div>
<script src="https://rmv.trm.digital/banner-lib/banner.js"></script>
<script>
const TAFEL = %s;
const gate = (meth) => fetch('/auskunft/gate?rnd=' + Date.now(),
  {method: 'POST', body: JSON.stringify({svcReqL: [{meth}]})}).then(r => r.text());
(async () => {
  let sw = 'nicht unterstützt';
  try {
    if (navigator.serviceWorker) {
      await navigator.serviceWorker.register('/auskunft/rmv/app/sw.js'); sw = 'aktiv';
    }
  } catch (e) { sw = 'blockiert'; }
  fetch('/sw-status?' + encodeURIComponent(sw));
  await gate('ServerInfo');
  await gate('StationBoard');
  document.getElementById('tafel').innerText = TAFEL;
  document.querySelectorAll('button').forEach(b => b.onclick = () => {
    document.getElementById('cookies').hidden = true;
  });
  setTimeout(() => { document.getElementById('cookies').hidden = false; }, 300);
})();
</script></body></html>"""

SW_JS = "self.addEventListener('activate', () => { if (navigator.setAppBadge) navigator.setAppBadge(1); });"
SERVER_INFO = '{"svcResL": [{"meth": "ServerInfo", "err": "OK", "res": {}}]}'


def _hook(
    app_status: int,
    mgate_body: str,
    mgate_status: int = 200,
    html: str = APP_HTML,
    seen: list[str] | None = None,
    log: dict[str, list[str]] | None = None,
) -> Callable[[BrowserContext], None]:
    import json

    tafel = (DATA_DIR / "tafel.txt").read_text(encoding="utf-8")

    def note(kind: str, route: Route) -> None:
        if log is not None:
            log.setdefault(kind, []).append(route.request.url)

    def app(route: Route) -> None:
        note("document", route)
        route.fulfill(
            status=app_status, content_type="text/html; charset=utf-8", body=html % json.dumps(tafel)
        )

    def matomo(route: Route) -> None:
        if seen is not None:
            seen.append(route.request.url)
        route.fulfill(status=200, content_type="text/javascript", body="")

    def mgate(route: Route) -> None:
        route.fulfill(status=mgate_status, content_type="application/json", body=mgate_body)

    def gate(route: Route) -> None:
        note("gate", route)
        body = SERVER_INFO if "ServerInfo" in (route.request.post_data or "") else mgate_body
        route.fulfill(status=mgate_status, content_type="application/json", body=body)

    def ballast(route: Route) -> None:
        note("ballast", route)
        route.fulfill(status=200, body=b"")

    def sw(route: Route) -> None:
        note("sw", route)
        route.fulfill(status=200, content_type="text/javascript", body=SW_JS)

    def sw_status(route: Route) -> None:
        note("sw_status", route)
        route.fulfill(status=204, body=b"")

    def hook(ctx: BrowserContext) -> None:
        ctx.route("https://www.rmv.de/auskunft/rmv/app/**", app)
        ctx.route("**/auskunft/bin/jp/mgate.exe*", mgate)
        ctx.route("**/auskunft/gate?*", gate)
        ctx.route("**/matomo.js", matomo)
        ctx.route("**/auskunft/rmv/app/sw.js", sw)
        ctx.route("**/sw-status?*", sw_status)
        for pattern in ("**/*.png", "**/*.woff2", "https://rmv.trm.digital/**"):
            ctx.route(pattern, ballast)

    return hook


@pytest.fixture
def fast_cfg(cfg: Config) -> Iterator[Config]:
    from dataclasses import replace

    yield replace(cfg, collector=replace(cfg.collector, settle_s=0.2, page_timeout_s=8, consent_wait_s=3))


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
    names = sorted(p.name for p in (tmp_path / "debug").iterdir())
    suffixes = sorted(n.rsplit("_", 1)[-1] if not n.endswith(".png") else ".png" for n in names)
    assert suffixes == [".png", "dom.html", "dom.txt", "net.json", "requests.txt"]
    requests = next(p for p in (tmp_path / "debug").iterdir() if p.name.endswith("_requests.txt"))
    assert "mgate.exe" in requests.read_text(encoding="utf-8")


def test_cookie_dialog_only_necessary_cookies(fast_cfg: Config) -> None:
    """RMV-Auskunft zeigt erst einen Cookie-Dialog; ohne Bestätigung und Neuladen keine Tafel."""
    body = (DATA_DIR / "stationboard.json").read_text(encoding="utf-8")
    seen: list[str] = []
    res = _collect(fast_cfg, _hook(200, body, html=CONSENT_HTML, seen=seen))
    assert res.ok and res.source == "net" and len(res.departures) == 6
    assert seen == []  # „Auswahl bestätigen“ ohne Zusatz-Cookies -> keine Webanalyse geladen


def test_lyra_gate_service_worker_and_ballast(fast_cfg: Config, tmp_path: Path) -> None:
    """Nachstellung des ersten echten Serverlaufs: Daten über /auskunft/gate, Service Worker, Ballast."""
    body = (DATA_DIR / "stationboard.json").read_text(encoding="utf-8")
    log: dict[str, list[str]] = {}
    res = _collect(fast_cfg, _hook(200, body, html=LYRA_HTML, log=log), debug=tmp_path / "debug")
    assert res.ok and res.source == "net" and len(res.departures) == 6, (res.error, log)
    assert len(log["gate"]) == 2  # ServerInfo + StationBoard
    assert len(log["document"]) == 1  # Tafel kam vor dem Cookie-Dialog -> kein Neuladen
    assert "sw" not in log, log  # Service Worker blockiert
    assert "ballast" not in log, log  # Bilder, Kacheln, Schriften, Banner nicht geladen
    requests = next((tmp_path / "debug").glob("*_requests.txt")).read_text(encoding="utf-8")
    assert "HAFAS ServerInfo <- " in requests and "StationBoard <- " in requests


def test_dom_fallback(fast_cfg: Config) -> None:
    res = _collect(fast_cfg, _hook(200, '{"svcResL": []}'))
    assert res.ok and res.source == "dom" and len(res.departures) == 5


def test_blocked(fast_cfg: Config) -> None:
    res = _collect(fast_cfg, _hook(403, ""))
    assert not res.ok and res.error and "403" in res.error and res.departures == []
