"""Übersicht: Haltestellen als Sechseck-Kacheln (Farbe = Status, Füllstand = Anteil mit Prognose)."""

import re
import sqlite3
from datetime import datetime, timedelta

import pytest

from rmv_monitor import dashboard, db, metrics, stops
from rmv_monitor.db import RunResult
from tests.helpers import TZ, dep

NOW = datetime(2026, 12, 16, 15, 0, tzinfo=TZ)


def _save(conn: sqlite3.Connection, stop_id: str, rt: list[int | None]) -> None:
    ts = NOW - timedelta(minutes=10)
    deps = [
        dep(ts + timedelta(minutes=5 + i), stop_id=stop_id, trip=f"{stop_id}-{i}", rt_delay=r)
        for i, r in enumerate(rt)
    ]
    db.save_run(conn, RunResult(stop_id, ts, True, "net", deps))


def _entry(conn: sqlite3.Connection, name: str, hafas_id: str | None) -> None:
    e = stops.add_stop(conn, name, NOW)
    if hafas_id:
        stops.set_hafas_id(conn, e.rowid, hafas_id, NOW)


def test_rt_share() -> None:
    run = metrics.StopRun(1, "1", NOW, True, None, departures=40, with_rt=37, cancelled=2)
    assert run.rt_share == 37 / 40
    assert metrics.StopRun(1, "1", NOW, True, None, 0, 0, 3).rt_share is None  # keine Abfahrten


def test_tiles_status_fill_and_escaping(conn: sqlite3.Connection) -> None:
    _entry(conn, "Grün <script>alert(1)</script>", "1")
    _entry(conn, 'Rot "Ä" 50%_;', "2")
    _entry(conn, "Neu & Co", None)
    _save(conn, "1", [0, 0, 0, None])  # 3 von 4 mit Prognose
    _save(conn, "2", [None, None])
    lights = dashboard.stop_light_data(conn, stops.list_stops(conn), TZ, NOW)
    assert [(x.status, x.share) for x in lights] == [("ok", 0.75), ("no_rt", 0.0), ("pending", None)]
    html = dashboard.hex_tiles(lights)
    assert "<script>" not in html and "&lt;script&gt;" in html  # frei eingegebene Namen maskiert
    assert "Rot &quot;Ä&quot; 50%_;" in html and 'Rot "Ä"' not in html  # auch im title-Attribut sicher
    assert "hex-ok" in html and "hex-no_rt" in html and "hex-pending" in html
    assert "--fill:75%" in html and "3 / 4" in html and "14:50" in html
    assert "\n\n" not in html and not re.search(r"\n {4}", html)  # Markdown würde sonst Code-Blöcke bilden


def test_tiles_honeycomb_fills_width(conn: sqlite3.Connection) -> None:
    """Wabe ohne feste Reihen: alle Kacheln in einem Behälter, der Browser bricht nach Breite um.

    Kachelzahl je Reihe und Versatz jeder zweiten Reihe kommen aus Container-Abfragen (reines CSS).
    """
    for i in range(12):
        _entry(conn, f"Halt {i}", str(i + 1))
    _entry(conn, "Alarm-Halt", "99")
    html = dashboard.hex_tiles(dashboard.stop_light_data(conn, stops.list_stops(conn), TZ, NOW), {"99"})
    assert "hex-row" not in html and html.count('<div class="hex-grid">') == 1
    tiles = html.split('<div class="hex-grid">')[1]
    assert tiles.count('class="hex ') == 13 and tiles.count('class="hex-alarm"') == 1
    assert "shape-outside" not in html and "container-type:inline-size" in html
    # 5 je Reihe: Muster alle 9 Kacheln, ab der 6. eingerückt (5, 4, 5, 4, …)
    assert "@container (width >= 831px) and (width < 997px)" in html
    assert ".hex-grid>div:nth-child(9n+6){margin-left:86px}" in html
    assert ".hex-grid>div{" in html  # Kachel und Alarmrahmen sind gleich große Elemente der Wabe


def test_tiles_empty() -> None:
    assert dashboard.hex_tiles([]) == ""


_ROWS_JS = """() => {
  const tiles = [...document.querySelectorAll('.hex-alarm, .hex')]
    .filter(e => !e.parentElement.matches('.hex-alarm'));
  const rows = {};
  for (const e of tiles) {
    const r = e.getBoundingClientRect();
    (rows[Math.round(r.top)] ||= []).push(r.left);
  }
  const box = document.querySelector('.hex-main').getBoundingClientRect();
  const bottom = Math.max(...tiles.map(e => e.getBoundingClientRect().bottom));
  return {rows: Object.keys(rows).map(Number).sort((a, b) => a - b)
            .map(y => [rows[y].length, Math.min(...rows[y])]),
          overflow: bottom - box.bottom, left: box.left};
}"""


def test_honeycomb_layout_in_browser(conn: sqlite3.Connection) -> None:
    """Im echten Browser: Reihen abwechselnd bündig/eingerückt, eingerückte Reihe eine Kachel weniger,
    nichts ragt unter den Wabe-Bereich – auch bei Zoom (Rundung) und schmalen Spalten."""
    sync_api = pytest.importorskip("playwright.sync_api")
    for i in range(23):
        _entry(conn, f"Halt {i}", str(i + 1))
    html = dashboard.hex_tiles(dashboard.stop_light_data(conn, stops.list_stops(conn), TZ, NOW), {"5"})
    with sync_api.sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Exception as exc:  # pragma: no cover - nur ohne Browser
            if "Executable doesn't exist" in str(exc):
                pytest.skip("Chromium für Playwright nicht installiert")
            raise
        page = browser.new_page()
        page.set_content(f'<div id="spalte" style="margin:0;padding:0">{html}</div>')
        for width in (300, 520, 610, 700, 800, 1000, 1500, 2400):
            for zoom in ("1", "1.1", "1.2", "1.25", "0.9", "1.5"):
                page.evaluate(
                    "([w, z]) => { const s = document.getElementById('spalte');"
                    " s.style.width = w + 'px'; s.style.zoom = z; }",
                    [width, zoom],
                )
                got = page.evaluate(_ROWS_JS)
                rows, where = got["rows"], f"Breite {width}, Zoom {zoom}: {got}"
                assert sum(n for n, _x in rows) == 23, where
                assert got["overflow"] <= 1, where
                full = rows[0][0]
                lefts = {round(x - got["left"]) for _n, x in rows[0::2]}
                assert len(lefts) == 1, where  # alle bündigen Reihen gleich weit links
                if full > 1:
                    assert all(n == full for n, _x in rows[0:-1:2]), where
                    assert all(n == full - 1 for n, _x in rows[1:-1:2]), where
                    assert all(x > rows[0][1] + 40 for _n, x in rows[1::2]), where  # eingerückt
        browser.close()
