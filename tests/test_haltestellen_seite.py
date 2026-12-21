"""Seite „Haltestellen“ (21.12.2026): je Haltestelle Quote, Fahrten, Linien, eigener Beitrag; Karte."""

import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from rmv_monitor import db, metrics, stops, stops_page
from rmv_monitor.config import Config
from rmv_monitor.db import RunResult
from tests.helpers import TZ, dep

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=TZ)


def _st(stop_id: str, line: str, operator: str, n: int = 1, rt: bool = True) -> list[metrics.TripState]:
    return [
        metrics.TripState(
            f"{stop_id}|{line}|{operator}|{i}",
            f"Ort {stop_id}",
            NOW,
            stop_id,
            line,
            "Ziel",
            operator,
            rt,
            False,
            0,
            "net",
        )
        for i in range(n)
    ]


def _entry(rowid: int, name: str, hafas: str | None, active: bool = True) -> stops.StopEntry:
    return stops.StopEntry(rowid, name, hafas, active, "")


def test_lines_only_here() -> None:
    states = [
        *_st("A", "Bus 50", "VGF", 4),
        *_st("B", "50", "VGF", 2),  # dieselbe Linie anders geschrieben: nicht „nur hier“
        *_st("A", "Bus 61", "VGF"),
        *_st("A", "Bus 61", "ICB"),  # gleiche Nummer, anderer Betreiber: eigene Linie
        *_st("B", "RB 41", "HLB", 3, rt=False),
    ]
    cov = {c.stop_id: c for c in metrics.stop_coverage(states, 7, ["A", "B", "C"])}
    assert (cov["A"].lines, cov["A"].lines_only_here, cov["A"].only_here) == (3, 2, ("ICB",))
    assert (cov["B"].lines, cov["B"].lines_only_here, cov["B"].only_here) == (2, 1, ("HLB",))
    assert (cov["C"].lines, cov["C"].lines_only_here) == (0, 0)
    assert stops_page.contribution(cov["A"]) == "einzige Haltestelle für 1 Betreiber und 2 Linien"
    assert stops_page.contribution(cov["C"]) == stops_page.contribution(None) == "keine Fahrten"
    one = replace(cov["A"], only_here=(), lines_only_here=1)
    assert stops_page.contribution(one) == "einzige Haltestelle für 1 Linie"
    nothing = replace(cov["A"], only_here=(), lines_only_here=0)
    assert stops_page.contribution(nothing).startswith("nichts Eigenes")


def test_stop_rows_order_and_values() -> None:
    states = [*_st("1", "Bus 1", "SWG", 7), *_st("1", "Bus 2", "SWG", 7, rt=False)]
    cov = {c.stop_id: c for c in metrics.stop_coverage(states, 7, ["1"])}
    entries = [
        _entry(1, "Zeppelinstraße", "1"),
        _entry(2, "Ärztehaus 'Ü' \"50%\"", "2"),
        _entry(3, "Alt", "3", active=False),
        _entry(4, "Neu", None),
    ]
    rows = stops_page.stop_rows(entries, cov, {"1": NOW}, TZ)
    assert [r["Haltestelle"] for r in rows] == ["Ärztehaus 'Ü' \"50%\"", "Neu", "Zeppelinstraße", "Alt"]
    z = rows[2]
    assert (z["Echtzeitquote %"], z["Fahrten/Tag"], z["Linien"], z["Letzte Messung"]) == (
        50.0,
        2,
        2,
        "21.12. 12:00",
    )
    assert z["Beitrag"] == "einzige Haltestelle für 1 Betreiber und 2 Linien"
    assert rows[1]["HAFAS-ID"] == "(wird ermittelt)" and rows[1]["Echtzeitquote %"] is None
    assert rows[0]["Beitrag"] == "keine Fahrten" and rows[0]["Fahrten/Tag"] == 0


def test_positions_and_map_points() -> None:
    places = {("A", "Bstg 1"): (8.0, 50.0), ("A", "Bstg 2"): (8.2, 50.2), ("B", "x"): (9.0, 51.0)}
    where = stops_page.positions(places)
    assert where["A"] == pytest.approx((8.1, 50.1)) and where["B"] == (9.0, 51.0)
    states = [
        *_st("A", "Bus 1", "X", 9),
        *_st("A", "Bus 1", "X", 1, rt=False),
        *_st("B", "Bus 2", "Y", 1, rt=False),
    ]
    cov = {c.stop_id: c for c in metrics.stop_coverage(states, 7, ["A", "B", "C"])}
    entries = [
        _entry(1, "A <b>fett</b>", "A"),
        _entry(2, "B", "B"),
        _entry(3, "C ohne Lage", "C"),
        _entry(4, "Aus", "A", active=False),
        _entry(5, "Neu", None),
    ]
    pts = stops_page.map_points(entries, cov, where, 0.8)
    assert [p["name"] for p in pts] == ["A <b>fett</b>", "B"]  # Hinweis zeigt Text, kein HTML
    assert pts[0]["color"] == list(stops_page.COLORS["ok"]) and pts[1]["color"] == list(
        stops_page.COLORS["low"]
    )
    assert pts[0]["info"].startswith("Echtzeitquote 90,0 % · ")
    assert [stops_page.level(q, 0.8) for q in (None, 0.8, 0.79, 0.5, 0.49)] == [
        "none",
        "ok",
        "mid",
        "mid",
        "low",
    ]


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_page_with_map(cfg: Config, conn: sqlite3.Connection) -> None:
    from tests.test_dashboard import _app

    now = datetime.now(TZ)
    sid = cfg.stops[0].id
    t = now - timedelta(minutes=50)
    d = replace(dep(t, line="Bus 50", operator="VGF", stop_id=sid), lon=8.66, lat=50.11)
    db.save_run(conn, RunResult(sid, now - timedelta(hours=1), True, "net", [d]))
    conn.commit()
    at = _app("haltestellen")
    assert not at.exception, at.exception
    assert [t.label for t in at.tabs] == ["Je Haltestelle", "Karte", "Letzte Messung", "Verwalten"]
    assert at.get("deck_gl_json_chart"), "Karte fehlt"
    frame = at.dataframe[0].value
    assert "Beitrag" in frame.columns and "Linien nur hier" in frame.columns
    assert at.text_input(key="new_stop_name")  # Verwalten weiter auf der Seite


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_page_without_positions() -> None:
    from tests.test_dashboard import _app

    at = _app("haltestellen")
    assert not at.exception, at.exception
    assert not at.get("deck_gl_json_chart")
    assert any("Noch keine Lage bekannt" in i.value for i in at.info)


def test_map_options_are_not_expressions() -> None:
    """pydeck macht aus Text-Optionen Ausdrücke („@@=pixels“); nur Spaltennamen dürfen Ausdrücke sein."""
    import json

    pts = [{"name": "A", "lon": 8.6, "lat": 50.1, "color": [1, 2, 3, 255], "info": "x"}]
    layer = json.loads(stops_page.deck(pts).to_json())["layers"][0]
    exprs = {k: v for k, v in layer.items() if isinstance(v, str) and v.startswith("@@=")}
    assert exprs == {"getPosition": "@@=[lon, lat]", "getFillColor": "@@=color"}
    assert layer["radiusMinPixels"] == 6 and layer["radiusMaxPixels"] == 12
