"""Verlauf je Betreiber, ITCS und Linie (Tabelle daily_line_stats, metrics.history*).

Gegenrechnungen: Linienwerte = Tageswerte je Betreiber, Verlauf je Tag = Quote aus den Messungen,
ITCS = Summe seiner Betreiber, Woche/Monat = Summe der Tage. Daten über den Jahreswechsel (Woche und Monat
wechseln), gemeine Namen, ausgeblendeter Betreiber, fester Zufallsstartwert.
"""

import random
import re
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from rmv_monitor import db, metrics, operators
from rmv_monitor.db import RunResult
from tests.helpers import TZ, dep, go
from tests.test_dashboard import APP

HORIZON = 30
DAYS = [date(2026, 12, 27) + timedelta(days=i) for i in range(8)]  # So 27.12. bis So 03.01.
NOW = datetime(2027, 1, 4, 3, 30, tzinfo=TZ)
OP_A = "Stadtwerke 'Ö' 50%_;"
OP_B = 'Bus "Süd" & Co'
OP_C = "Ohne ITCS GmbH"
OP_M = "Zwei Systeme AG"
OP_H = "Ausgeblendet KG"
LINES = {OP_A: ["1", "X 7"], OP_B: ["Bus 30"], OP_C: ["N1", "Ü 2"], OP_M: ["RE 4"], OP_H: ["99"]}
STOPS = ["1001", "1002"]


def _fill(conn: sqlite3.Connection, seed: int = 7) -> None:
    rnd = random.Random(seed)
    n = 0
    for day in DAYS:
        for hour in (6, 9, 13, 17, 21):
            for stop in STOPS:
                ts = datetime(day.year, day.month, day.day, hour, rnd.choice((0, 10, 20)), tzinfo=TZ)
                deps = []
                for op, lines in LINES.items():
                    for line in lines:
                        for _ in range(rnd.randint(0, 3)):
                            n += 1
                            delay = rnd.choice((None, 0, 0, 1, 4))
                            deps.append(
                                dep(
                                    ts + timedelta(minutes=rnd.randint(1, 25)),
                                    line=line,
                                    operator=op,
                                    rt_delay=delay,
                                    cancelled=rnd.random() < 0.05,
                                    trip=f"t{n}",
                                    stop_id=stop,
                                )
                            )
                db.save_run(conn, RunResult(stop, ts, True, "net", deps))
    for day in DAYS:
        metrics.summarize_day(conn, day, TZ, HORIZON)


def _itcs(conn: sqlite3.Connection) -> None:
    A = operators.Assignment
    operators.replace_assignments(
        conn,
        [
            A("RBL Nord", True, OP_A),
            A("RBL Süd", False, OP_B),
            A("RBL Nord", True, OP_M),
            A("RBL Süd", False, OP_M),
        ],
        NOW,
    )
    operators.hide(conn, OP_H, "Test", NOW)


@pytest.fixture
def filled(conn: sqlite3.Connection) -> sqlite3.Connection:
    _fill(conn)
    _itcs(conn)
    return conn


def _tuple(q: metrics.QuoteRow) -> tuple[int, int, int]:
    return (q.trips, q.with_rt, q.cancelled)


def test_migration_13_to_14(tmp_path: Path) -> None:
    path = tmp_path / "alt.sqlite"
    old = sqlite3.connect(path)
    for v in range(1, 14):
        old.executescript(db._MIGRATIONS[v])
    old.execute("PRAGMA user_version = 13")
    old.commit()
    old.close()
    with db.opened(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION >= 14
        cols = [r[1] for r in conn.execute("PRAGMA table_info(daily_line_stats)")]
        assert cols == ["day", "stop_id", "operator", "line", "trips", "with_rt", "cancelled", "rt_exact"]


def test_lines_add_up_to_operator_values(filled: sqlite3.Connection) -> None:
    ops = list(filled.execute("SELECT * FROM daily_stats ORDER BY day, stop_id, operator"))
    sums = list(
        filled.execute(
            "SELECT day, stop_id, operator, SUM(trips), SUM(with_rt), SUM(cancelled) FROM daily_line_stats "
            "GROUP BY day, stop_id, operator ORDER BY day, stop_id, operator"
        )
    )
    assert len(ops) > 50
    assert [tuple(r) for r in ops] == [tuple(r) for r in sums]


def test_rt_exact_counts_only_unchanged_forecasts(conn: sqlite3.Connection) -> None:
    ts = datetime(2026, 12, 28, 8, 0, tzinfo=TZ)
    deps = [
        dep(ts + timedelta(minutes=5), rt_delay=0, trip="a"),  # Prognose = Soll
        dep(ts + timedelta(minutes=6), rt_delay=3, trip="b"),  # echte Abweichung
        dep(ts + timedelta(minutes=7), rt_delay=None, trip="c"),  # ohne Echtzeit
        dep(ts + timedelta(minutes=8), rt_delay=0, cancelled=True, trip="d"),  # Ausfall zählt nicht
    ]
    db.save_run(conn, RunResult("1", ts, True, "net", deps))
    metrics.summarize_day(conn, ts.date(), TZ, HORIZON)
    row = conn.execute("SELECT trips, with_rt, cancelled, rt_exact FROM daily_line_stats").fetchone()
    assert tuple(row) == (4, 2, 1, 1)


def test_daily_history_equals_quotes_from_measurements(filled: sqlite3.Connection) -> None:
    ops = metrics.default_filter(filled)
    key = metrics.group_key(operators.load_view(filled), "operator")
    hist = metrics.history(filled, DAYS[0], DAYS[-1], "day", key)
    for day in DAYS:
        states = metrics.trip_states(filled, *metrics.day_window(day, TZ), HORIZON, ops)
        expected = {q.key: _tuple(q) for q in metrics.quote_by(states, "operator")}
        got = {h.row.key: _tuple(h.row) for h in hist if h.period == day}
        assert got == expected and got
    assert OP_H not in {h.row.key for h in hist}  # ausgeblendet


def test_history_total_equals_daily_quotes(filled: sqlite3.Connection) -> None:
    key = metrics.group_key(operators.load_view(filled), "itcs")
    hist = metrics.history(filled, DAYS[0], DAYS[-1], "day", key)
    for day, q in metrics.daily_quotes(filled, DAYS[0], DAYS[-1]):
        rows = [h.row for h in hist if h.period == day]
        assert (
            sum(r.trips for r in rows),
            sum(r.with_rt for r in rows),
            sum(r.cancelled for r in rows),
        ) == _tuple(q)


def test_itcs_is_sum_of_its_operators(filled: sqlite3.Connection) -> None:
    view = operators.load_view(filled)
    by_op = metrics.history(filled, DAYS[0], DAYS[-1], "month", metrics.group_key(view, "operator"))
    by_itcs = metrics.history(filled, DAYS[0], DAYS[-1], "month", metrics.group_key(view, "itcs"))
    groups = {"RBL Nord": [OP_A], "RBL Süd": [OP_B], operators.MULTI: [OP_M], operators.UNASSIGNED: [OP_C]}
    assert {h.row.key for h in by_itcs} == set(groups)
    for h in by_itcs:
        parts = [o.row for o in by_op if o.period == h.period and o.row.key in groups[h.row.key]]
        assert sum(p.trips for p in parts) == h.row.trips
        assert sum(p.with_rt for p in parts) == h.row.with_rt


def test_itcs_assignment_applies_retroactively(filled: sqlite3.Connection) -> None:
    operators.replace_assignments(filled, [operators.Assignment("Neu", False, OP_C)], NOW)
    key = metrics.group_key(operators.load_view(filled), "itcs")
    keys = {h.row.key for h in metrics.history(filled, DAYS[0], DAYS[0], "day", key)}
    assert "Neu" in keys and "RBL Nord" not in keys  # alte Tage nach der neuen Zuordnung


@pytest.mark.parametrize(
    ("step", "periods"),
    [
        ("day", DAYS),
        ("week", [date(2026, 12, 21), date(2026, 12, 28)]),  # So 27.12. gehört zur Woche ab 21.12.
        ("month", [date(2026, 12, 1), date(2027, 1, 1)]),
    ],
)
def test_periods_sum_the_days(filled: sqlite3.Connection, step: str, periods: list[date]) -> None:
    key = metrics.group_key(operators.load_view(filled), "operator")
    days = metrics.history(filled, DAYS[0], DAYS[-1], "day", key)
    hist = metrics.history(filled, DAYS[0], DAYS[-1], step, key)
    assert sorted({h.period for h in hist}) == periods
    for h in hist:
        part = [
            d.row for d in days if d.row.key == h.row.key and metrics.period_start(d.period, step) == h.period
        ]
        assert (sum(p.trips for p in part), sum(p.with_rt for p in part)) == (h.row.trips, h.row.with_rt)


def test_period_start_bounds() -> None:
    assert metrics.period_start(date(2027, 1, 3), "week") == date(2026, 12, 28)  # Sonntag → Montag davor
    assert metrics.period_start(date(2026, 12, 28), "week") == date(2026, 12, 28)
    assert metrics.period_start(date(2026, 12, 31), "month") == date(2026, 12, 1)
    with pytest.raises(ValueError):
        metrics.period_start(date(2026, 12, 31), "jahr")


def test_hidden_operator_only_with_filter(filled: sqlite3.Connection) -> None:
    key = metrics.group_key(operators.load_view(filled), "operator")
    keys = {h.row.key for h in metrics.history(filled, DAYS[0], DAYS[-1], "month", key, metrics.OpFilter())}
    assert OP_H in keys


def test_lines_of_selected_group(filled: sqlite3.Connection) -> None:
    view = operators.load_view(filled)
    group = metrics.history(filled, DAYS[0], DAYS[-1], "month", metrics.group_key(view, "itcs"))
    lines = metrics.history(filled, DAYS[0], DAYS[-1], "month", metrics.line_key(view, "itcs", "RBL Nord"))
    assert {h.row.key for h in lines} == {f"1 · {OP_A}", f"X 7 · {OP_A}"}
    nord = sum(h.row.trips for h in group if h.row.key == "RBL Nord")
    assert sum(h.row.trips for h in lines) == nord


def test_summary_change_and_order(filled: sqlite3.Connection) -> None:
    key = metrics.group_key(operators.load_view(filled), "operator")
    rows = metrics.history(filled, DAYS[0], DAYS[-1], "day", key)
    summary = metrics.history_summary(rows)
    quotes = [s.total.quote for s in summary]
    assert quotes == sorted(quotes, key=lambda q: 2.0 if q is None else q)  # schlechteste zuerst
    for s in summary:
        own = [h for h in rows if h.row.key == s.total.key]
        assert s.total.trips == sum(h.row.trips for h in own) and s.periods == len(own)
        assert s.last == own[-1]
        prev = own[-2].row
        if prev.eligible < metrics.MIN_TREND_TRIPS:
            assert s.change is None  # zu wenige Fahrten für einen Vergleich
        else:
            assert s.change == round((own[-1].row.quote - prev.quote) * 100, 1)  # type: ignore[operator]


def test_summary_change_with_enough_trips() -> None:
    a = metrics.HistoryRow(date(2027, 1, 1), metrics.QuoteRow("x", 100, 50, 0), 5)
    b = metrics.HistoryRow(date(2027, 1, 2), metrics.QuoteRow("x", 100, 80, 0), 8)
    (s,) = metrics.history_summary([b, a])
    assert s.change == 30.0 and s.last == b and s.rt_exact == 13
    assert s.exact_share == pytest.approx(13 / 130)


def test_top_groups_keep_totals(filled: sqlite3.Connection) -> None:
    key = metrics.group_key(operators.load_view(filled), "operator")
    rows = metrics.history(filled, DAYS[0], DAYS[-1], "day", key)
    top = metrics.history_top(rows, 2)
    assert len({h.row.key for h in top}) == 3 and metrics.HISTORY_OTHER in {h.row.key for h in top}
    for day in DAYS:
        assert sum(h.row.trips for h in rows if h.period == day) == sum(
            h.row.trips for h in top if h.period == day
        )
    assert metrics.history_top(rows, 10) == rows  # alle passen: keine „Sonstige“


def test_empty_database(conn: sqlite3.Connection) -> None:
    assert metrics.history_days(conn) is None
    key = metrics.group_key(operators.OperatorView(), "operator")
    assert metrics.history(conn, DAYS[0], DAYS[-1], "day", key) == []
    assert metrics.history_summary([]) == []


def test_day_without_trips_is_marked_in_both_tables(conn: sqlite3.Connection) -> None:
    ts = datetime(2026, 12, 28, 8, 0, tzinfo=TZ)
    db.save_run(conn, RunResult("1", ts, True, "net", []))
    metrics.summarize_day(conn, ts.date(), TZ, HORIZON)
    assert metrics.days_to_summarize(conn, date(2026, 12, 29), TZ) == []
    assert metrics.history_days(conn) is None  # Merkzeile zählt nicht


def test_backfill_after_update(filled: sqlite3.Connection) -> None:
    """Nach dem Update auf Schema 14 fehlen die Linienwerte: die Tage werden nachgetragen."""
    with filled:
        filled.execute("DELETE FROM daily_line_stats WHERE day >= ?", (DAYS[5].isoformat(),))
    todo = metrics.days_to_summarize(filled, NOW.date(), TZ)
    assert todo == DAYS[5:]
    before = list(filled.execute("SELECT * FROM daily_stats ORDER BY 1, 2, 3"))
    for day in todo:
        metrics.summarize_day(filled, day, TZ, HORIZON)
    assert list(filled.execute("SELECT * FROM daily_stats ORDER BY 1, 2, 3")) == before  # unverändert
    assert metrics.days_to_summarize(filled, NOW.date(), TZ) == []


# --- Seite „Verlauf“ (AppTest) ---


def _page(conn: sqlite3.Connection) -> AppTest:
    at = AppTest.from_file(APP, default_timeout=60).run()
    go(at, "Verlauf")
    assert not at.exception, at.exception
    return at


def test_page_without_values(conn: sqlite3.Connection) -> None:
    at = _page(conn)
    assert at.query_params["seite"] in (["verlauf"], "verlauf")
    assert any("Noch keine Tageswerte je Linie" in i.value for i in at.info)


def test_page_operator_itcs_week_and_lines(filled: sqlite3.Connection) -> None:
    at = _page(filled)
    assert not at.error
    names = [str(n) for n in at.dataframe[0].value.iloc[:, 0]]
    assert sorted(names) == sorted([OP_A, OP_B, OP_C, OP_M])  # ausgeblendeter fehlt
    total = sum(int(v) for v in at.dataframe[0].value["Fahrten"])
    expected = sum(q.eligible for _d, q in metrics.daily_quotes(filled, DAYS[0], DAYS[-1]))
    assert total == expected  # gegengerechnet mit den Tageswerten der Übersicht
    head = next(c.value for c in at.caption if "gesamt" in c.value)
    assert re.search(r"gesamt \d+,\d % Echtzeit bei [\d.]+ Fahrten", head), head  # deutsches Zahlenformat
    at.radio(key="hist_group").set_value("ITCS").run()
    at.radio(key="hist_step").set_value("Woche").run()
    assert not at.exception, at.exception
    names = sorted(str(n) for n in at.dataframe[0].value.iloc[:, 0])
    assert names == sorted(["RBL Nord", "RBL Süd", operators.MULTI, operators.UNASSIGNED])
    assert any("ITCS nach aktueller Zuordnung" in c.value for c in at.caption)
    pivot = at.dataframe[1].value
    assert list(pivot.columns)[1:] == ["KW 53/2026", "KW 52/2026"]
    at.selectbox(key="hist_pick").set_value("RBL Nord").run()
    lines = sorted(str(n) for n in at.dataframe[2].value.iloc[:, 0])
    assert lines == [f"1 · {OP_A}", f"X 7 · {OP_A}"]


def test_page_csv_is_excel_safe(filled: sqlite3.Connection) -> None:
    import csv
    import io

    from rmv_monitor import coverage_page, history_page

    key = metrics.group_key(operators.load_view(filled), "operator")
    rows = metrics.history(filled, DAYS[0], DAYS[-1], "month", key)
    rows.append(metrics.HistoryRow(date(2027, 1, 1), metrics.QuoteRow("=HYPERLINK(1)", 10, 5, 0), 1))
    text = coverage_page.csv_bytes(history_page.csv_rows(rows, "Betreiber", "month")).decode("utf-8-sig")
    table = list(csv.DictReader(io.StringIO(text), delimiter=";"))
    assert list(table[0])[:4] == ["Periode", "ab", "Betreiber", "Fahrten"]
    got = {(r["Periode"], r["Betreiber"]) for r in table}
    assert ("12/2026", OP_B) in got and ("01/2027", OP_A) in got  # Sonderzeichen unverändert
    assert ("01/2027", "'=HYPERLINK(1)") in got  # keine Formel in Excel
    assert {r["Echtzeitquote %"] for r in table if r["Betreiber"] == "'=HYPERLINK(1)"} == {"50,0"}
