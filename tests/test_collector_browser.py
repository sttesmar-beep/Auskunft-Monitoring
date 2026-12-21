"""Collector Ende-zu-Ende mit echtem Chromium, aber ohne Internet: rmv.de wird per Routing nachgestellt."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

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

# Nachbildung der RMV-Auskunft nach dem Serverlauf vom 16.12.2026 (Screenshot): Die Haltestelle aus der
# Adresse wird NICHT übernommen, das Feld „Haltestelle/Ort“ bleibt leer, die App fragt nur ServerInfo und
# LocDetails ab (LocDetails hier ohne svcResL). Eine Tafel gibt es erst nach Eingabe, Vorschlag und „SUCHEN“.
# Im Cookie-Dialog erscheint „Alle bestätigen“ sofort, „Auswahl bestätigen“ erst etwas später.
SEARCH_HTML = """<!doctype html><html><body>
<div role="tablist"><button role="tab">Verbindungen</button><button role="tab">Abfahrten</button></div>
<input id="ort" placeholder="Haltestelle/Ort" autocomplete="off"><ul id="vorschlaege" role="listbox"></ul>
<button id="suchen" style="text-transform: uppercase">Suchen</button><div id="meldung"></div>
<div id="tafel"></div><input placeholder="Ort finden">
<div id="cookies" hidden><p>Cookie Einstellungen</p>
  <button id="alle">Alle bestätigen</button><button id="auswahl" hidden>Auswahl bestätigen</button></div>
<script>
const TAFEL = %s;
let gewaehlt = null;
const gate = (meth, extra) => fetch('/auskunft/gate?rnd=' + Date.now(),
  {method: 'POST', body: JSON.stringify({svcReqL: [Object.assign({meth}, extra || {})]})})
  .then(r => r.json());
function speichern(wahl) {
  localStorage.setItem('consent', wahl);
  document.getElementById('cookies').hidden = true;
  if (wahl === 'alle') {
    const s = document.createElement('script'); s.src = '/matomo.js'; document.body.appendChild(s);
  }
}
document.getElementById('auswahl').onclick = () => speichern('auswahl');
document.getElementById('alle').onclick = () => speichern('alle');
gate('ServerInfo').then(() => gate('LocDetails', {req: {locL: [{extId: '936433'}]}}));
if (!localStorage.getItem('consent')) {
  setTimeout(() => { document.getElementById('cookies').hidden = false; }, 300);
  setTimeout(() => { document.getElementById('auswahl').hidden = false; }, 900);
}
document.getElementById('ort').addEventListener('input', async (e) => {
  gewaehlt = null;
  const res = await gate('LocMatch', {req: {input: {loc: {name: e.target.value}}}});
  const ul = document.getElementById('vorschlaege'); ul.innerHTML = '';
  for (const loc of res.svcResL[0].res.match.locL) {
    const li = document.createElement('li'); li.setAttribute('role', 'option');
    const typ = document.createElement('div'); typ.innerText = loc.typ;  // wie rmv.de: Art über dem Namen
    const name = document.createElement('div'); name.innerText = loc.name;
    li.append(typ, name);
    li.onclick = () => { gewaehlt = loc.extId; e.target.value = loc.name; ul.innerHTML = ''; };
    ul.appendChild(li);
  }
  const mehr = document.createElement('li'); mehr.setAttribute('role', 'option');
  mehr.innerText = 'Mehr Ergebnisse'; ul.appendChild(mehr);
});
document.getElementById('suchen').onclick = async () => {
  if (!gewaehlt) { document.getElementById('meldung').innerText = 'Bitte Haltestelle wählen'; return; }
  await gate('StationBoard', {req: {stbLoc: {lid: 'A=1@O=Gießen Bahnhof@X=8663753@L=' + gewaehlt + '@'}}});
  document.getElementById('tafel').innerText = TAFEL;
};
</script></body></html>"""
LOC_DETAILS = '{"err": "OK", "hinweis": "Antwort ohne svcResL"}'
LOC_MATCH = json.dumps(
    {
        "svcResL": [
            {
                "meth": "LocMatch",
                "err": "OK",
                "res": {
                    "match": {
                        "locL": [
                            {"typ": "Haltestelle", "name": "Gießen Oswaldsgarten", "extId": "936400"},
                            {"typ": "Haltestelle", "name": "Gießen Bahnhofstraße", "extId": "936401"},
                            {"typ": "Adresse", "name": "Gießen, Bahnhof", "extId": "A1"},
                            {"typ": "Haltestelle", "name": "Gießen  bahnhof", "extId": "936433"},
                        ]
                    }
                },
            }
        ]
    }
)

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
        post = route.request.post_data or ""
        meth = json.loads(post)["svcReqL"][0]["meth"] if post else "?"
        note("gate", route)
        note(f"gate_{meth}", route)
        if meth == "StationBoard":
            if log is not None:
                log.setdefault("stb_post", []).append(post)
            body = mgate_body
        else:
            body = {"ServerInfo": SERVER_INFO, "LocDetails": LOC_DETAILS, "LocMatch": LOC_MATCH}[meth]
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

    yield replace(
        cfg,
        collector=replace(cfg.collector, settle_s=0.2, page_timeout_s=8, consent_wait_s=3, direct_wait_s=1),
    )


def _collect(  # type: ignore[no-untyped-def]
    cfg: Config,
    hook: Callable[[BrowserContext], None],
    debug: Path | None = None,
    stop: Stop = Stop("936433", "Gießen Bahnhof"),  # noqa: B008
):
    clock = lambda: datetime(2026, 12, 16, 10, 20, tzinfo=TZ)  # noqa: E731
    try:
        with Collector(cfg, debug_dir=debug, context_hook=hook, clock=clock) as c:
            return c.collect(stop)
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
    assert suffixes == [".png", "dom.html", "dom.txt", "gate.json", "net.json", "requests.txt"]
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


def test_search_like_a_passenger(fast_cfg: Config, tmp_path: Path) -> None:
    """Echte RMV-Auskunft: leeres Feld, Tafel erst nach Name eintippen, Vorschlag wählen, „SUCHEN“."""
    body = (DATA_DIR / "stationboard.json").read_text(encoding="utf-8")
    seen: list[str] = []
    log: dict[str, list[str]] = {}
    hook = _hook(200, body, html=SEARCH_HTML, seen=seen, log=log)
    res = _collect(fast_cfg, hook, debug=tmp_path / "debug")
    assert res.ok and res.source == "net" and len(res.departures) == 6, (res.error, log)
    assert seen == []  # nie „Alle bestätigen“ -> keine Webanalyse
    assert len(log["stb_post"]) == 1 and "@L=936433@" in log["stb_post"][0]  # richtiger Vorschlag gewählt
    gate = json.loads(next((tmp_path / "debug").glob("*_gate.json")).read_text(encoding="utf-8"))
    by_meth = {tuple(e["request_methods"]): e for e in gate}
    assert by_meth[("LocDetails",)]["response"] == json.loads(LOC_DETAILS)  # auch ohne svcResL
    assert by_meth[("LocDetails",)]["request"]["svcReqL"][0]["req"]["locL"][0]["extId"] == "936433"
    assert ("StationBoard",) in by_meth
    requests = next((tmp_path / "debug").glob("*_requests.txt")).read_text(encoding="utf-8")
    assert "HAFAS (kein svcResL) <- " in requests and "Anfrage: LocDetails" in requests


def test_never_accept_all_cookies(fast_cfg: Config, caplog: pytest.LogCaptureFixture) -> None:
    """Gibt es nur „Alle bestätigen“, wird nichts geklickt (Entscheidung: nur erforderliche Cookies)."""
    body = (DATA_DIR / "stationboard.json").read_text(encoding="utf-8")
    seen: list[str] = []
    html = SEARCH_HTML.replace("document.getElementById('auswahl').hidden = false;", "")
    _collect(fast_cfg, _hook(200, body, html=html, seen=seen))
    assert seen == []
    assert "Auswahl bestätigen" in caplog.text and "nicht gefunden" in caplog.text


def test_search_without_matching_suggestion(fast_cfg: Config) -> None:
    """Kein passender Vorschlag: kein falscher Treffer, sondern ein Fehler mit verständlicher Meldung."""
    body = (DATA_DIR / "stationboard.json").read_text(encoding="utf-8")
    log: dict[str, list[str]] = {}
    hook = _hook(200, body, html=SEARCH_HTML, log=log)
    res = _collect(fast_cfg, hook, stop=Stop("999999", "Haltestelle 999999 (Name eintragen)"))
    assert not res.ok and "stb_post" not in log
    assert res.error and "kein Vorschlag passt genau" in res.error
    assert "Haltestelle Gießen Oswaldsgarten" in res.error  # Vorschläge vollständig, nicht nur „Haltestelle“


def test_stop_id_mismatch_is_logged(fast_cfg: Config, caplog: pytest.LogCaptureFixture) -> None:
    """Name passt, aber die HAFAS-ID der gefundenen Haltestelle weicht von der Konfiguration ab: Warnung."""
    body = (DATA_DIR / "stationboard.json").read_text(encoding="utf-8")
    res = _collect(fast_cfg, _hook(200, body, html=SEARCH_HTML), stop=Stop("111111", "Gießen Bahnhof"))
    assert res.ok  # gemessen wird trotzdem
    warn = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any("111111" in m and "936433" in m for m in warn), warn


def test_stop_id_match_no_warning(fast_cfg: Config, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="rmv_monitor")
    body = (DATA_DIR / "stationboard.json").read_text(encoding="utf-8")
    res = _collect(fast_cfg, _hook(200, body, html=SEARCH_HTML))
    assert res.ok
    assert not [r for r in caplog.records if r.levelname == "WARNING" and "ID" in r.getMessage()]
    assert "HAFAS-ID 936433 passt" in caplog.text


def test_new_stop_without_id(fast_cfg: Config, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Im Dashboard neu angelegt: nur der Name; die HAFAS-ID kommt aus der StationBoard-Anfrage."""
    caplog.set_level(logging.INFO, logger="rmv_monitor")
    body = (DATA_DIR / "stationboard.json").read_text(encoding="utf-8")
    res = _collect(
        fast_cfg,
        _hook(200, body, html=SEARCH_HTML),
        debug=tmp_path / "debug",
        stop=Stop("", "Gießen Bahnhof"),
    )
    assert res.ok and res.board_stop_ids == ("936433",), res.error
    assert not [r for r in caplog.records if r.levelname == "WARNING" and "ID" in r.getMessage()]
    assert all(p.name.startswith("neu_") for p in (tmp_path / "debug").iterdir())


# Seite, die beim Start noch eine Tafel für eine andere Haltestelle (936433) abruft, bevor gesucht wird
STALE_HTML = SEARCH_HTML.replace(
    "gate('ServerInfo').then(",
    "gate('StationBoard', {req: {stbLoc: {lid: 'A=1@O=Alt@L=936433@'}}});\ngate('ServerInfo').then(",
)


def _collect_many(cfg: Config, hook: Callable[[BrowserContext], None], stops: list[Stop]) -> list[Any]:
    clock = lambda: datetime(2026, 12, 16, 10, 20, tzinfo=TZ)  # noqa: E731
    try:
        with Collector(cfg, context_hook=hook, clock=clock) as c:
            return [c.collect(s) for s in stops]
    except Exception as exc:  # pragma: no cover - nur ohne Browser
        if "Executable doesn't exist" in str(exc):
            pytest.skip("Chromium für Playwright nicht installiert")
        raise


def test_fresh_session_per_stop(fast_cfg: Config, caplog: pytest.LogCaptureFixture) -> None:
    """Jede Haltestelle bekommt eine eigene, frische Browsersitzung mit eigenem Cookie-Dialog.

    Eine gemeinsame Sitzung je Runde (Dez. 2026) brach auf der echten Seite ab der zweiten Haltestelle
    die Suche ab; die nachgestellte Seite zeigte das nicht. Darum hält dieser Test die frische Sitzung fest.
    """
    caplog.set_level(logging.INFO, logger="rmv_monitor.collector")
    body = (DATA_DIR / "stationboard.json").read_text(encoding="utf-8")
    inner = _hook(200, body, html=SEARCH_HTML)
    contexts: list[BrowserContext] = []

    def hook(context: BrowserContext) -> None:
        contexts.append(context)
        inner(context)

    stop = Stop("936433", "Gießen Bahnhof")
    results = _collect_many(fast_cfg, hook, [stop, stop, stop])
    assert [r.ok for r in results] == [True, True, True], [r.error for r in results]
    assert len(contexts) == 3 and len({id(c) for c in contexts}) == 3
    assert caplog.text.count("Cookie-Dialog bestätigt") == 3
    assert "Zeiten: Laden " in caplog.text and " · Suche " in caplog.text and " · Nachlauf " in caplog.text


@pytest.mark.parametrize("direct_wait_s", [0, 1])
def test_stale_board_of_previous_stop_is_ignored(fast_cfg: Config, direct_wait_s: float) -> None:
    """Eine fremde Tafel (936433), die die Seite von sich aus lädt, zählt nicht für die gesuchte (936400)."""
    cfg = replace(fast_cfg, collector=replace(fast_cfg.collector, direct_wait_s=direct_wait_s))
    body = (DATA_DIR / "stationboard.json").read_text(encoding="utf-8")
    log: dict[str, list[str]] = {}
    hook = _hook(200, body, html=STALE_HTML, log=log)
    first, second = _collect_many(
        cfg, hook, [Stop("936433", "Gießen Bahnhof"), Stop("936400", "Gießen Oswaldsgarten")]
    )
    assert first.ok and second.ok, (first.error, second.error)
    assert any("@L=936433@" in p and "O=Alt" in p for p in log["stb_post"])  # die alte Tafel kam wirklich
    assert second.board_stop_ids == ("936400",)
    assert {d.stop_id for d in second.departures} == {"936400"} and len(second.departures) == 6


def test_two_lanes_with_real_browser(fast_cfg: Config, caplog: pytest.LogCaptureFixture) -> None:
    """Zwei Stränge mit echtem Chromium (je Thread ein Playwright): alle Haltestellen richtig gemessen."""
    import functools
    import os

    from rmv_monitor import scheduler

    caplog.set_level(logging.INFO)
    body = (DATA_DIR / "stationboard.json").read_text(encoding="utf-8")
    hook = _hook(200, body, html=SEARCH_HTML)
    clock = lambda: datetime(2026, 12, 16, 10, 20, tzinfo=TZ)  # noqa: E731
    cfg = replace(fast_cfg, schedule=replace(fast_cfg.schedule, parallel=2, pause_between_stops_s=0))
    stops = tuple(Stop("936433", "Gießen Bahnhof") for _ in range(4))
    factory = functools.partial(Collector, context_hook=hook, clock=clock)
    try:
        res = scheduler.run_cycle(
            cfg, Path(os.environ["RMV_MONITOR_DB"]), stops=stops, save=False, collector_factory=factory
        )
    except Exception as exc:  # pragma: no cover - nur ohne Browser
        if "Executable doesn't exist" in str(exc):
            pytest.skip("Chromium für Playwright nicht installiert")
        raise
    assert [r.ok for r in res] == [True] * 4, [r.error for r in res]
    assert caplog.text.count("Cookie-Dialog bestätigt") == 4
    assert "(2 gleichzeitig)" in caplog.text and "Messstrang ausgefallen" not in caplog.text
    assert "Startsperre" not in caplog.text  # die Sperre wurde jedes Mal nach dem Cookie-Dialog frei


def test_search_button_busy_for_three_seconds(fast_cfg: Config) -> None:
    """Server 21.12.: „SUCHEN“ war nach dem Vorschlag kurz nicht bereit („scroll_into_view_if_needed:
    Timeout … exceeded“, 6 von 5728 Messungen). Bis 4 s Wartezeit gilt die Messung."""
    body = (DATA_DIR / "stationboard.json").read_text(encoding="utf-8")
    busy = (
        "li.onclick = () => { gewaehlt = loc.extId; e.target.value = loc.name; ul.innerHTML = ''; "
        # Knopf bleibt da (Rolle), ist aber 3 s lang nicht sichtbar
        "const b = document.getElementById('suchen'); b.style.cssText = 'width:0;height:0;padding:0;"
        "border:0;overflow:hidden'; setTimeout(() => { b.style.cssText = ''; }, 3000); };"
    )
    original = "li.onclick = () => { gewaehlt = loc.extId; e.target.value = loc.name; ul.innerHTML = ''; };"
    assert original in SEARCH_HTML
    res = _collect(fast_cfg, _hook(200, body, html=SEARCH_HTML.replace(original, busy)))
    assert res.ok and res.source == "net" and len(res.departures) == 6, res.error
