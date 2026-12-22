"""Übersicht: Alarmblock, Messrunde/Kapazität, Heatmap, Tabellen mit Mindestfahrten, Filter „Alle“."""

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from rmv_monitor import alerts, dashboard, db, metrics, stops
from rmv_monitor.config import Config
from rmv_monitor.db import RunResult
from tests.helpers import TZ, dep

NOW = datetime(2026, 12, 16, 15, 0, tzinfo=TZ)
APP = str(Path(dashboard.__file__))


def _run(conn: sqlite3.Connection, stop_id: str, ts: datetime, duration_s: float, ok: bool = True) -> None:
    deps = [dep(ts + timedelta(minutes=5), stop_id=stop_id, trip=f"{stop_id}-{ts:%H%M}", rt_delay=0)]
    db.save_run(conn, RunResult(stop_id, ts, ok, "net", deps if ok else [], duration_s=duration_s))


# --- B: Messrunde und Platz für weitere Haltestellen (metrics) ---


def test_cycle_load(conn: sqlite3.Connection) -> None:
    _run(conn, "1", NOW - timedelta(minutes=20), 30.0)  # ältere Messung zählt nicht
    _run(conn, "1", NOW - timedelta(minutes=10), 14.0)
    _run(conn, "2", NOW - timedelta(minutes=10), 16.0)
    _run(conn, "9", NOW - timedelta(minutes=10), 99.0)  # nicht mehr abgefragt
    load = metrics.cycle_load(conn, ["1", "2"], 5.0, 10, 0.8, NOW - timedelta(days=1))
    assert load is not None
    assert load.cycle_s == 35.0  # 14 + 16 + 1 Pause – dieselbe Schätzung wie der Alarm „Messrunde zu lang“
    assert load.cycle_s == metrics.cycle_estimate_s(conn, ["1", "2"], 5.0, NOW - timedelta(days=1))
    assert load.avg_stop_s == 15.0 and load.stops == 2
    assert load.share == pytest.approx(35 / 600)
    assert load.free_stops == (480 - 35) // 20  # (Grenze 80 % von 600 s − Runde) / (Ø Dauer + Pause)
    assert load.level == "ok"


def test_cycle_load_levels_and_limits(conn: sqlite3.Connection) -> None:
    since = NOW - timedelta(days=1)
    for i in range(10):
        _run(conn, str(i), NOW - timedelta(minutes=10), 40.0)
    # 10 × 40 s + 9 × 5 s = 445 s von 600 s = 74 % → gelb (60–80 %), kein Platz mehr: (480−445)/45 < 1
    load = metrics.cycle_load(conn, [str(i) for i in range(10)], 5.0, 10, 0.8, since)
    assert load is not None and load.level == "warn" and load.free_stops == 0
    load = metrics.cycle_load(conn, [str(i) for i in range(10)], 5.0, 8, 0.8, since)  # 445 von 480 s
    assert load is not None and load.level == "high" and load.free_stops == 0  # nie negativ
    off = metrics.cycle_load(conn, [str(i) for i in range(10)], 5.0, 10, 0.0, since)  # Alarm aus
    assert off is not None and off.limit_share == 1.0 and off.free_stops == (600 - 445) // 45
    assert metrics.cycle_load(conn, ["x"], 5.0, 10, 0.8, since) is None  # keine Messung


def test_mean_durations(conn: sqlite3.Connection) -> None:
    _run(conn, "1", NOW - timedelta(minutes=20), 10.0)
    _run(conn, "1", NOW - timedelta(minutes=10), 20.0)
    _run(conn, "2", NOW - timedelta(days=2), 50.0)  # außerhalb des Zeitraums
    assert metrics.mean_durations(conn, NOW - timedelta(days=1)) == {"1": 15.0}


def test_cycle_card_text_and_colours() -> None:
    load = metrics.CycleLoad(cycle_s=220.0, interval_s=600.0, stops=11, avg_stop_s=15.0, pause_s=5.0)
    html = dashboard.cycle_card(load).replace("&nbsp;", " ")
    assert "3:40 min" in html and "10 min Takt" in html and "37 %" in html
    assert "Ø 15 s je Haltestelle + 5 s Pause" in html and "Grenze 80 %" in html
    assert "Platz für ca. 13 weitere Haltestellen" in html and "cyc-ok" in html
    full = metrics.CycleLoad(cycle_s=500.0, interval_s=600.0, stops=25, avg_stop_s=15.0, pause_s=5.0)
    assert "cyc-high" in dashboard.cycle_card(full) and "über der Grenze" in dashboard.cycle_card(full)
    assert "noch keine Messung" in dashboard.cycle_card(None)


# --- A: Alarmblock und roter Rand ---


def _alarms(conn: sqlite3.Connection, *alarms: tuple[str, str, str, int]) -> None:
    """Alarme (Schlüssel, Art, Betrifft, vor wie vielen Minuten begonnen) – älteste zuerst eintragen.

    update_state beendet, was nicht mehr gemeldet wird; daher je Zeitpunkt alle bis dahin begonnenen.
    """
    started: list[alerts.Finding] = []
    for key, kind, subject, ago in sorted(alarms, key=lambda a: -a[3]):
        started.append(alerts.Finding(key, kind, subject, "d"))
        alerts.update_state(conn, list(started), NOW - timedelta(minutes=ago), 24)


def test_alarm_banner(conn: sqlite3.Connection) -> None:
    _alarms(
        conn,
        ("no_rt_stop:7", "no_rt_stop", "Halt <b>'x'</b> 50%_;", 25),
        ("outage:operator:SWG", "outage", "Betreiber SWG", 90),
    )
    html = dashboard.alarm_banner(alerts.active_alerts(conn), NOW)
    assert "⚠ 2 aktive Alarme" in html and "alarm-block" in html
    assert alerts.KIND_LABELS["no_rt_stop"] in html and alerts.KIND_LABELS["outage"] in html
    assert "&lt;b&gt;" in html and "<b>'x'" not in html  # Betroffenes maskiert
    assert "seit 25 min" in html and "seit 1 h 30 min" in html
    assert "\n\n" not in html
    ok = dashboard.alarm_banner([], NOW)
    assert "✓ Keine aktiven Alarme" in ok and 'class="alarm-block"' not in ok


def test_alarmed_stops_get_red_frame(conn: sqlite3.Connection) -> None:
    for name, hid in (("A-Halt", "1"), ("B-Halt", "2"), ("C-Halt", "3"), ("D-Halt", "4")):
        e = stops.add_stop(conn, name, NOW)
        stops.set_hafas_id(conn, e.rowid, hid, NOW)
    _alarms(
        conn,
        ("no_rt_stop:1", "no_rt_stop", "A-Halt", 20),
        ("collector:3", "collector", "C-Halt", 20),
        ("implausible:4", "implausible", "D-Halt", 20),
        ("outage:operator:SWG", "outage", "Betreiber SWG", 20),
    )
    ids = dashboard.alarmed_stops(alerts.active_alerts(conn))
    assert ids == {"1", "3", "4"}
    html = dashboard.hex_tiles(dashboard.stop_light_data(conn, stops.list_stops(conn), TZ, NOW), ids)
    assert html.count('class="hex-alarm"') == 3 and "⚠ Alarm" in html
    tiles = html.rsplit("</style>", 1)[1]
    assert tiles.split("B-Halt")[0].count('class="hex-alarm"') == 1  # A-Halt mit Rahmen, B-Halt ohne


# --- C: Heatmap ---


def _trip(ts: datetime, stop_id: str, operator: str, trip: str, rt: int | None) -> metrics.TripState:
    return metrics.TripState(
        trip, "Abfahrtsort", ts, stop_id, "1", "Ziel", operator, rt is not None, False, rt, "n"
    )


def test_heatmap_rows() -> None:
    h = NOW.replace(minute=10)
    states = [_trip(h, "1", "SWG", f"a{i}", 0 if i < 3 else None) for i in range(4)]  # 3/4
    states += [_trip(h + timedelta(hours=1), "1", "SWG", "b", None)]  # nur 1 Fahrt
    states += [_trip(h, "2", "ESWE", f"c{i}", 0) for i in range(5)]
    rows = dashboard.heatmap_rows(states, TZ, "query_stop", {"1": "A-Halt 'x'", "2": "B-Halt"}, min_trips=3)
    assert [(r["Zeile"], r["Stunde"][-8:-3], r["Quote %"], r["Fahrten"]) for r in rows] == [
        ("A-Halt 'x'", "15:00", 75.0, 4),
        ("A-Halt 'x'", "16:00", None, 1),  # zu wenige Fahrten: keine Farbe, nur Rahmen
        ("B-Halt", "15:00", 100.0, 5),
    ]
    assert rows[1]["wenig"] and not rows[0]["wenig"]
    by_op = dashboard.heatmap_rows(states, TZ, "operator", {}, min_trips=3)
    assert sorted({r["Zeile"] for r in by_op}) == ["ESWE", "SWG"]
    assert dashboard.heatmap_order(rows) == ["A-Halt 'x'", "B-Halt"]  # schlechteste Zeile oben


def test_heatmap_colours_diverge_around_baseline() -> None:
    dark = dashboard.heat_scale(0.8, dark=True)
    light = dashboard.heat_scale(0.8, dark=False)
    assert dark.domain == [0, 80, 100] and light.domain == [0, 80, 100]
    assert dark.range[1] == "#383838" and light.range[1] == "#efefef"  # neutrale graue Mitte
    assert dark.range[0] != dark.range[2]


# --- D: Tabellen ---


def test_table_rows_min_trips_and_sort() -> None:
    rows = [
        metrics.QuoteRow("Klein", trips=3, with_rt=0, cancelled=0),
        metrics.QuoteRow("Groß", trips=500, with_rt=450, cancelled=0),
        metrics.QuoteRow("Mittel", trips=100, with_rt=20, cancelled=10),
        metrics.QuoteRow("Gleich", trips=60, with_rt=10, cancelled=0),
    ]
    shown, hidden = dashboard.table_rows(rows, "Betreiber", min_trips=20)
    assert [r["Betreiber"] for r in shown] == ["Mittel", "Groß", "Gleich"]  # ohne Echtzeit 70, 50, 50
    assert hidden == 1 and shown[0]["Echtzeitquote %"] == 22.2
    assert dashboard.table_rows(rows, "Betreiber", min_trips=0)[1] == 0


# --- A, B, E im Dashboard ---


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_overview_banner_cycle_and_all_stops(cfg: Config, conn: sqlite3.Connection) -> None:
    now = datetime.now(TZ)
    stop = cfg.stops[0]
    _run(conn, stop.id, now - timedelta(minutes=5), 12.0)
    at = AppTest.from_file(APP, default_timeout=60).run()
    assert not at.exception, at.exception
    md = " ".join(m.value for m in at.markdown)
    assert "✓ Keine aktiven Alarme" in md and "Messrunde" in md and "Platz für ca." in md
    assert at.sidebar.radio(key="stop_scope").value == "Alle"
    assert not at.sidebar.multiselect  # Einzelauswahl erst auf Wunsch
    at.sidebar.radio(key="stop_scope").set_value("Auswahl").run()
    assert at.sidebar.multiselect(key="stop_pick").value == [s.id for s in cfg.stops]

    alerts.update_state(
        conn, [alerts.Finding(f"no_rt_stop:{stop.id}", "no_rt_stop", stop.name, "d")], now, 24
    )
    at = AppTest.from_file(APP, default_timeout=60).run()
    md = " ".join(m.value for m in at.markdown)
    assert "⚠ 1 aktiver Alarm" in md and 'class="hex-alarm"' in md


def test_stop_table_shows_mean_duration(conn: sqlite3.Connection) -> None:
    for name, hid in (("A-Halt", "1"), ("B-Halt", "2")):
        e = stops.add_stop(conn, name, NOW)
        stops.set_hafas_id(conn, e.rowid, hid, NOW)
    _run(conn, "1", NOW - timedelta(minutes=20), 12.0)
    _run(conn, "1", NOW - timedelta(minutes=10), 17.0)
    rows = dashboard.stop_lights(conn, stops.list_stops(conn), TZ, NOW)
    assert [r["Ø Dauer"] for r in rows] == ["14,5 s", "–"]


def test_dark_theme_follows_server_setting_first(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fest eingestelltes Design des Servers (theme.base) geht vor der Browser-Einstellung."""
    monkeypatch.setattr("streamlit.get_option", lambda _name: "dark")
    assert dashboard._dark()
    monkeypatch.setattr("streamlit.get_option", lambda _name: "light")
    assert not dashboard._dark()
    monkeypatch.setattr("streamlit.get_option", lambda _name: None)  # nicht gesetzt: Browser
    assert not dashboard._dark()  # ohne Browser (Test) hell


def test_heatmap_chart_uses_mode_colours() -> None:
    rows = [
        {
            "Zeile": "A",
            "Stunde": "2026-12-16T15:00:00",
            "Quote %": 50.0,
            "Fahrten": 9,
            "mit Echtzeit": 4,
            "wenig": False,
        }
    ]
    dark = str(dashboard.heatmap_chart(rows, 0.8, dark=True, days=1).to_dict())
    light = str(dashboard.heatmap_chart(rows, 0.8, dark=False, days=1).to_dict())
    assert "#383838" in dark and "#383838" not in light and "#efefef" in light


def test_kpi_tiles_wrap_and_format() -> None:
    """Kennzahlen als Block, der nach Breite umbricht (2×2 oder untereinander) – nichts wird abgeschnitten."""
    html = dashboard.kpi_tiles(metrics.QuoteRow("gesamt", trips=60354, with_rt=53342, cancelled=615))
    assert "auto-fit" in html and "minmax(" in html
    assert "89,3 %" in html and "59.739" in html and "6.397" in html and "615" in html
    assert (
        html.index("Echtzeitquote")
        < html.index("Fahrten")
        < html.index("ohne Echtzeit")
        < html.index("Ausfälle")
    )
    assert "\n\n" not in html
    assert "–" in dashboard.kpi_tiles(metrics.QuoteRow("gesamt", 0, 0, 0))  # keine Fahrten


def test_setup_hint_is_escaped_and_explains_fix() -> None:
    entries = [stops.StopEntry(1, "Halt <b>x</b>", None, True, 'Kein Vorschlag "x" <i>')]
    html = dashboard.setup_hint(entries)
    assert "<b>x</b>" not in html and "&lt;b&gt;x&lt;/b&gt;" in html and "&lt;i&gt;" in html
    assert "genau" in html and "Haltestellen" in html
    assert dashboard.setup_hint([]) == ""


def test_banner_marks_acknowledged_alarms(conn: sqlite3.Connection) -> None:
    _alarms(
        conn, ("collector:3", "collector", "C-Halt <x>", 20), ("no_rt_stop:1", "no_rt_stop", "A-Halt", 30)
    )
    assert alerts.acknowledge(conn, "collector:3", NOW - timedelta(minutes=5))
    html = dashboard.alarm_banner(alerts.active_alerts(conn), NOW)
    body = html.split("</style>")[-1]
    assert "2 aktive Alarme" in body and "1 quittiert" in body and "quittiert " in body
    assert 'class="alarm-block"' in body and "alarm-acked" not in body
    assert alerts.acknowledge(conn, "no_rt_stop:1", NOW)
    assert "alarm-acked" in dashboard.alarm_banner(alerts.active_alerts(conn), NOW).split("</style>")[-1]


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_overview_acknowledge_and_end_buttons(cfg: Config, conn: sqlite3.Connection) -> None:
    now = datetime.now(TZ)
    stop = cfg.stops[0]
    _run(conn, stop.id, now - timedelta(minutes=5), 12.0)
    key = f"no_rt_stop:{stop.id}"
    alerts.update_state(conn, [alerts.Finding(key, "no_rt_stop", "Halt 'x' 50%_;", "d")], now, 24)
    at = AppTest.from_file(APP, default_timeout=60).run()
    assert not at.exception, at.exception
    assert at.expander[0].label == "Alarme quittieren oder beenden"
    assert "Halt 'x' 50%\\_;" in " ".join(m.value for m in at.markdown)  # Name wörtlich, nicht kursiv
    at.button(key=f"ack_{key}").click().run()
    assert not at.exception, at.exception
    assert any("quittiert" in s.value for s in at.success)
    [row] = alerts.active_alerts(conn)
    assert row["ack_ts"] is not None
    assert at.button(key=f"ack_{key}").disabled
    assert "(1 quittiert)" in " ".join(m.value for m in at.markdown)
    at.button(key=f"end_{key}").click().run()
    assert any("beendet" in s.value for s in at.success)
    assert alerts.active_alerts(conn) == []
    assert "✓ Keine aktiven Alarme" in " ".join(m.value for m in at.markdown)


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_acknowledge_stores_real_time(
    cfg: Config, conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Die Seite rechnet mit einem bis zu 10 min alten Stand; Schreibaktionen brauchen die echte Uhrzeit
    (sonst „quittiert“ vor Beginn des Alarms)."""
    from rmv_monitor import cache

    monkeypatch.setattr(cache, "stand", lambda now: now - timedelta(minutes=9))
    now = datetime.now(TZ).replace(microsecond=0)
    key = f"no_rt_stop:{cfg.stops[0].id}"
    alerts.update_state(conn, [alerts.Finding(key, "no_rt_stop", "Halt", "d")], now, 24)
    at = AppTest.from_file(APP, default_timeout=60).run()
    at.button(key=f"ack_{key}").click().run()
    assert not at.exception, at.exception
    [row] = alerts.active_alerts(conn)
    assert db.from_db_ts(row["ack_ts"]) >= db.from_db_ts(row["first_ts"])


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_add_stop_stores_real_time(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    from rmv_monitor import cache

    monkeypatch.setattr(cache, "stand", lambda now: now - timedelta(minutes=9))
    before = datetime.now(TZ).replace(microsecond=0)
    at = AppTest.from_file(APP, default_timeout=60)
    at.query_params["seite"] = "haltestellen"
    at.run()
    at.text_input(key="new_stop_name").input("Neue Haltestelle")
    at.button(key="FormSubmitter:new_stop-Hinzufügen").click().run()
    assert not at.exception, at.exception
    created = conn.execute("SELECT created_ts FROM stops WHERE name = 'Neue Haltestelle'").fetchone()[0]
    assert db.from_db_ts(created) >= before


def _save_trips(conn: sqlite3.Connection, stop_id: str, planned: datetime, rt: bool, n: int) -> None:
    deps = [
        dep(
            planned + timedelta(minutes=i % 5),
            stop_id=stop_id,
            trip=f"{stop_id}-{planned:%d%H%M}-{i}",
            rt_delay=1 if rt else None,
        )
        for i in range(n)
    ]
    db.save_run(conn, RunResult(stop_id, planned - timedelta(minutes=10), True, "net", deps))


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_overview_default_last_24h_with_trend(cfg: Config, conn: sqlite3.Connection) -> None:
    """Standard: letzte 24 h rollierend; Trend gegen die 24 h davor (aus den Messdaten)."""
    now = datetime.now(TZ)
    sid = cfg.stops[0].id
    _save_trips(conn, sid, now - timedelta(hours=2), True, 60)  # in den letzten 24 h: 60 mit Echtzeit
    _save_trips(conn, sid, now - timedelta(hours=30), False, 60)  # 24–48 h davor: 0 mit Echtzeit
    _save_trips(conn, sid, now - timedelta(hours=60), False, 7)  # noch früher: zählt nirgends
    conn.commit()
    at = AppTest.from_file(APP, default_timeout=60).run()
    assert not at.exception, at.exception
    assert at.radio(key="period_mode").value == dashboard.PERIOD_24H
    text = " ".join(m.value for m in at.markdown)
    assert "letzte 24 h" in " ".join(s.value for s in at.subheader)
    assert "<span>Fahrten</span><b>60</b>" in text  # nur die letzten 24 h
    assert "▲ +100,0 Pkt." in text and "24 h davor" in text
    at.radio(key="period_mode").set_value(dashboard.PERIOD_DAYS).run()  # Tage wählen: wie bisher 7 Tage
    assert not at.exception, at.exception
    ops = next(d.value for d in at.dataframe if "Betreiber" in d.value.columns)
    assert int(ops["Fahrten"].sum()) == 127
