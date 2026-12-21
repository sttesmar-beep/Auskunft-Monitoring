"""Dashboard: „Betreiber & ITCS verwalten“, Seiten „Betreiber“/„ITCS“, Filter rms-RBL, ausgeblendete."""

import sqlite3
from datetime import datetime, timedelta

import pytest
from streamlit.testing.v1 import AppTest

from rmv_monitor import db, operators
from rmv_monitor.config import Config
from rmv_monitor.db import RunResult
from tests.helpers import TZ, dep
from tests.test_dashboard import APP, _app

OP_RMS = "Verkehrsgesellschaft Gießen mbH"
OP_EXT = 'In-der-City-Bus "50%" _;'
OP_NEW = "Erletz"
TEXT = f"22 - ese\tJa\tVerkehrsgesellschaft GieÃen mbH\n2 - vgf\tNein\t{OP_EXT}\n"


def _save(conn: sqlite3.Connection, stop_id: str, ts: datetime, deps: list[tuple[str, int | None]]) -> None:
    rows = [
        dep(
            ts + timedelta(minutes=5 + i),
            operator=op,
            rt_delay=rt,
            stop_id=stop_id,
            trip=f"{stop_id}-{ts:%H%M}-{i}",
        )
        for i, (op, rt) in enumerate(deps)
    ]
    db.save_run(conn, RunResult(stop_id, ts, True, "net", rows))


def _data(cfg: Config, conn: sqlite3.Connection) -> None:
    now = datetime.now(TZ)
    _save(conn, cfg.stops[0].id, now - timedelta(minutes=5), [(OP_RMS, 0), (OP_EXT, None), (OP_NEW, 0)])


def _wabe(at: AppTest) -> str:
    tiles = [m.value for m in at.markdown if "hex-wabe" in m.value]
    assert len(tiles) == 1
    return tiles[0]


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_import_hide_and_unhide(cfg: Config, conn: sqlite3.Connection) -> None:
    _data(cfg, conn)
    at = _app("betreiber")
    assert not at.exception, at.exception
    assert any("Noch keine Zuordnung" in i.value for i in at.info)
    at.text_area(key="itcs_text").set_value(TEXT)
    at.button(key="FormSubmitter:itcs_import-Zuordnung übernehmen").click().run()
    assert not at.exception, at.exception
    assert any("2 Zeilen übernommen" in s.value for s in at.success)
    assert [(a.itcs, a.operator) for a in operators.assignments(conn)] == [
        ("2 - vgf", OP_EXT),
        ("22 - ese", OP_RMS),
    ]
    assert any(OP_NEW in w.value and "ohne Zuordnung" in w.value for w in at.warning)  # Abgleich

    # Ersetzen nur mit Bestätigung
    at.text_area(key="itcs_text").set_value("30 - bub\tJa\tA\n")
    at.button(key="FormSubmitter:itcs_import-Zuordnung übernehmen").click().run()
    assert any("mit dem Haken bestätigen" in e.value for e in at.error)
    assert len(operators.assignments(conn)) == 2
    # Fehlerhafte Eingabe: nichts übernommen
    at.text_area(key="itcs_text").set_value("30 - bub\tvielleicht\tA\n")
    at.checkbox(key="itcs_confirm").check()
    at.button(key="FormSubmitter:itcs_import-Zuordnung übernehmen").click().run()
    assert any("Nichts übernommen" in e.value for e in at.error)
    assert len(operators.assignments(conn)) == 2

    at.selectbox(key="hide_pick").set_value(OP_EXT)
    at.text_input(key="hide_reason").set_value("kein RBL")
    at.button(key="FormSubmitter:hide_operator-Ausblenden").click().run()
    assert not at.exception, at.exception
    assert operators.hidden(conn) == {OP_EXT: "kein RBL"}
    at.selectbox(key="unhide_pick").set_value(OP_EXT)
    at.button(key="unhide").click().run()
    assert operators.hidden(conn) == {}


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_wabe_switch_filter_and_hidden(cfg: Config, conn: sqlite3.Connection) -> None:
    _data(cfg, conn)
    rows, _ = operators.parse_itcs_text(TEXT)
    now = datetime.now(TZ)
    operators.replace_assignments(conn, rows, now)
    at = AppTest.from_file(APP, default_timeout=60).run()
    assert not at.exception, at.exception
    assert any("Daten aus 1 Haltestellen · 3 Betreiber · 2 ITCS-Systeme" in c.value for c in at.caption)

    assert "Betreiber" in at.sidebar.radio(key="page").options
    at.sidebar.radio(key="page").set_value("Betreiber").run()
    assert not at.exception, at.exception
    assert at.query_params["seite"] in (["betreiber-wabe"], "betreiber-wabe")
    html = _wabe(at)
    assert (
        html.count('class="hex ') == 3 and "In-der-City-Bus &quot;50%&quot; _;" in html and "ITCS 22" in html
    )

    at.sidebar.radio(key="page").set_value("ITCS").run()
    html = _wabe(at)
    assert (
        "22 - ese" in html and "2 - vgf" in html and "ohne Zuordnung" in html and "rms-RBL (im Haus)" in html
    )

    at.sidebar.radio(key="rms_filter").set_value(operators.RMS_ONLY).run()
    assert not at.exception, at.exception
    html = _wabe(at)
    assert html.count('class="hex ') == 1 and "22 - ese" in html and "ohne Zuordnung" not in html
    at.sidebar.radio(key="page").set_value("Übersicht").run()  # Filter bleibt beim Seitenwechsel
    at.sidebar.radio(key="page").set_value("Betreiber").run()
    assert not at.exception, at.exception
    assert at.sidebar.radio(key="rms_filter").value == operators.RMS_ONLY
    assert OP_EXT.replace('"', "&quot;") not in _wabe(at)

    operators.hide(conn, OP_NEW, "", now)
    at = _app("betreiber-wabe")
    assert OP_NEW not in _wabe(at)
    at.sidebar.checkbox(key="show_hidden").check().run()
    assert not at.exception, at.exception
    assert OP_NEW in _wabe(at)


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_itcs_without_mapping_shows_hint(cfg: Config, conn: sqlite3.Connection) -> None:
    _data(cfg, conn)
    at = AppTest.from_file(APP, default_timeout=60).run()
    assert not any(r.key == "rms_filter" for r in at.sidebar.radio)  # Filter erst mit Zuordnung
    at = _app("itcs")
    assert not at.exception, at.exception
    assert any("Noch keine ITCS-Zuordnung" in i.value for i in at.info)
