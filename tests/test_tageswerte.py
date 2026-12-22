"""Tageswerte (Tabelle daily_stats) und Trendpfeil: Verlauf bleibt, wenn alte Messdaten gelöscht werden.

Gegenproben: Summe der Tageswerte = Quote aus den Messungen, ausgeblendete Betreiber erst beim Lesen weg,
heute nie, Lücken werden nachgetragen, zu wenig Fahrten = kein Pfeil, Schreiben vor dem Löschen.
"""

import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from rmv_monitor import dashboard, db, metrics, operators, scheduler
from rmv_monitor.config import Config, Schedule
from rmv_monitor.db import RunResult
from tests.helpers import TZ, dep

NOW = datetime(2026, 12, 21, 3, 30, tzinfo=TZ)
TODAY = NOW.date()
OP_H = "Bus 'Ö' & Co; 100%_"  # ausgeblendet, gemeiner Name


def _run(conn: sqlite3.Connection, ts: datetime, stop_id: str, rt: list[int | None], op: str = "SWG") -> None:
    deps = [
        dep(
            ts + timedelta(minutes=5 + i),
            stop_id=stop_id,
            operator=op,
            rt_delay=r,
            trip=f"{stop_id}{ts}{op}{i}",
        )
        for i, r in enumerate(rt)
    ]
    db.save_run(conn, RunResult(stop_id, ts, True, "net", deps))


def _fill(conn: sqlite3.Connection) -> None:
    """Drei Tage vor heute, zwei Haltestellen, ein ausgeblendeter Betreiber; Messung kurz vor Mitternacht."""
    for back in (3, 2, 1):
        day = datetime.combine(TODAY - timedelta(days=back), datetime.min.time(), TZ)
        _run(conn, day + timedelta(hours=8), "1", [0, None, 2, None])
        _run(conn, day + timedelta(hours=23, minutes=50), "2", [0, 0, 0])  # Abfahrten erst nach 0 Uhr
        _run(conn, day + timedelta(hours=9), "1", [None, None], op=OP_H)
    _run(conn, NOW - timedelta(minutes=20), "1", [0])  # heute: kein Tageswert


def test_migration_to_schema_10(tmp_path: Path) -> None:
    path = tmp_path / "alt.sqlite"
    old = sqlite3.connect(path)
    for v in range(1, 10):
        old.executescript(db._MIGRATIONS[v])
    old.execute("PRAGMA user_version = 9")
    old.commit()
    old.close()
    with db.opened(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
        cols = [r[1] for r in conn.execute("PRAGMA table_info(daily_stats)")]
        assert cols == ["day", "stop_id", "operator", "trips", "with_rt", "cancelled"]


def test_days_to_summarize_fills_gaps_never_today(conn: sqlite3.Connection) -> None:
    assert metrics.days_to_summarize(conn, TODAY, TZ) == []  # leere Datenbank
    _fill(conn)
    days = metrics.days_to_summarize(conn, TODAY, TZ)
    assert days == [TODAY - timedelta(days=n) for n in (3, 2, 1)]
    metrics.summarize_day(conn, days[1], TZ, 60)
    assert metrics.days_to_summarize(conn, TODAY, TZ) == [days[0], days[2]]  # Lücke bleibt offen


def test_daily_sum_matches_measurements(conn: sqlite3.Connection) -> None:
    _fill(conn)
    for d in metrics.days_to_summarize(conn, TODAY, TZ):
        assert metrics.summarize_day(conn, d, TZ, 60) == 3  # (1,SWG), (2,SWG), (1,OP_H)
    first, last = TODAY - timedelta(days=3), TODAY - timedelta(days=1)
    start, _ = metrics.day_window(first, TZ)
    _, end = metrics.day_window(last, TZ)
    for ops in (metrics.OpFilter(), metrics.OpFilter(exclude=frozenset({OP_H}))):
        direct = metrics.overall(metrics.trip_states(conn, start, end, 60, ops))
        rows = metrics.daily_quotes(conn, first, last, ops)
        assert [d for d, _q in rows] == [first, first + timedelta(days=1), last]
        summed = (sum(q.trips for _d, q in rows), sum(q.with_rt for _d, q in rows))
        assert summed == (direct.trips, direct.with_rt)
    assert summed == (21, 15)  # je Tag 4 + 3 Fahrten, davon 2 + 3 mit Echtzeit


def test_hidden_operator_filtered_when_reading(conn: sqlite3.Connection) -> None:
    _fill(conn)
    day = TODAY - timedelta(days=1)
    metrics.summarize_day(conn, day, TZ, 60)
    assert metrics.daily_quotes(conn, day, day, metrics.OpFilter())[0][1].trips == 9
    operators.hide(conn, OP_H, "", NOW)  # nachträglich ausgeblendet: wirkt sofort, ohne Neuberechnung
    assert metrics.daily_quotes(conn, day, day)[0][1].trips == 7
    only_2 = metrics.daily_quotes(conn, day, day, metrics.OpFilter(), stop_ids=["2"])
    assert only_2[0][1].trips == 3 and only_2[0][1].quote == 1.0
    assert metrics.daily_quotes(conn, day, day, stop_ids=[]) == []


def test_summarize_day_is_repeatable(conn: sqlite3.Connection) -> None:
    _fill(conn)
    day = TODAY - timedelta(days=2)
    metrics.summarize_day(conn, day, TZ, 60)
    metrics.summarize_day(conn, day, TZ, 60)
    assert conn.execute("SELECT COUNT(*) FROM daily_stats").fetchone()[0] == 3


def _daily(conn: sqlite3.Connection, day: date, trips: int, with_rt: int) -> None:
    with conn:
        conn.execute(
            "INSERT INTO daily_stats VALUES (?, '1', 'SWG', ?, ?, 0)", (day.isoformat(), trips, with_rt)
        )


def test_trend_against_same_length_before(conn: sqlite3.Connection) -> None:
    start, end = date(2026, 12, 14), date(2026, 12, 20)
    for i in range(7):
        _daily(conn, date(2026, 12, 7) + timedelta(days=i), 100, 80)  # vorher 80 %
    _daily(conn, date(2026, 12, 6), 1000, 0)  # außerhalb, zählt nicht
    tr = metrics.trend(metrics.QuoteRow("g", 1000, 850, 0), conn, start, end, metrics.OpFilter())
    assert tr is not None
    assert (tr.first, tr.last) == (date(2026, 12, 7), date(2026, 12, 13))
    assert tr.previous.eligible == 700 and tr.delta_pp == 5.0
    one_day = metrics.trend(metrics.QuoteRow("g", 100, 70, 0), conn, end, end, metrics.OpFilter())
    assert one_day is None  # 19.12. hat keine Tageswerte
    assert (
        metrics.trend(metrics.QuoteRow("g", 100, 70, 0), conn, date(2026, 12, 8), date(2026, 12, 8))
        is not None
    )


def test_trend_needs_enough_trips(conn: sqlite3.Connection) -> None:
    day = date(2026, 12, 19)
    _daily(conn, day, metrics.MIN_TREND_TRIPS - 1, 10)
    current = metrics.QuoteRow("g", 100, 50, 0)
    assert metrics.trend(current, conn, date(2026, 12, 20), date(2026, 12, 20)) is None
    with conn:
        conn.execute("UPDATE daily_stats SET trips = ?", (metrics.MIN_TREND_TRIPS,))
    assert metrics.trend(current, conn, date(2026, 12, 20), date(2026, 12, 20)) is not None
    assert metrics.trend(metrics.QuoteRow("g", 0, 0, 0), conn, date(2026, 12, 20), date(2026, 12, 20)) is None


@pytest.mark.parametrize(
    ("delta", "arrow", "text", "cls"),
    [
        (1.2, "▲", "+1,2", "up"),
        (-3.0, "▼", "−3,0", "down"),
        (0.4, "→", "+0,4", "flat"),
        (-0.4, "→", "−0,4", "flat"),
    ],
)
def test_trend_text(delta: float, arrow: str, text: str, cls: str) -> None:
    tr = metrics.Trend(metrics.QuoteRow("v", 1200, 900, 0), date(2026, 12, 8), date(2026, 12, 14), delta)
    html = dashboard.trend_text(tr)
    assert f"{arrow} {text} Pkt. ggü. 08.12.–14.12." in html
    assert f"trend-{cls}" in html and "1.200 Fahrten" in html
    assert dashboard.trend_text(None) == ""
    assert html in dashboard.kpi_tiles(metrics.QuoteRow("g", 10, 5, 0), tr)
    assert html in dashboard.kpi_mobile(metrics.QuoteRow("g", 10, 5, 0), 0, TODAY, TODAY, tr)


def test_scheduler_summarizes_before_purge(tmp_path: Path, cfg: Config) -> None:
    path = tmp_path / "m.sqlite"
    assert scheduler.summarize_days(cfg, path, NOW) == 0  # keine Datei: nichts anlegen
    assert not path.exists()
    with db.opened(path) as conn:
        _run(conn, NOW - timedelta(days=40), "1", [0, None])
        _fill(conn)
    assert scheduler.summarize_days(cfg, path, NOW) == 40  # erster Lauf trägt alle Tage nach
    assert scheduler.summarize_days(cfg, path, NOW) == 0
    scheduler.purge_old_data(Schedule(keep_days=30), path, NOW)
    with db.opened(path) as conn:
        old = TODAY - timedelta(days=40)
        assert metrics.daily_quotes(conn, old, old)[0][1].trips == 2  # Verlauf bleibt nach dem Löschen
        empty = TODAY - timedelta(days=20)  # Tag ohne Messung: gemerkt, aber nicht im Verlauf
        assert metrics.daily_quotes(conn, empty, empty, metrics.OpFilter()) == []
        limit = db.to_db_ts(NOW - timedelta(days=30))
        assert conn.execute("SELECT COUNT(*) FROM runs WHERE run_ts < ?", (limit,)).fetchone()[0] == 0


def test_history_rows_newest_first() -> None:
    rows = dashboard.history_rows(
        [
            (date(2026, 12, 19), metrics.QuoteRow("a", 10, 5, 2)),
            (date(2026, 12, 20), metrics.QuoteRow("b", 0, 0, 0)),
        ]
    )
    assert rows[0] == {
        "Tag": "20.12.2026",
        "Echtzeitquote %": None,
        "Fahrten": 0,
        "ohne Echtzeit": 0,
        "Ausfälle": 0,
    }
    assert rows[1]["Echtzeitquote %"] == 62.5 and rows[1]["ohne Echtzeit"] == 3


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_overview_with_history_and_trend(cfg: Config, conn: sqlite3.Connection) -> None:
    from tests.test_dashboard import _app

    now = datetime.now(TZ)
    sid = cfg.stops[0].id
    _run(conn, now - timedelta(minutes=30), sid, [0, 0, None])
    for back in range(1, 15):
        d = (now - timedelta(days=back)).date()
        with conn:
            conn.execute("INSERT INTO daily_stats VALUES (?, ?, 'SWG', 100, 50, 1)", (d.isoformat(), sid))
    at = _app()
    at.radio(key="period_mode").set_value(dashboard.PERIOD_DAYS).run()  # Trend aus den Tageswerten
    assert not at.exception, at.exception
    assert "Verlauf" in [t.label for t in at.tabs]
    assert at.get("arrow_vega_lite_chart") or at.get("vega_lite_chart")
    page = " ".join(m.value for m in at.markdown)
    assert "trend-up" in page and "Pkt. ggü." in page  # 66,7 % gegen 50,5 % am Vortag
    tiles = [
        m.value for m in at.markdown if "kpi-mobile" not in m.value and 'class="trend trend-up"' in m.value
    ]
    assert tiles, "Trend fehlt in den Kennzahl-Kacheln (PC)"


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_overview_without_history(cfg: Config, conn: sqlite3.Connection) -> None:
    from tests.test_dashboard import _app

    _run(conn, datetime.now(TZ) - timedelta(minutes=30), cfg.stops[0].id, [0])
    at = _app()
    assert not at.exception, at.exception
    assert any("Noch keine Tageswerte" in i.value for i in at.info)
    assert "Pkt. ggü." not in " ".join(m.value for m in at.markdown)


def test_hidden_before_summary_still_stored(conn: sqlite3.Connection) -> None:
    """Tageswerte enthalten alle Betreiber, auch bereits ausgeblendete (Einblenden wirkt dann rückwirkend)."""
    _fill(conn)
    operators.hide(conn, OP_H, "", NOW)
    day = TODAY - timedelta(days=1)
    metrics.summarize_day(conn, day, TZ, 60)
    assert metrics.daily_quotes(conn, day, day, metrics.OpFilter())[0][1].trips == 9
    assert metrics.daily_quotes(conn, day, day)[0][1].trips == 7


def test_nightly_summarizes_then_purges(
    tmp_path: Path, cfg: Config, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    calls: list[str] = []

    def summarize(*_a: object) -> int:
        calls.append("tage")
        return 0

    def purge(*_a: object) -> tuple[int, int]:
        calls.append("löschen")
        return 0, 0

    monkeypatch.setattr(scheduler, "summarize_days", summarize)
    monkeypatch.setattr(scheduler, "purge_old_data", purge)
    scheduler.nightly(cfg, tmp_path / "m.sqlite", NOW)
    assert calls == ["tage", "löschen"]

    def broken(*_a: object) -> int:
        raise sqlite3.OperationalError("database is locked")

    calls.clear()
    monkeypatch.setattr(scheduler, "summarize_days", broken)
    scheduler.nightly(cfg, tmp_path / "m.sqlite", NOW)
    assert calls == ["löschen"]  # Fehler bei den Tageswerten verhindert das Löschen nicht
    assert "Tageswerte nicht gespeichert" in caplog.text


def test_run_forever_calls_nightly() -> None:
    import inspect

    assert "nightly(cfg, config.db_path(), now)" in inspect.getsource(scheduler.run_forever)


def _state(i: int, rt: bool) -> metrics.TripState:
    planned = datetime(2026, 12, 21, 9, 0, tzinfo=TZ) + timedelta(minutes=i)
    return metrics.TripState(
        f"t{i}", "Ort", planned, "1", "L1", "Ziel", "SWG", rt, False, 0 if rt else None, "net"
    )


def test_trend_rolling_against_24h_before() -> None:
    """Gegenrechnung: gleiche Regel wie der Tages-Trend (ab 50 Fahrten vorher), Daten aus den Messungen."""
    since = datetime(2026, 12, 22, 8, 0, tzinfo=TZ)
    current = metrics.QuoteRow("Gesamt", 100, 90, 0)
    prev = [_state(i, rt=i < 40) for i in range(80)]  # 40 von 80 mit Echtzeit
    tr = metrics.trend_rolling(current, prev, since, 24)
    assert tr is not None and tr.delta_pp == 40.0 and tr.label == "24 h davor"
    assert tr.previous == metrics.overall(prev) and (tr.first, tr.last) == (
        date(2026, 12, 21),
        date(2026, 12, 22),
    )
    assert metrics.trend_rolling(current, prev[:49], since, 24) is None  # zu wenige Fahrten vorher
    assert metrics.trend_rolling(metrics.QuoteRow("Gesamt", 0, 0, 0), prev, since, 24) is None
    assert "ggü. 24 h davor" in dashboard.trend_text(tr)
