"""Betreiber ausblenden, ITCS-Zuordnung (Import, rms-RBL-Filter) und Waben je Betreiber/ITCS."""

import os
import sqlite3
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from rmv_monitor import alerts, dashboard, db, metrics, operators
from rmv_monitor.config import Config
from rmv_monitor.db import RunResult
from rmv_monitor.operators import MULTI, RMS_ALL, RMS_ONLY, RMS_WITHOUT, UNASSIGNED
from tests.helpers import TZ, dep

NOW = datetime(2026, 12, 21, 10, 0, tzinfo=TZ)
# Sonderzeichen absichtlich: Apostroph, Anführungszeichen, Prozent, Unterstrich, Semikolon, Umlaute
OP_A = "Verkehrsgesellschaft Gießen mbH"
OP_B = 'Schau in\'s Land "Hain" 50% _GmbH_'
OP_MIX = "VGO Friedberg"
OP_X = "Erletz"  # ohne Zuordnung

# Wie aus der Tabellenkalkulation kopiert: Tabulatoren, Leerzeilen, BOM, kaputte Umlaute, Doppellieferung
PASTE = (
    "ï»¿ITCS / RBL-Quelle\trms-RBL\tBetreiber\n"
    "22 - ese\tJa\tVerkehrsgesellschaft GieÃen mbH\n"
    "22 - ese\tJa\tVGO Friedberg\n"
    "\t\t\n"
    "22;52 - Doppellieferung\tNein\tVerkehrsgesellschaft GieÃen mbH\n"
    '5 - rmskvgof\tJa\tSchau in\'s Land "Hain" 50% _GmbH_\n'
    "14 - STROH\tNein\tVGO Friedberg\n"
    "17 - db\tNein\tDB Regio AG Mitte Region SÃ¼dwest\n"
    "\n"
)


@pytest.fixture
def conn(cfg: Config) -> Iterator[sqlite3.Connection]:
    with db.opened(Path(os.environ["RMV_MONITOR_DB"])) as c:
        yield c


def _save(
    conn: sqlite3.Connection, stop_id: str, run_ts: datetime, deps: list[tuple[str, int | None]]
) -> None:
    """Eine Messung: (Betreiber, Verspätung oder None = keine Prognose)."""
    rows = [
        dep(
            run_ts + timedelta(minutes=5 + i),
            operator=op,
            rt_delay=rt,
            stop_id=stop_id,
            trip=f"{stop_id}-{op}-{run_ts:%H%M}-{i}",
        )
        for i, (op, rt) in enumerate(deps)
    ]
    db.save_run(conn, RunResult(stop_id, run_ts, True, "net", rows))


def _import(conn: sqlite3.Connection) -> None:
    rows, _ = operators.parse_itcs_text(PASTE)
    operators.replace_assignments(conn, rows, NOW)


def test_parse_repairs_umlauts_and_skips_noise() -> None:
    rows, notes = operators.parse_itcs_text(PASTE)
    assert [(a.itcs, a.rms, a.operator) for a in rows] == [
        ("5 - rmskvgof", True, OP_B),
        ("14 - STROH", False, OP_MIX),
        ("17 - db", False, "DB Regio AG Mitte Region Südwest"),
        ("22 - ese", True, OP_A),
        ("22 - ese", True, OP_MIX),
    ]
    assert notes == [f"Zeile 5 übergangen (Doppellieferung): 22;52 - Doppellieferung – {OP_A}"]


def test_parse_semicolon_and_clean_utf8() -> None:
    rows, notes = operators.parse_itcs_text("30 - bub;ja;Lahn-Dill-Weil (LDK)\n30 - bub ; Ja ; Käberich\n")
    assert [(a.itcs, a.rms, a.operator) for a in rows] == [
        ("30 - bub", True, "Käberich"),
        ("30 - bub", True, "Lahn-Dill-Weil (LDK)"),
    ]
    assert notes == []


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("22 - ese\tJa\tA\n22 - ese\tNein\tB\n", "einmal mit „Ja“ und einmal mit „Nein“"),
        ("22 - ese\tvielleicht\tA\n", "Ja oder Nein"),
    ],
)
def test_parse_errors(text: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        operators.parse_itcs_text(text)


def test_parse_reports_short_lines() -> None:
    rows, notes = operators.parse_itcs_text("nur eine Spalte\n22 - ese\tJa\tA\n")
    assert len(rows) == 1 and notes == ["Zeile 1 übergangen (nicht drei Spalten): nur eine Spalte"]


def test_hide_unhide_and_log(conn: sqlite3.Connection) -> None:
    assert operators.hide(conn, f"  {OP_B} ", "liefert keine Echtzeit; 100%", NOW)
    assert not operators.hide(conn, OP_B, "doppelt", NOW)
    assert operators.hidden(conn) == {OP_B: "liefert keine Echtzeit; 100%"}
    assert operators.unhide(conn, OP_B, NOW) and not operators.unhide(conn, OP_B, NOW)
    keys = [r[0] for r in conn.execute("SELECT key FROM settings_log ORDER BY id")]
    assert keys == [operators.LOG_HIDDEN, operators.LOG_HIDDEN]
    with pytest.raises(ValueError):
        operators.hide(conn, "   ", "", NOW)


def test_view_groups_and_rms(conn: sqlite3.Connection) -> None:
    _import(conn)
    view = operators.load_view(conn)
    assert view.itcs_group(OP_A) == "22 - ese"
    assert view.itcs_group(OP_MIX) == MULTI and view.itcs_group(OP_X) == UNASSIGNED
    assert view.rms_class(OP_A) is True and view.rms_class(OP_MIX) is None and view.rms_class(OP_X) is None
    assert view.allowed(RMS_ALL) is None
    assert view.allowed(RMS_ONLY) == frozenset({OP_A, OP_B})  # gemischt und ohne Zuordnung nur bei „alle“
    assert view.allowed(RMS_WITHOUT) == frozenset({"DB Regio AG Mitte Region Südwest"})
    assert view.itcs_allowed(RMS_ONLY, "22 - ese") and not view.itcs_allowed(RMS_ONLY, "14 - STROH")
    assert not view.itcs_allowed(RMS_ONLY, MULTI) and view.itcs_allowed(RMS_ALL, MULTI)
    assert operators.as_text(operators.assignments(conn)).splitlines()[0] == f"5 - rmskvgof\tJa\t{OP_B}"


def test_replace_is_all_or_nothing_and_logged(conn: sqlite3.Connection) -> None:
    _import(conn)
    _import(conn)  # gleicher Inhalt: kein zweiter Protokolleintrag
    assert (
        conn.execute("SELECT COUNT(*) FROM settings_log WHERE key = ?", (operators.LOG_ITCS,)).fetchone()[0]
        == 1
    )
    operators.replace_assignments(conn, [], NOW)
    assert operators.assignments(conn) == [] and not operators.load_view(conn).has_itcs


def test_hidden_operator_left_out_everywhere(conn: sqlite3.Connection) -> None:
    """Ausgeblendet: fehlt in Quoten und Haltestellen-Zählung; Daten bleiben, wieder einblenden zeigt sie."""
    _save(conn, "100", NOW - timedelta(minutes=10), [(OP_A, 0), (OP_B, None), (OP_B, None)])
    since, until = NOW - timedelta(hours=1), NOW + timedelta(seconds=1)
    assert metrics.overall(metrics.trip_states(conn, since, until, 60)).trips == 3
    operators.hide(conn, OP_B, "", NOW)
    states = metrics.trip_states(conn, since, until, 60)
    assert {s.operator for s in states} == {OP_A} and metrics.overall(states).quote == 1.0
    run = metrics.stop_runs(conn, since)["100"][-1]
    assert (run.departures, run.with_rt) == (1, 1)
    shown = metrics.trip_states(conn, since, until, 60, metrics.OpFilter())
    assert len(shown) == 3  # „trotzdem anzeigen“
    assert conn.execute("SELECT COUNT(*) FROM departures").fetchone()[0] == 3


def test_rms_filter_on_states_and_runs(conn: sqlite3.Connection) -> None:
    _import(conn)
    _save(conn, "100", NOW - timedelta(minutes=10), [(OP_A, 0), (OP_MIX, None), (OP_X, None)])
    view = operators.load_view(conn)
    since, until = NOW - timedelta(hours=1), NOW + timedelta(seconds=1)
    only = metrics.dashboard_filter(view, RMS_ONLY)
    assert {s.operator for s in metrics.trip_states(conn, since, until, 60, only)} == {OP_A}
    without = metrics.dashboard_filter(view, RMS_WITHOUT)
    assert metrics.trip_states(conn, since, until, 60, without) == []
    run = metrics.stop_runs(conn, since, only)["100"][-1]
    assert (run.departures, run.with_rt) == (1, 1)
    assert len(metrics.trip_states(conn, since, until, 60, metrics.dashboard_filter(view))) == 3


def test_no_alarm_for_hidden_operator(conn: sqlite3.Connection, cfg: Config) -> None:
    """Nur ein ausgeblendeter Betreiber ohne Prognose an der Haltestelle: kein Alarm „keine Echtzeit“."""
    stop_id = cfg.stops[0].id
    _save(conn, stop_id, NOW - timedelta(days=2), [(OP_B, 0)] * 12)  # sonst mit Prognose (Vergleichsquote)
    for minutes in range(60, -1, -10):
        _save(conn, stop_id, NOW - timedelta(minutes=minutes), [(OP_B, None), (OP_B, None)])
    found = alerts.evaluate(conn, cfg, NOW)
    kinds = {f.kind for f in found}
    assert {"no_rt_stop", "outage"} <= kinds  # Gegenprobe: ohne Ausblenden kommen die Alarme
    alerts.update_state(conn, [f for f in found if f.kind == "outage"], NOW, 24)
    assert alerts.end_for_operator(conn, OP_B, NOW) == 1  # Ausfall-Alarm des Betreibers still beendet
    assert (
        conn.execute("SELECT end_note FROM alerts WHERE key = ?", (f"outage:operator:{OP_B}",)).fetchone()[0]
        == alerts.HIDDEN_END_NOTE
    )
    operators.hide(conn, OP_B, "kein RBL", NOW)
    kinds = {f.kind for f in alerts.evaluate(conn, cfg, NOW)}
    assert not kinds & {"no_rt_stop", "outage", "never_rt", "low_quote"}
    assert metrics.known_lines(conn, NOW - timedelta(days=1)) == []
    for dim in ("operator", "line"):  # Grundlage des Ausfall-Alarms kennt den Betreiber nicht mehr
        assert metrics.rt_streaks(conn, NOW - timedelta(days=3), NOW, 30, dim) == {}


def test_group_lights_counts_green_red_grey(conn: sqlite3.Connection) -> None:
    _import(conn)
    # Haltestelle 100: A mit Prognose; 200: A ohne; 300: A nur vor 5 Stunden (grau); MIX überall ohne Prognose
    _save(conn, "100", NOW - timedelta(minutes=10), [(OP_A, 0), (OP_A, None), (OP_MIX, None)])
    _save(conn, "200", NOW - timedelta(minutes=20), [(OP_A, None), (OP_MIX, None)])
    _save(conn, "300", NOW - timedelta(hours=5), [(OP_A, 2)])
    recent = metrics.trip_states(conn, NOW - metrics.GROUP_WINDOW, NOW + timedelta(seconds=1), 60)
    seen = metrics.trip_states(conn, NOW - metrics.GROUP_SEEN, NOW + timedelta(seconds=1), 60)
    by_op = {g.key: g for g in metrics.group_lights(recent, seen, metrics.DIMENSIONS["operator"])}
    a = by_op[OP_A]
    assert (a.status, a.trips, a.with_rt, a.share) == ("ok", 3, 1, 1 / 3)
    assert a.stops == (("100", "ok"), ("200", "no_rt"), ("300", "no_data"))
    assert (a.count("ok"), a.count("no_rt"), a.count("no_data")) == (1, 1, 1)
    assert by_op[OP_MIX].status == "no_rt" and by_op[OP_MIX].count("no_rt") == 2
    view = operators.load_view(conn)
    groups = metrics.group_lights(
        recent, seen, lambda s: view.itcs_group(s.operator), order=operators.itcs_sort_key
    )
    assert [g.key for g in groups] == ["22 - ese", MULTI]
    assert groups[0].stops == (("100", "ok"), ("200", "no_rt"), ("300", "no_data"))


def test_old_schema_reads_without_tables(tmp_path: Path) -> None:
    path = tmp_path / "alt.sqlite"
    conn = sqlite3.connect(path)
    conn.executescript(db._MIGRATIONS[1].replace("CREATE INDEX departures_trip", "-- "))  # nur alerts
    assert operators.hidden(conn) == {} and operators.assignments(conn) == []
    assert operators.load_view(conn) == operators.OperatorView()
    conn.close()


def _groups(conn: sqlite3.Connection, key_fn: Any) -> list[metrics.GroupLight]:
    recent = metrics.trip_states(conn, NOW - metrics.GROUP_WINDOW, NOW + timedelta(seconds=1), 60)
    seen = metrics.trip_states(conn, NOW - metrics.GROUP_SEEN, NOW + timedelta(seconds=1), 60)
    return metrics.group_lights(recent, seen, key_fn)


def test_group_tiles_escaping_dots_and_alarm(conn: sqlite3.Connection) -> None:
    evil = 'Bus <script>alert(1)</script> "AG" 50%_;'
    _save(conn, "100", NOW - timedelta(minutes=10), [(evil, 0), (OP_A, None)])
    _save(conn, "200", NOW - timedelta(minutes=10), [(evil, None)])
    groups = _groups(conn, metrics.DIMENSIONS["operator"])
    names = {"100": 'Halt "Ä" <b>', "200": "Zwei"}
    html = dashboard.group_tiles(groups, names, {g.key: {g.key} for g in groups}, {OP_A})
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert "<b>Halt" not in html and "&lt;b&gt;" in html  # Haltestellennamen im title maskiert
    assert html.count('class="hex ') == 2 and html.count('class="hex-alarm"') == 1  # OP_A hat Alarm
    assert "<b>50&nbsp;%</b> <small>(1/2 Fahrten)</small>" in html and "⚠ Alarm" in html
    assert '<i class="d-ok"></i>1<i class="d-no_rt"></i>1<i class="d-no_data"></i>0' in html
    assert "\n" not in html and "&#10;🟢 Halt" in html
    assert dashboard.group_tiles([], {}, {}, set()) == ""


def test_group_tiles_grey_for_multi_and_note(conn: sqlite3.Connection) -> None:
    _import(conn)
    _save(conn, "100", NOW - timedelta(minutes=10), [(OP_A, 0), (OP_MIX, 0)])
    view = operators.load_view(conn)
    groups = _groups(conn, lambda s: view.itcs_group(s.operator))
    html = dashboard.group_tiles(groups, {}, {MULTI: {OP_MIX}}, set(), {"22 - ese": "rms-RBL (im Haus)"})
    assert "hex-multi" in html and "rms-RBL (im Haus)" in html and f"Betreiber: {OP_MIX}" in html


def test_coverage_line(conn: sqlite3.Connection) -> None:
    _import(conn)
    _save(conn, "100", NOW - timedelta(minutes=10), [(OP_A, 0), (OP_MIX, 0), (OP_X, None)])
    _save(conn, "200", NOW - timedelta(minutes=10), [(OP_B, 0)])
    recent = metrics.trip_states(conn, NOW - metrics.GROUP_WINDOW, NOW + timedelta(seconds=1), 60)
    text = dashboard.coverage_line(recent, operators.load_view(conn))
    assert text == "Letzte 60 min: Daten aus 2 Haltestellen · 4 Betreiber · 2 ITCS-Systeme"
    assert dashboard.coverage_line(recent, operators.OperatorView()).endswith("4 Betreiber")


def test_alarmed_operators() -> None:
    rows: list[Any] = [
        {"key": f"outage:operator:{OP_B}"},
        {"key": "no_rt_stop:1"},
        {"key": "never_rt:line:X · Y"},
    ]
    assert dashboard.alarmed_operators(rows) == {OP_B}


def test_group_tiles_fit_in_browser() -> None:
    """Im echten Browser: auch lange Namen mit Hinweis und Alarm bleiben ganz im Sechseck."""
    sync_api = pytest.importorskip("playwright.sync_api")
    names = [
        "Omnibusbetrieb Winzenhöler GmbH + Co. KG",
        "Verkehrsgesellschaft Lahn-Dill-Weil mbH (LDK)",
        "Erletz",
        "X" * 80,
    ]
    stops_ = tuple((str(i), s) for i, s in enumerate(["ok", "no_rt", "no_data"] * 4))
    groups = [metrics.GroupLight(n, "ok", 1234, 1000, stops_) for n in names]
    html = dashboard.group_tiles(
        groups, {}, {n: {n} for n in names}, {names[1]}, {n: "ITCS 12, 30, 39, 44, 52" for n in names}
    )
    with sync_api.sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Exception as exc:  # pragma: no cover - nur ohne Browser
            if "Executable doesn't exist" in str(exc):
                pytest.skip("Chromium für Playwright nicht installiert")
            raise
        page = browser.new_page()
        page.set_content(f"<div style='width:800px'>{html}</div>")
        gaps = page.evaluate(
            """() => [...document.querySelectorAll('.hex-g')].map(h => {
                const r = h.getBoundingClientRect(), k = [...h.children].map(c => c.getBoundingClientRect());
                return [k[0].top - r.top, r.bottom - k[k.length - 1].bottom,
                        Math.max(...k.map(c => c.right)) - r.right]; })"""
        )
        browser.close()
    assert len(gaps) == 4
    for top, bottom, right in gaps:
        assert top >= 28 and bottom >= 28 and right <= 0, gaps  # Spitzen des Sechsecks frei
