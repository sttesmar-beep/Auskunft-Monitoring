"""Seite „Alarme & Benachrichtigung“: Karten je Alarmart, Gruppen, Reiter, „aktiv“ als einziger Schalter."""

import os
from datetime import datetime
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from rmv_monitor import alarm_page, config, dashboard, db, settings
from rmv_monitor.config import Config, WatchedLine
from tests.helpers import TZ

APP = str(Path(dashboard.__file__))
SAVE = "save_alarms"


def _app() -> AppTest:
    at = AppTest.from_file(APP, default_timeout=60)
    at.query_params["seite"] = "alarme"
    return at.run()


def _stored() -> dict[str, object]:
    with db.opened(Path(os.environ["RMV_MONITOR_DB"]), readonly=True) as conn:
        return settings.stored(conn)


# --- Inhalt: jede Alarmart erklärt, jede Schwelle genau einer Karte zugeordnet ---


def test_every_kind_has_one_card_in_a_group() -> None:
    kinds = [c.kind for g in alarm_page.GROUPS for c in g.cards]
    assert sorted(kinds) == sorted(config.ALERT_KINDS) and len(kinds) == len(set(kinds))
    assert [g.title for g in alarm_page.GROUPS] == ["Echtzeitsystem", "Messung", "Hinweise zur Datenqualität"]
    assert [c.kind for c in alarm_page.GROUPS[0].cards] == [
        "no_rt_all",
        "no_rt_stop",
        "outage",
        "outage_line",
    ]
    for g in alarm_page.GROUPS:
        for c in g.cards:
            assert len(c.meaning) > 40, c.kind  # wirklich erklärt, nicht nur der Name


def test_every_numeric_alert_setting_has_exactly_one_place() -> None:
    """Projektregel: jede Zahl-Einstellung steht in genau einer Karte (oder unter Meldewege)."""
    numeric = {s.key for s in settings.SETTINGS if s.key.startswith("alerts.") and s.kind in ("int", "pct")}
    placed = [k for g in alarm_page.GROUPS for c in g.cards for k in c.fields] + list(
        alarm_page.CHANNEL_FIELDS
    )
    assert sorted(placed) == sorted(numeric) and len(placed) == len(set(placed))
    assert set(alarm_page.SHORT_LABELS) == numeric
    assert not any("0 = aus" in label for label in alarm_page.SHORT_LABELS.values())


def test_rule_sentences_use_current_values() -> None:
    a = config.AlertConfig()
    v = settings.current_values(Config(stops=(), alerts=a))
    assert "**15 min**" in alarm_page.rule_text("no_rt_all", v, 10) and "allen" in alarm_page.rule_text(
        "no_rt_all", v, 10
    )
    v["alerts.outage_baseline_quote"] = 0.7
    outage = alarm_page.rule_text("outage", v, 10)
    assert (
        "**30 min**" in outage
        and "**3 Fahrten**" in outage
        and "**70 %**" in outage
        and "**7 Tagen**" in outage
    )
    assert "**8 min**" in alarm_page.rule_text("slow_cycle", v, 10)  # 80 % von 10 min
    assert "**30 %**" in alarm_page.rule_text("implausible", v, 10)


def test_active_state_combines_switch_and_zero() -> None:
    v = settings.current_values(Config(stops=()))
    assert alarm_page.is_active("no_rt_all", v, ()) and not alarm_page.is_active(
        "no_rt_all", v, ("no_rt_all",)
    )
    assert not alarm_page.is_active("low_quote", v, ())  # Schwelle 0 = aus (Standard)
    v["alerts.low_quote_threshold"] = 0.7
    assert alarm_page.is_active("low_quote", v, ())


def test_summary_lists_active_kinds_and_channels() -> None:
    a = config.AlertConfig(
        off_kinds=("never_rt",),
        watched_lines=(WatchedLine("Bus 4 · VGO", 45, 2, True, False),),
    )
    rows = {r["Alarm"]: r for r in alarm_page.overview_rows(Config(stops=(), alerts=a))}
    assert rows["Keine Echtzeit an allen Haltestellen"] == {
        "Alarm": "Keine Echtzeit an allen Haltestellen",
        "aktiv": "ja",
        "wann": "nach 15 min",
        "Mail": "✓",
        "Teams": "✓",
    }
    assert (rows["Ausfall Echtzeit Betreiber"]["Mail"], rows["Ausfall Echtzeit Betreiber"]["Teams"]) == (
        "",
        "",
    )
    assert rows["Ausfall Echtzeit Linie"]["wann"] == "1 Linie überwacht"
    order = [r["aktiv"] for r in alarm_page.overview_rows(Config(stops=(), alerts=a))]
    assert order == sorted(order, key=lambda x: x == "aus")  # abgeschaltete zuletzt
    off = {k for k, r in rows.items() if r["aktiv"] == "aus"}
    assert {"Quote niedrig", "Nie Echtzeit (Anbindung fehlt?)"} <= off


# --- Bedienung im Browser-Test ---


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_page_has_tabs_cards_and_summary(cfg: Config) -> None:
    at = _app()
    assert not at.exception, at.exception
    assert [t.label for t in at.tabs] == ["Alarme", "Meldewege", "Messbetrieb", "Protokoll"]
    md = " ".join(m.value for m in [*at.markdown, *at.caption])
    assert "Kurzübersicht" in md and "Das Echtzeitsystem liefert" not in md  # Erklärung hinter „?“
    assert any("Das Echtzeitsystem liefert" in (m.proto.help or "") for m in at.markdown)
    assert "Alarm" in at.dataframe[0].value.columns  # Kurzübersicht als Tabelle
    assert any(e.label.startswith("Hinweise zur Datenqualität") for e in at.expander)
    # Quote niedrig ist aus (Schwelle 0): Feld ausgegraut, mit sinnvollem Wert statt 0
    assert not at.checkbox(key="on_low_quote").value
    assert at.number_input(key="set_alerts.low_quote_threshold").disabled
    assert (at.number_input(key="set_alerts.low_quote_threshold").value or 0) > 0
    assert not at.number_input(key="set_alerts.no_rt_all_minutes").disabled


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_switching_on_and_off(cfg: Config) -> None:
    at = _app()
    # Quote niedrig einschalten: Feld wird frei, gespeichert wird der angezeigte Wert
    at.checkbox(key="on_low_quote").check().run()
    assert not at.number_input(key="set_alerts.low_quote_threshold").disabled
    at.number_input(key="set_alerts.low_quote_threshold").set_value(65).run()
    assert any("1 ungespeicherte Änderung" in w.value for w in at.warning)
    at.button(key=SAVE).click().run()
    assert not at.exception, at.exception
    assert _stored() == {"alerts.low_quote_threshold": 0.65}  # nicht in off_kinds, also kein Eintrag dort
    assert not any("ungespeichert" in w.value for w in at.warning)

    # Keine Echtzeit an Haltestelle ausschalten: über die Alarmarten, die Minuten bleiben unverändert
    at.checkbox(key="on_no_rt_stop").uncheck().run()
    assert at.number_input(key="set_alerts.no_rt_stop_minutes").disabled
    at.button(key=SAVE).click().run()
    stored = _stored()
    assert stored["alerts.off_kinds"] == ("no_rt_stop",) and "alerts.no_rt_stop_minutes" not in stored


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_saving_unchanged_page_changes_nothing(cfg: Config) -> None:
    """Quote niedrig ist über Schwelle 0 aus: Speichern ohne Änderung schreibt nichts (kein off_kinds)."""
    at = _app()
    assert not any("ungespeichert" in w.value for w in at.warning)
    at.button(key=SAVE).click().run()
    assert any("Keine Änderung" in s.value for s in at.success)
    assert _stored() == {}


@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_reset_needs_confirmation(cfg: Config) -> None:
    with db.opened(Path(os.environ["RMV_MONITOR_DB"])) as conn:
        settings.set_value(conn, "alerts.no_rt_all_minutes", 20, datetime.now(TZ))
    at = _app()
    assert at.button(key="reset_settings").disabled
    at.checkbox(key="reset_confirm").check().run()
    at.button(key="reset_settings").click().run()
    assert _stored() == {}
