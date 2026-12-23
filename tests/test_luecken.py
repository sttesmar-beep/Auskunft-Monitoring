"""Bekannt ohne Echtzeit (gaps.py), genauerer Alarmtext „Keine Echtzeit an Haltestelle“, „Echtzeit neu da“."""

import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from rmv_monitor import alerts, coverage_page, db, gaps, metrics
from rmv_monitor.config import Config, Stop
from rmv_monitor.db import RunResult
from tests.helpers import TZ, dep

T0 = datetime(2026, 12, 16, 10, 0, tzinfo=TZ)
A, B = "A1", "B2"
SPECIAL_OP = "Fa. Müller & Söhne 'Bus' 50%_;"


def setup(cfg: Config) -> Config:
    cfg = replace(cfg, stops=(Stop(A, "Ä-Halt"), Stop(B, "B-Halt")))
    return replace(
        cfg,
        alerts=replace(
            cfg.alerts, always_on_time_days=0, never_rt_min_trips=10_000, low_quote_min_trips=10_000
        ),
    )


def run(
    conn: sqlite3.Connection, stop: str, ts: datetime, lines: list[tuple[str, str, bool]], tag: str = ""
) -> None:
    """Eine Messung: je (Linie, Betreiber, mit Prognose) eine Fahrt."""
    deps = [
        dep(
            ts + timedelta(minutes=5),
            line=line,
            operator=op,
            stop_id=stop,
            trip=f"{stop}-{line}-{op}-{ts:%d%H%M}{tag}-{i}",
            rt_delay=0 if rt else None,
            from_stop=f"Halt {stop}",
        )
        for i, (line, op, rt) in enumerate(lines)
    ]
    db.save_run(conn, RunResult(stop, ts, True, "net", deps))


def rounds(
    conn: sqlite3.Connection,
    n: int,
    start: datetime,
    a_lines: list[tuple[str, str, bool]],
    b_lines: list[tuple[str, str, bool]],
) -> datetime:
    ts = start
    for i in range(n):
        ts = start + timedelta(minutes=10 * i)
        run(conn, A, ts, a_lines)
        if b_lines:
            run(conn, B, ts, b_lines)
    return ts


def found(conn: sqlite3.Connection, cfg: Config, now: datetime) -> dict[str, alerts.Finding]:
    return {f.key: f for f in alerts.evaluate(conn, cfg, now)}


# --- Punkt 1: Alarmtext ---


def test_no_rt_stop_names_never_and_elsewhere_lines(conn: sqlite3.Connection, cfg: Config) -> None:
    cfg = setup(cfg)
    a_lines = [("Bus 24", SPECIAL_OP, False), ("Bus 31", SPECIAL_OP, False), ("Bus 30", "Lust", False)]
    b_lines = [("Bus 30", "Lust", True), ("Bus 30", "Lust", False), ("Bus 9", "Lust", True)]
    last = rounds(conn, 4, T0, a_lines, b_lines)
    f = found(conn, cfg, last)[f"no_rt_stop:{A}"]
    assert "seit 16.12. 10:00" in f.detail and "4 Messungen" in f.detail  # bisheriger Text bleibt vorn
    assert f"nirgends mit Echtzeit: Bus 24 · {SPECIAL_OP}, Bus 31 · {SPECIAL_OP}" in f.detail
    assert "anderswo mit Echtzeit: Bus 30 · Lust 50 %" in f.detail
    assert alerts.KNOWN_HINT not in f.detail  # gemischt: nicht nur fehlende Anbindung
    assert "Bus 9" not in f.detail  # fährt nicht an A


def test_no_rt_stop_only_never_lines_suggests_known_gap(conn: sqlite3.Connection, cfg: Config) -> None:
    cfg = setup(cfg)
    lines = [(f"Bus {n}", "Stadtwerke", False) for n in range(1, 9)]
    last = rounds(conn, 3, T0, lines, [("Bus 9", "X", True)])
    f = found(conn, cfg, last)[f"no_rt_stop:{A}"]
    assert "Bus 1 · Stadtwerke" in f.detail and "(+2 weitere)" in f.detail and "Bus 8" not in f.detail
    assert alerts.KNOWN_HINT in f.detail and "anderswo" not in f.detail


def test_line_note_empty_cases() -> None:
    assert alerts.line_note([], gaps.GapSet(), 3) == ""
    zero = metrics.QuoteRow("Bus 1 · X", 0, 0, 0)
    assert alerts.line_note([metrics.LineElsewhere("Bus 1 · X", zero, zero)], gaps.GapSet(), 3) == ""


def test_lines_elsewhere_counts(conn: sqlite3.Connection, cfg: Config) -> None:
    rounds(conn, 2, T0, [("Bus 1", "X", False)], [("Bus 1", "X", True), ("Bus 1", "Y", True)])
    states = metrics.trip_states(conn, T0 - timedelta(days=1), T0 + timedelta(hours=1), 60)
    rows = metrics.lines_elsewhere(states, A, T0)
    assert [
        (r.key, r.here.eligible, r.here.with_rt, r.elsewhere.eligible, r.elsewhere.with_rt) for r in rows
    ] == [("Bus 1 · X", 2, 0, 2, 2)]
    assert metrics.lines_elsewhere(states, A, T0 + timedelta(minutes=10))[0].here.eligible == 1
    assert metrics.lines_elsewhere(states, "fehlt", T0) == []


# --- Punkt 3: bekannt ohne Echtzeit ---


def test_schema_and_mark_unmark(conn: sqlite3.Connection) -> None:
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION >= 13
    assert gaps.mark(conn, [(SPECIAL_OP, ""), ("Lust", "Bus 30"), ("", "Bus 1")], "Mail an VU 'x'", T0) == 2
    assert gaps.mark(conn, [(SPECIAL_OP, "")], "nochmal", T0) == 0  # schon da
    found_gaps = gaps.listing(conn)
    assert [(g.operator, g.line, g.note) for g in found_gaps] == [
        (SPECIAL_OP, "", "Mail an VU 'x'"),
        ("Lust", "Bus 30", "Mail an VU 'x'"),
    ] or [(g.operator, g.line) for g in found_gaps] == [("Lust", "Bus 30"), (SPECIAL_OP, "")]
    known = gaps.load(conn)
    assert (
        known.covers("Bus 7", SPECIAL_OP)
        and known.covers("Bus 30", "Lust")
        and not known.covers("Bus 3", "Lust")
    )
    assert known.covers_label(f"Bus 7 · {SPECIAL_OP}") and known.covers_label("Bus 30 · Lust")
    assert not known.covers_label("Bus 30 · Lust2")
    assert gaps.unmark(conn, "Lust", "Bus 30", T0) and not gaps.unmark(conn, "Lust", "Bus 30", T0)
    logged = conn.execute("SELECT COUNT(*) FROM settings_log WHERE key = ?", (gaps.LOG_KEY,)).fetchone()[0]
    assert logged == 3


def test_listing_without_table_is_empty(tmp_path: object) -> None:
    c = sqlite3.connect(":memory:")
    assert gaps.listing(c) == [] and not gaps.load(c)


def test_known_operator_suppresses_no_rt_stop(conn: sqlite3.Connection, cfg: Config) -> None:
    """Haltestelle nur mit bekannter Lücke: kein Alarm. Gemischt: die bekannte Linie zählt nicht mit."""
    cfg = setup(cfg)
    last = rounds(conn, 3, T0, [("Bus 1", SPECIAL_OP, False)], [("Bus 9", "X", True)])
    assert f"no_rt_stop:{A}" in found(conn, cfg, last)
    gaps.mark(conn, [(SPECIAL_OP, "")], "", T0)
    assert f"no_rt_stop:{A}" not in found(conn, cfg, last)
    # weitere unbekannte Linie ohne Echtzeit -> wieder Alarm, Text ohne die bekannte Linie
    last = rounds(
        conn, 3, last + timedelta(minutes=10), [("Bus 1", SPECIAL_OP, False), ("Bus 2", "Y", False)], []
    )
    f = found(conn, cfg, last)[f"no_rt_stop:{A}"]
    assert "Bus 2 · Y" in f.detail and "Bus 1" not in f.detail and "3 Abfahrten" in f.detail


def test_known_line_suppresses_never_rt_but_counts_in_quote(conn: sqlite3.Connection, cfg: Config) -> None:
    cfg = setup(cfg)
    cfg = replace(cfg, alerts=replace(cfg.alerts, never_rt_min_trips=2, never_rt_days=1))
    start = T0 - timedelta(days=1, hours=1)
    last = start
    for i in range(0, 26 * 6, 6):
        last = start + timedelta(minutes=10 * i)
        run(conn, A, last, [("Bus 1", "X", False), ("Bus 2", "X", True)])
    keys = set(found(conn, cfg, last))
    assert "never_rt:line:Bus 1 · X" in keys
    gaps.mark(conn, [("X", "Bus 1")], "", last)
    keys = set(found(conn, cfg, last))
    assert "never_rt:line:Bus 1 · X" not in keys and f"no_rt_stop:{A}" not in keys
    states = metrics.trip_states(conn, start, last + timedelta(hours=1), 60)
    total = metrics.summarize("alle", states)
    assert total.with_rt * 2 == total.eligible  # Quote unverändert inkl. der bekannten Linie


def test_gap_rt_when_realtime_appears(conn: sqlite3.Connection, cfg: Config) -> None:
    cfg = setup(cfg)
    gaps.mark(conn, [(SPECIAL_OP, ""), ("Lust", "Bus 30")], "", T0)
    last = rounds(conn, 2, T0, [("Bus 1", SPECIAL_OP, True), ("Bus 30", "Lust", True)], [])
    assert not any(k.startswith("gap_rt") for k in found(conn, cfg, last))  # 2 < 3
    last = rounds(
        conn, 1, last + timedelta(minutes=10), [("Bus 1", SPECIAL_OP, True), ("Bus 30", "Lust", False)], []
    )
    assert not any(k.startswith("gap_rt") for k in found(conn, cfg, last))  # Fahrplan bis `now` (ohne)
    last += timedelta(minutes=1)
    got = found(conn, cfg, last)
    f = got[alerts.gap_key(SPECIAL_OP, "")]
    assert f.kind == "gap_rt" and f.subject == f"Betreiber {SPECIAL_OP}" and "3 von 3 Fahrten" in f.detail
    assert alerts.gap_key("Lust", "Bus 30") not in got
    # Markierung entfernt -> offener Hinweis endet still
    alerts.run_alerts(conn, cfg, last, None)
    assert any(r["key"] == alerts.gap_key(SPECIAL_OP, "") for r in alerts.active_alerts(conn))
    gaps.unmark(conn, SPECIAL_OP, "", last)
    alerts.end_unwatched(conn, cfg, last)
    assert not any(r["key"].startswith("gap_rt") for r in alerts.active_alerts(conn))


# --- Punkt 4: Lückenliste, Punkt 2: Hinweis an Vorschlägen, Seite ---


def test_realtime_gaps_and_rows(cfg: Config, conn: sqlite3.Connection) -> None:
    from tests.test_abdeckung import OP_X, OP_Y, OP_Z, _data

    now = datetime.now(TZ)
    a, _b = _data(cfg, conn, now)
    states = metrics.trip_states(conn, *metrics.window(now, 7), cfg.metrics.horizon_min)
    found = metrics.realtime_gaps(states, 7, TZ)
    assert [(g.operator, g.line) for g in found] == [(OP_Y, ""), (OP_Y, "Bus 1")]
    wide = metrics.realtime_gaps(states, 7, TZ, 0.7)  # Z: 6 von 9 mit Prognose
    assert [(g.operator, g.line) for g in wide] == [(OP_Y, ""), (OP_Y, "Bus 1"), (OP_Z, ""), (OP_Z, "Bus 1")]
    assert OP_X not in {g.operator for g in metrics.realtime_gaps(states, 7, TZ, 0.99)}
    assert metrics.realtime_gaps([], 7, TZ) == []
    # Gegenrechnung mit operator_coverage
    cov = {r.key: r for r in metrics.operator_coverage(states, 7, TZ)}
    assert found[0].coverage == cov[OP_Y]
    first = metrics.first_days(conn)
    rows = coverage_page.gap_rows(
        found, {a: "Ä-Halt"}, first, gaps.GapSet(lines=frozenset({("Bus 1", OP_Y)})), TZ
    )
    assert rows[0]["Art"] == "Betreiber" and rows[0]["Status"] == "offen" and rows[0]["Echtzeitquote %"] == 0
    assert rows[0]["an Haltestellen"] == "Ä-Halt" and rows[0]["Haltestellen"] == 1
    assert rows[0]["Fahrten/Tag"] == round(3 / 7, 1)
    assert rows[1]["Linie"] == "Bus 1" and rows[1]["Status"] == coverage_page.RT_KNOWN


def test_first_days(conn: sqlite3.Connection) -> None:
    conn.executemany(
        "INSERT INTO daily_stats (day, stop_id, operator, trips, with_rt, cancelled) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        [
            ("2026-12-01", "a", "X", 0, 0, 0),
            ("2026-12-02", "a", "X", 5, 0, 0),
            ("2026-12-03", "b", "X", 1, 0, 0),
        ],
    )
    assert metrics.first_days(conn) == {"X": datetime(2026, 12, 2).date()}


def test_csv_for_excel_without_formulas() -> None:
    rows = [{"Betreiber": "=HYPERLINK(1)", "Linie": "+1", "Quote": 12.5, "Notiz": 'a;b "c" Ü\nd', "n": 3}]
    data = coverage_page.csv_bytes(rows)
    assert data.startswith(b"\xef\xbb\xbf")
    text = data.decode("utf-8-sig")
    assert text.startswith("Betreiber;Linie;Quote;Notiz;n\r\n")
    assert '\'=HYPERLINK(1);\'+1;12,5;"a;b ""c"" Ü\nd";3' in text
    assert coverage_page.csv_bytes([]) == b"\xef\xbb\xbf"


def test_rt_hint() -> None:
    s = metrics.StopSuggestion(
        "Neu", "06440", (("VGO", "30"), ("VGO", "31")), 10, ("Neu GmbH", "ITCS 5 - rms"), ("Lust",)
    )
    line_ops = {("VGO", "30"): frozenset({"Lust", "Wissmüller"}), ("VGO", "31"): frozenset({SPECIAL_OP})}
    quotes = {"Lust": metrics.QuoteRow("Lust", 100, 17, 0), "Wissmüller": metrics.QuoteRow("W", 10, 0, 10)}
    known = gaps.GapSet(operators=frozenset({SPECIAL_OP}))
    text = coverage_page.rt_hint(s, line_ops, quotes, known)
    assert text == (
        f"Neu GmbH {coverage_page.RT_UNKNOWN}, Lust 17 %, Wissmüller {coverage_page.RT_UNKNOWN}, "
        f"{SPECIAL_OP} {coverage_page.RT_KNOWN}"
    )
    empty = metrics.StopSuggestion("Neu", "06440", (), 0)
    assert coverage_page.rt_hint(empty, {}, {}, gaps.GapSet()) == "–"
    lines_only = metrics.StopSuggestion("Neu", "06440", (("ABC", "7"),), 3)
    assert coverage_page.rt_hint(lines_only, {}, {}, gaps.GapSet()) == coverage_page.RT_NO_OPERATOR
    rows = coverage_page.suggestion_rows([s], lambda _s: "x")
    assert rows[0]["Echtzeit bisher"] == "x"
    assert "Echtzeit bisher" not in coverage_page.suggestion_rows([s])[0]


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_page_gaps_mark_and_unmark(cfg: Config, conn: sqlite3.Connection) -> None:
    from tests.test_abdeckung import OP_Y, _data
    from tests.test_dashboard import _app

    now = datetime.now(TZ)
    _data(cfg, conn, now)
    conn.commit()
    at = _app("abdeckung")
    assert not at.exception, at.exception
    tab = next(t for t in at.tabs if t.label == "Lücken")
    text = " ".join(m.value for m in tab.markdown)
    assert "**1 Betreiber und 1 Linien**" in text
    frame = next(d.value for d in at.dataframe if "Betreiber gemessen seit" in d.value.columns)
    assert list(frame["Betreiber"]) == [OP_Y, OP_Y] and set(frame["Status"]) == {"offen"}
    assert len(at.get("download_button")) == 1
    # Markieren: Zeilenauswahl lässt sich in AppTest nicht anklicken (Browserprüfung), hier direkt
    gaps.mark(conn, [(OP_Y, "")], "Rückfrage 22.12.", now)
    conn.commit()
    at = _app("abdeckung")
    assert not at.exception, at.exception
    frame = next(d.value for d in at.dataframe if "Betreiber gemessen seit" in d.value.columns)
    assert list(frame["Status"]) == [coverage_page.RT_KNOWN, coverage_page.RT_KNOWN]
    assert list(frame["Notiz"]) == ["Rückfrage 22.12.", "Rückfrage 22.12."]
    at.radio(key="cov_gap_show").set_value(coverage_page.GAP_OPEN).run()
    assert not at.exception, at.exception
    assert any("Keine Lücken in dieser Auswahl" in s.value for s in at.success)
    at.selectbox(key="cov_gap_drop").set_value(f"Betreiber {OP_Y}").run()
    at.button(key="cov_gap_drop_btn").click().run()
    assert not at.exception, at.exception
    assert gaps.listing(conn) == []
