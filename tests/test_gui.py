"""Oberfläche (21.12.2026): deutsches Zahlenformat in Tabellen, kleiner Kopf, Kennzahlen zuerst auf dem Handy,
lesbare Wabenbeschriftung, Navigation in zwei Gruppen."""

import ast
from datetime import date, datetime
from pathlib import Path

import pytest

from rmv_monitor import dashboard, metrics, ui
from tests.helpers import TZ, current_page, go

SRC = Path(__file__).resolve().parents[1] / "src" / "rmv_monitor"


def _formats(cfg: dict[str, object]) -> dict[str, object]:
    return {k: v["type_config"].get("format") for k, v in cfg.items()}  # type: ignore[index]


def test_number_columns_localized_but_not_ids() -> None:
    rows = [
        {
            "Betreiber": "VGF",
            "Fahrten": 26115,
            "Quote %": 89.5,
            "HAFAS-ID": 936433,
            "aktiv": True,
            "leer": None,
        },
        {
            "Betreiber": "Ü;'%_\"",
            "Fahrten": None,
            "Quote %": None,
            "HAFAS-ID": 1,
            "aktiv": False,
            "leer": None,
        },
        {
            "Betreiber": "X",
            "Fahrten": 3,
            "Quote %": 0,
            "HAFAS-ID": 2,
            "aktiv": True,
            "Linie Nr": 7,
            "neu": "a",
        },
    ]
    assert _formats(ui.number_columns(rows)) == {"Fahrten": "localized", "Quote %": "localized"}
    assert ui.number_columns([]) == {}
    assert ui.number_columns({"a": [1, 2]}) == {}  # nur Zeilenlisten (eigene Tabellen)
    assert ui.number_columns([{"a": 1}, {"a": "x"}]) == {}  # gemischt: Text bleibt Text


def test_quote_column_has_no_dot_format() -> None:
    col = ui.quote_column("Echtzeitquote %")
    assert col["type_config"]["format"] == "localized"
    assert (col["type_config"]["min_value"], col["type_config"]["max_value"]) == (0, 100)


def test_only_ui_uses_st_dataframe() -> None:
    """Projektregel: Tabellen nur über ui.table (sonst „26115“ und „0.0 %“ statt deutschem Format)."""
    offenders = []
    for path in sorted(SRC.glob("*.py")):
        if path.name == "ui.py":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Attribute) and node.attr == "dataframe":
                offenders.append(f"{path.name}:{node.lineno}")
            if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "ProgressColumn":
                offenders.append(f"{path.name}:{node.lineno} ProgressColumn")
    assert offenders == []


def test_kpi_mobile_line() -> None:
    total = metrics.QuoteRow("Gesamt", 26117, 23000, 2)
    html_ = dashboard.kpi_mobile(total, 3, date(2026, 12, 15), date(2026, 12, 21))
    assert 'class="kpi-mobile"' in html_
    assert "Echtzeitquote 15.12.–21.12." in html_ and "<b>88,1 %</b>" in html_
    assert "26.115 Fahrten · 3 Alarme" in html_
    one = dashboard.kpi_mobile(metrics.QuoteRow("Gesamt", 0, 0, 0), 1, date(2026, 12, 21), date(2026, 12, 21))
    assert "Echtzeitquote 21.12.</span><b>–</b>" in one and "0 Fahrten · 1 Alarm<" in one
    assert "keine Alarme" in dashboard.kpi_mobile(total, 0, date(2026, 12, 21), date(2026, 12, 21))
    assert ".kpi-mobile{display:none}" in ui._HEAD_CSS and "max-width:640px" in ui._HEAD_CSS


def _light(name: str, stop_id: str = "1") -> dashboard.StopLight:
    return dashboard.StopLight(
        name, "ok", datetime(2026, 12, 21, 7, 20, tzinfo=TZ), 14, 10, 10 / 14, "", stop_id
    )


def test_hex_name_readable_and_alarm_on_one_line() -> None:
    long = "Darmstadt Luisenplatz <Haltestelle> & sehr langer Zusatz"
    html_ = dashboard.hex_tiles([_light(long), _light("Gießen Bf", "2")], {"1"})
    assert '<b class="sname">Darmstadt Luisenplatz &lt;Haltestell…</b>10 / 14' in html_  # gekürzt, maskiert
    assert "<small>⚠ Alarm · 07:20</small>" in html_  # eine Zeile statt zwei
    assert '<b class="sname">Gießen Bf</b>10 / 14 mit Prognose' in html_  # kein <br> nach dem Namen
    assert html_.count('class="hex-alarm"') == 1
    assert ".hex .sname{" in dashboard._HEX_CSS and "max-height:32px" in dashboard._HEX_CSS


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_small_head_and_grouped_navigation() -> None:
    from tests.test_dashboard import _app

    at = _app()
    assert not at.exception, at.exception
    assert not at.title  # kein großer Titel mehr
    assert any('class="app-head">RMV Echtzeit-Monitoring' in m.value for m in at.markdown)
    assert any('class="kpi-mobile"' in m.value for m in at.markdown)
    for label in ("Abdeckung", "Haltestellen", "Betreiber & ITCS verwalten", "Übersicht", "ITCS"):
        go(at, label)
        assert not at.exception, (label, at.exception)
        assert current_page(at) == label
        assert any('class="app-head"' in m.value for m in at.markdown)  # Kopf auf jeder Seite
    assert at.query_params["seite"] in (["itcs"], "itcs")
    bookmark = _app("alarme")  # Lesezeichen öffnet die Seite in der Gruppe „Einstellen“
    assert current_page(bookmark) == "Alarme & Benachrichtigung"
    assert bookmark.sidebar.radio(key="nav_auswerten").value is None


def test_name_key_german_order() -> None:
    names = [
        "Zeppelinstraße",
        "Ärztehaus",
        "abend",
        "Oberursel",
        "Öko",
        "Strasse",
        "Straße",
        "Apotheke",
        "Äpfel",
    ]
    assert sorted(names, key=ui.name_key) == [
        "abend",
        "Äpfel",  # wie „Apfel“: vor „Apotheke“
        "Apotheke",
        "Ärztehaus",
        "Oberursel",
        "Öko",
        "Strasse",
        "Straße",
        "Zeppelinstraße",
    ]
