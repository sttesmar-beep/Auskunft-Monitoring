"""Übersicht: Haltestellen als Sechseck-Kacheln (Farbe = Status, Füllstand = Anteil mit Prognose)."""

import re
import sqlite3
from datetime import datetime, timedelta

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

    Der Versatz jeder zweiten Reihe kommt aus einem Platzhalter mit shape-outside (reines CSS).
    """
    for i in range(12):
        _entry(conn, f"Halt {i}", str(i + 1))
    _entry(conn, "Alarm-Halt", "99")
    html = dashboard.hex_tiles(dashboard.stop_light_data(conn, stops.list_stops(conn), TZ, NOW), {"99"})
    assert "hex-row" not in html and html.count('<div class="hex-wabe">') == 1
    tiles = html.split('<div class="hex-wabe">')[1]
    assert tiles.count('class="hex ') == 13 and tiles.count('class="hex-alarm"') == 1
    assert "shape-outside" in html and ".hex-wabe::before" in html
    assert ".hex-wabe>div" in html  # Kachel und Alarmrahmen sind gleich große Elemente der Wabe


def test_tiles_empty() -> None:
    assert dashboard.hex_tiles([]) == ""
