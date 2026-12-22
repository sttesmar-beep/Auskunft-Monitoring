"""Seite „Abdeckung“: Betreiber, ITCS, Haltestellen je Zeitraum; dünn, unverzichtbar, ersetzbar."""

import sqlite3
from collections.abc import Sequence
from datetime import datetime, timedelta

import pytest

from rmv_monitor import coverage_page, db, metrics, operators, stops
from rmv_monitor.config import Config
from rmv_monitor.db import RunResult
from tests.helpers import TZ, dep
from tests.test_dashboard import _app

OP_X = 'Bus "X" 50%_;=1+1'  # gemein: Anführungszeichen, %, _, ;, Formelbeginn
OP_Y = "Ölmühle Verkehr"
OP_Z = "Zett GmbH"
OP_H = "Versteckt AG"
OP_K = "Kronberg nie gesehen"
EXTRA = "3009999"  # dritte aktive Haltestelle
GONE = "3008881"  # gelöscht, Messdaten noch im Zeitraum
PAUSED = "3008882"  # deaktiviert, Messdaten noch im Zeitraum


def _save(
    conn: sqlite3.Connection, stop_id: str, ts: datetime, deps: Sequence[tuple[str, int | None]]
) -> None:
    rows = [
        dep(
            ts + timedelta(minutes=5 + i),
            operator=op,
            rt_delay=rt,
            stop_id=stop_id,
            from_stop=f"Ort {stop_id}",
            trip=f"{stop_id}-{op}-{ts:%d%H%M}-{i}",
        )
        for i, (op, rt) in enumerate(deps)
    ]
    db.save_run(conn, RunResult(stop_id, ts, True, "net", rows))


def _data(cfg: Config, conn: sqlite3.Connection, now: datetime) -> tuple[str, str]:
    """A: X, Y (Y nur hier) · B: X, Z · EXTRA: nur Z (ersetzbar durch B) und der ausgeblendete H.
    B und EXTRA stehen als aktive Haltestellen in der Liste (A kommt aus der Konfiguration)."""
    a, b = cfg.stops[0].id, "3000002"
    for name, sid in (("Zeil", b), ("Ärztehaus", EXTRA)):
        stops.set_hafas_id(conn, stops.add_stop(conn, name, now).rowid, sid, now)
    for day in range(3):
        ts = now - timedelta(days=day, hours=2)
        _save(conn, a, ts, [(OP_X, 0)] * 10 + [(OP_Y, None)])
        _save(conn, b, ts, [(OP_X, 1)] * 10 + [(OP_Z, 0)] * 2)
        _save(conn, EXTRA, ts, [(OP_Z, None), (OP_H, 0)])
    operators.hide(conn, OP_H, "", now)
    rows, _ = operators.parse_itcs_text(
        f"5 - rms\tJa\t{OP_X}\n5 - rms\tJa\t{OP_K}\n2 - ext\tNein\t{OP_X}\n2 - ext\tNein\t{OP_Z}\n"
    )
    operators.replace_assignments(conn, rows, now)
    return a, b


def test_operator_coverage_and_cross_check(cfg: Config, conn: sqlite3.Connection) -> None:
    now = datetime.now(TZ)
    a, b = _data(cfg, conn, now)
    states = metrics.trip_states(conn, *metrics.window(now, 7), cfg.metrics.horizon_min)
    rows = {r.key: r for r in metrics.operator_coverage(states, 7, TZ)}
    assert set(rows) == {OP_X, OP_Y, OP_Z}  # ausgeblendeter Betreiber fehlt (Standardfilter)
    assert rows[OP_X].stops == tuple(sorted((a, b))) and rows[OP_X].quote.trips == 60
    assert rows[OP_X].per_day == pytest.approx(60 / 7) and rows[OP_X].hours >= 1
    assert rows[OP_X].thin() and not rows[OP_X].thin(min_stops=2, min_per_day=8)
    assert rows[OP_Y].thin(min_stops=1, min_per_day=0) is False and rows[OP_Y].quote.with_rt == 0
    # Gegenrechnung mit den bestehenden Kennzahlen
    assert sum(r.quote.trips for r in rows.values()) == metrics.overall(states).trips
    assert {q.key: q for q in metrics.quote_by(states, "operator")} == {k: r.quote for k, r in rows.items()}


def test_stop_coverage_essential_and_replaceable(cfg: Config, conn: sqlite3.Connection) -> None:
    now = datetime.now(TZ)
    a, b = _data(cfg, conn, now)
    states = metrics.trip_states(conn, *metrics.window(now, 7), cfg.metrics.horizon_min)
    rows = {r.stop_id: r for r in metrics.stop_coverage(states, 7, [a, b, "leer"])}
    assert list(rows) == sorted([a, b, EXTRA, "leer"])  # eindeutige Reihenfolge
    assert rows[a].only_here == (OP_Y,) and rows[a].covered_by == ()
    assert rows[b].only_here == () and rows[b].covered_by == ()
    assert rows[EXTRA].operators == (OP_Z,) and rows[EXTRA].covered_by == (b,)
    assert rows["leer"].operators == () and rows["leer"].covered_by == () and rows["leer"].per_day == 0
    table = {r["Haltestelle"]: r["Bewertung"] for r in coverage_page.stop_rows(list(rows.values()), {}, {})}
    assert table == {  # B: Betreiber X (auch A) und Z (auch EXTRA), Linien ebenso -> nichts Eigenes
        a: coverage_page.ESSENTIAL,
        b: coverage_page.REPLACEABLE,
        EXTRA: coverage_page.REPLACEABLE,
        "leer": coverage_page.NO_TRIPS,
    }
    # B und EXTRA decken sich gegenseitig ab: gemeinsam weglassbar ist nur eine von beiden
    assert metrics.spare_stops(states, [EXTRA, b, a, "leer"]) == [EXTRA]
    assert metrics.spare_stops(states, [b, EXTRA]) == [b]
    joint = coverage_page.stop_rows(list(rows.values()), {}, {}, frozenset({EXTRA}))
    assert {r["Haltestelle"]: r["gemeinsam weglassbar"] for r in joint}[EXTRA] == "✓"


def test_itcs_counts_operator_in_each_system(cfg: Config, conn: sqlite3.Connection) -> None:
    now = datetime.now(TZ)
    _data(cfg, conn, now)
    view = operators.load_view(conn)
    states = metrics.trip_states(conn, *metrics.window(now, 7), cfg.metrics.horizon_min)
    cov = metrics.coverage_by(states, 7, TZ, lambda s: view.systems.get(s.operator, ()))
    rows = coverage_page.itcs_rows(cov, view, {OP_X, OP_Y, OP_Z}, 2, 0)
    assert [r["ITCS"] for r in rows] == ["5 - rms", "2 - ext"]  # im Haus zuerst
    rms, ext = rows
    assert (rms["Betreiber"], rms["davon gemessen"], rms["nicht gemessen"]) == (2, 1, OP_K)
    assert ext["Haltestellen"] == 3 and ext["Bewertung"] == coverage_page.OK
    assert coverage_page.rms_label(view, OP_X) == "gemischt" and coverage_page.rms_label(view, OP_Y) == "–"


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_page(cfg: Config, conn: sqlite3.Connection) -> None:
    now = datetime.now(TZ)
    _data(cfg, conn, now)
    at = _app("abdeckung")
    assert not at.exception, at.exception
    text = " ".join(m.value for m in at.markdown)
    assert (
        "**3 Betreiber**" in text and "**2 ITCS-Systeme**" in text and "**1 zugeordnete Betreiber nie" in text
    )
    assert [t.label for t in at.tabs] == [
        "RMV-Gebiet",
        "Optimieren",
        "Lücken",
        "Betreiber",
        "ITCS",
        "Nie gemessen (1)",
    ]
    frames = [d.value for d in at.dataframe]
    ops = next(f for f in frames if "Stunden mit Fahrten" in f.columns)
    assert list(ops["Betreiber"]) == [OP_X, OP_Z, OP_Y]  # gemischt vor Nein vor ohne Zuordnung
    assert OP_H not in set(ops["Betreiber"])
    assert any(OP_K in set(f.get("Betreiber", [])) for f in frames)  # nie gemessen

    at.checkbox(key="cov_hidden").check().run()
    assert not at.exception, at.exception
    ops = next(d.value for d in at.dataframe if "Stunden mit Fahrten" in d.value.columns)
    assert OP_H in set(ops["Betreiber"]) and "ja" in set(ops["ausgeblendet"])

    at.radio(key="cov_days").set_value(1).run()
    assert not at.exception, at.exception
    ops = next(d.value for d in at.dataframe if "Stunden mit Fahrten" in d.value.columns)
    assert int(ops.loc[ops["Betreiber"] == OP_X, "Haltestellen"].iloc[0]) == 2


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_page_without_data_and_mapping() -> None:
    at = _app("abdeckung")
    assert not at.exception, at.exception
    assert any("Ohne ITCS-Zuordnung" in i.value for i in at.info)
    assert any("Kein Betreiber dünn" in s.value for s in at.success)


def test_spare_order_longest_first(cfg: Config, conn: sqlite3.Connection) -> None:
    now = datetime.now(TZ)
    a, b = _data(cfg, conn, now)
    states = metrics.trip_states(conn, *metrics.window(now, 7), cfg.metrics.horizon_min)
    rows = metrics.stop_coverage(states, 7, [a, b])
    names = {b: "Zeil", EXTRA: "Ärztehaus"}
    assert coverage_page.spare_order(rows, {}, names) == [EXTRA, b]  # gleich lang: nach Name (Ä wie A)
    assert coverage_page.spare_order(rows, {b: 9.5, EXTRA: 3.0}, names) == [b, EXTRA]  # a hat Eigenes


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_page_marks_joint_spare(cfg: Config, conn: sqlite3.Connection) -> None:
    from tests.test_dashboard import _app

    _data(cfg, conn, datetime.now(TZ))
    conn.commit()
    at = _app("abdeckung")
    assert not at.exception, at.exception
    spare = next(f.value for f in at.dataframe if "gemeinsam weglassbar" in f.value.columns)
    assert len(spare) == 2 and list(spare["gemeinsam weglassbar"]).count("✓") == 1


def _old_stops(conn: sqlite3.Connection, now: datetime) -> None:
    """Gelöschte und deaktivierte Haltestelle mit Messdaten im Zeitraum: Y und Z kämen dort auch vor."""
    for name, sid in (("Alte Haltestelle", GONE), ("Pause Haltestelle", PAUSED)):
        _save(conn, sid, now - timedelta(hours=3), [(OP_Y, 0), (OP_Z, 0), (OP_X, 0)])
        entry = stops.add_stop(conn, name, now)
        stops.set_hafas_id(conn, entry.rowid, sid, now)
        if sid == GONE:
            stops.delete_stop(conn, entry.rowid, now)
        else:
            stops.set_active(conn, entry.rowid, False, now)


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_page_counts_only_active_stops(cfg: Config, conn: sqlite3.Connection) -> None:
    """Abdeckung = was mit den heutigen Haltestellen gemessen wird: gelöschte und deaktivierte zählen nicht,
    auch wenn ihre Messdaten noch im Zeitraum liegen (Fehler: gelöschte als HAFAS-Nummer in den Tauschpaaren,
    deckten Betreiber ab und machten aktive Haltestellen scheinbar weglassbar)."""
    now = datetime.now(TZ)
    _data(cfg, conn, now)
    _old_stops(conn, now)
    conn.commit()
    at = _app("abdeckung")
    assert not at.exception, at.exception
    frames = [d.value for d in at.dataframe]
    cells = {str(v) for f in frames for col in f.columns for v in f[col]}
    for gone in (GONE, PAUSED, "Alte Haltestelle", "Pause Haltestelle"):
        assert gone not in cells
    ops = next(f for f in frames if "Stunden mit Fahrten" in f.columns)
    per_op = dict(zip(ops["Betreiber"], ops["Haltestellen"], strict=True))
    assert int(per_op[OP_Y]) == 1 and int(per_op[OP_Z]) == 2 and int(per_op[OP_X]) == 2
    spare = next(f for f in frames if "gemeinsam weglassbar" in f.columns)
    assert len(spare) == 2  # B und EXTRA wie ohne die alten; A bleibt unverzichtbar (Y nur hier)
