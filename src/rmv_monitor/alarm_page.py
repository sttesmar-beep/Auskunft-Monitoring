"""Dashboard-Seite „Alarme & Benachrichtigung“.

Aufbau: Kurzübersicht (Tabelle), dann Reiter Alarme (je Alarmart eine Karte mit Erklärung hinter „?“,
Regel als Satz und den eigenen Werten, in drei Gruppen) · Meldewege (Mail/Teams, Empfänger, Tests) ·
Messbetrieb (Takt, Betriebszeit) · Protokoll (Änderungen, Zurücksetzen mit Bestätigung).

„aktiv“ ist der einzige Ausschalter. Regeln, die in monitor.toml über 0 abgeschaltet sind, erscheinen als
„nicht aktiv“; beim Einschalten wird ein sinnvoller Wert vorgeschlagen. Gespeichert wird über
settings.save_form (alles oder nichts, Änderungsprotokoll) – das Verhalten der Alarme ändert sich nicht.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from functools import partial
from typing import Any

import streamlit as st

from rmv_monitor import alerts, cache, config, mailer, metrics, settings, stops, teams, ui

# --- Inhalt (ohne Streamlit, getestet) ---


def _p(share: float) -> str:
    return f"{round(share * 100)} %"


@dataclass(frozen=True)
class Card:
    kind: str
    meaning: str  # was der Alarm bedeutet / was zu tun ist
    fields: tuple[str, ...] = ()  # zugehörige Einstellungen (Reihenfolge = Anzeige)


@dataclass(frozen=True)
class Group:
    title: str
    intro: str
    cards: tuple[Card, ...]
    folded: bool = False  # eingeklappt (selten gebraucht)


GROUPS: tuple[Group, ...] = (
    Group(
        "Echtzeitsystem",
        "Die eigentliche Aufgabe: Kommt die Echtzeit beim Fahrgast in der RMV-Auskunft an?",
        (
            Card(
                "no_rt_all",
                "Das Echtzeitsystem liefert offenbar gar nichts mehr. Wichtigster Alarm – das Echtzeitsystem "
                "im Hintergrund prüfen.",
                ("alerts.no_rt_all_minutes",),
            ),
            Card(
                "no_rt_stop",
                "An einer Haltestelle kommt keine Echtzeit an, die anderen sind in Ordnung – z. B. ist die "
                "Anbindung dieser Haltestelle oder der dort fahrenden Betreiber gestört.",
                ("alerts.no_rt_stop_minutes",),
            ),
            Card(
                "outage",
                "Ein Verkehrsunternehmen liefert keine Echtzeit mehr – an keiner Haltestelle, an der es "
                "fährt. "
                "Betreiber, die ohnehin selten Prognosen liefern, lösen den Alarm nicht aus.",
                (
                    "alerts.outage_window_min",
                    "alerts.outage_min_trips",
                    "alerts.outage_baseline_quote",
                    "alerts.outage_baseline_days",
                    "alerts.outage_baseline_min_trips",
                ),
            ),
            Card(
                "outage_line",
                "Wie beim Betreiber, aber für einzelne wichtige Linien, die du unten ausdrücklich überwachst "
                "– "
                "je Linie mit eigenen Werten, Meldewegen und Uhrzeit.",
            ),
        ),
    ),
    Group(
        "Messung",
        "Funktioniert der Monitor selbst? Solange einer dieser Alarme aktiv ist, sind die Zahlen der "
        "Übersicht "
        "für die betroffenen Haltestellen nicht verlässlich.",
        (
            Card(
                "collector",
                "An einer Haltestelle wird gerade nichts gemessen: rmv.de antwortet nicht oder die Seite "
                "lässt "
                "sich nicht bedienen (Zeitüberschreitung, Sperre, geänderte Seite).",
                ("alerts.collector_failed_runs",),
            ),
            Card(
                "implausible",
                "Die Messung läuft, aber die Ergebnisse sehen falsch aus – vielleicht hat rmv.de die "
                "Auskunft "
                "geändert und es wird nur noch ein Teil der Abfahrten erkannt.",
                ("alerts.implausible_runs", "alerts.implausible_min_share"),
            ),
            Card(
                "slow_cycle",
                "Zu viele Haltestellen für den Messtakt: Eine Runde über alle Haltestellen passt bald nicht "
                "mehr in den Takt, Messungen würden sich verschieben.",
                ("alerts.slow_cycle_share",),
            ),
            Card(
                "direct",
                "Mischbetrieb: Die direkte Abfrage klappt nicht (z. B. hat rmv.de die Schnittstelle "
                "geändert). "
                "Gemessen wird weiter – alle Haltestellen im Browser, die Runde dauert dann länger.",
            ),
            Card(
                "webapp",
                "Mischbetrieb: Die RMV-Auskunft zeigt Fahrgästen im Browser keine Abfahrtstafel, obwohl die "
                "Daten dahinter abrufbar sind – Fehler in der Web-App.",
            ),
        ),
    ),
    Group(
        "Hinweise zur Datenqualität",
        "Für Auswertungen und Rückfragen bei Betreibern – kein akuter Handlungsbedarf, standardmäßig nicht "
        "per Mail.",
        (
            Card(
                "low_quote",
                "Die Echtzeitquote über alle Haltestellen ist niedrig, obwohl grundsätzlich Echtzeit "
                "ankommt. "
                "Standardmäßig aus, weil die normale Quote je nach Haltestellen sehr unterschiedlich ist.",
                ("alerts.low_quote_threshold", "alerts.low_quote_window_min", "alerts.low_quote_min_trips"),
            ),
            Card(
                "never_rt",
                "Eine Linie hatte noch nie eine Prognose – vermutlich ist sie gar nicht an das "
                "Echtzeitsystem "
                "angebunden.",
                ("alerts.never_rt_days", "alerts.never_rt_min_trips"),
            ),
            Card(
                "always_on_time",
                "Eine Linie zeigt zwar Prognosen, aber immer exakt die Sollzeit – das sieht nach Platzhalter "
                "statt echter Fahrzeugortung aus.",
                ("alerts.always_on_time_days", "alerts.always_on_time_min_trips"),
            ),
            Card(
                "gap_rt",
                "Ein Betreiber oder eine Linie, die als „bekannt ohne Echtzeit“ markiert ist, zeigt doch "
                "Prognosen – Markierung prüfen (Abdeckung → Lücken).",
            ),
        ),
        folded=True,
    ),
)
CARDS = {c.kind: c for g in GROUPS for c in g.cards}
CHANNEL_FIELDS = ("alerts.reminder_hours",)  # unter „Meldewege“

# Bei diesen Regeln bedeutet der Wert 0 „aus“ (monitor.toml); im Dashboard schaltet „aktiv“.
ZERO_OFF = {
    "no_rt_all": "alerts.no_rt_all_minutes",
    "no_rt_stop": "alerts.no_rt_stop_minutes",
    "low_quote": "alerts.low_quote_threshold",
    "always_on_time": "alerts.always_on_time_days",
    "implausible": "alerts.implausible_runs",
    "slow_cycle": "alerts.slow_cycle_share",
}
# Vorschlag beim Einschalten einer über 0 abgeschalteten Regel
ON_DEFAULTS: dict[str, Any] = {
    "alerts.no_rt_all_minutes": 15,
    "alerts.no_rt_stop_minutes": 15,
    "alerts.low_quote_threshold": 0.6,
    "alerts.always_on_time_days": 3,
    "alerts.implausible_runs": 3,
    "alerts.slow_cycle_share": 0.8,
}

SHORT_LABELS = {
    "alerts.no_rt_all_minutes": "Minuten ohne Prognose",
    "alerts.no_rt_stop_minutes": "Minuten ohne Prognose",
    "alerts.collector_failed_runs": "Messungen in Folge",
    "alerts.outage_window_min": "Minuten ohne Prognose",
    "alerts.outage_min_trips": "mindestens Fahrten",
    "alerts.outage_baseline_quote": "sonst mindestens Quote (%)",
    "alerts.outage_baseline_days": "Vergleich über Tage",
    "alerts.outage_baseline_min_trips": "Vergleich: mindestens Fahrten",
    "alerts.low_quote_threshold": "Schwelle (%)",
    "alerts.low_quote_window_min": "Zeitfenster (min)",
    "alerts.low_quote_min_trips": "mindestens Fahrten",
    "alerts.never_rt_days": "Tage",
    "alerts.never_rt_min_trips": "mindestens Fahrten",
    "alerts.always_on_time_days": "Tage",
    "alerts.always_on_time_min_trips": "mindestens Fahrten",
    "alerts.implausible_runs": "Messungen in Folge",
    "alerts.implausible_min_share": "weniger als (%) des Üblichen",
    "alerts.slow_cycle_share": "Anteil des Messtakts (%)",
    "alerts.reminder_hours": "Erinnerung an aktive Alarme nach Stunden",
}

_RULES: dict[str, Callable[[dict[str, Any], int], str]] = {
    "no_rt_all": lambda v, _i: (
        f"Alarm, wenn an **allen** abgefragten Haltestellen (mindestens 2) **{v['alerts.no_rt_all_minutes']} "
        "min** "
        "lang keine einzige Prognose angezeigt wird. Er endet erst, wenn wieder eine Prognose kommt."
    ),
    "no_rt_stop": lambda v, _i: (
        f"Alarm je Haltestelle, wenn ihre Tafel **{v['alerts.no_rt_stop_minutes']} min** lang Abfahrten, "
        "aber "
        "keine einzige Prognose zeigt. Gestörte Messungen zählen weder dafür noch dagegen."
    ),
    "outage": lambda v, _i: (
        f"Alarm, wenn ein Betreiber an **allen** Haltestellen **{v['alerts.outage_window_min']} min** lang "
        "keine "
        f"Prognose hatte, bei mindestens **{v['alerts.outage_min_trips']} Fahrten** in dieser Zeit – nur, "
        "wenn er "
        f"in den **{v['alerts.outage_baseline_days']} Tagen** davor mindestens "
        f"**{_p(v['alerts.outage_baseline_quote'])}** Echtzeitquote hatte (bei mindestens "
        f"**{v['alerts.outage_baseline_min_trips']} Fahrten**)."
    ),
    "outage_line": lambda _v, _i: (
        "Alarm je überwachter Linie, wenn sie an allen Haltestellen so lange keine Prognose hatte, wie bei "
        "der "
        "Linie eingestellt. Mail/Teams und Uhrzeit stellst du je Linie ein."
    ),
    "collector": lambda v, _i: (
        f"Alarm, wenn an einer Haltestelle **{v['alerts.collector_failed_runs']} Messungen in Folge** "
        "fehlschlagen."
    ),
    "implausible": lambda v, _i: (
        f"Alarm, wenn **{v['alerts.implausible_runs']} Messungen in Folge** nur über den Ersatzweg (Text der "
        f"Seite) liefen oder weniger als **{_p(v['alerts.implausible_min_share'])}** der um diese Uhrzeit "
        "üblichen Abfahrten zeigten."
    ),
    "slow_cycle": lambda v, interval: (
        f"Alarm, wenn eine Messrunde länger dauert als **{_p(v['alerts.slow_cycle_share'])}** des Messtakts "
        "– "
        f"bei {interval} min Takt also **{v['alerts.slow_cycle_share'] * interval:g} min**."
    ),
    "direct": lambda v, _i: (
        f"Alarm, wenn **{v['alerts.collector_failed_runs']} Messrunden in Folge** ganz im Browser liefen, "
        "weil "
        "die direkte Abfrage nicht klappte (gleiche Zahl wie bei „Erfassung gestört“). Nur im Mischbetrieb."
    ),
    "webapp": lambda v, _i: (
        f"Alarm, wenn die Stichprobe im Browser **{v['alerts.collector_failed_runs']} Messrunden in Folge** "
        "keine einzige Tafel zeigte (gleiche Zahl wie bei „Erfassung gestört“). Nur im Mischbetrieb."
    ),
    "low_quote": lambda v, _i: (
        f"Alarm, wenn die Gesamtquote der letzten **{v['alerts.low_quote_window_min']} min** unter "
        f"**{_p(v['alerts.low_quote_threshold'])}** liegt (bei mindestens "
        f"**{v['alerts.low_quote_min_trips']} "
        "Fahrten**)."
    ),
    "never_rt": lambda v, _i: (
        f"Alarm je Linie, wenn sie in den letzten **{v['alerts.never_rt_days']} Tagen** bei mindestens "
        f"**{v['alerts.never_rt_min_trips']} Fahrten** keine einzige Prognose hatte. Neue Linien und "
        "Haltestellen erst, wenn sie so lange beobachtet werden."
    ),
    "always_on_time": lambda v, _i: (
        f"Alarm je Linie, wenn in den letzten **{v['alerts.always_on_time_days']} Tagen** alle ihre "
        "mindestens "
        f"**{v['alerts.always_on_time_min_trips']} Fahrten** mit Prognose genau 0 min Abweichung hatten "
        "(ebenfalls erst nach so langer Beobachtung)."
    ),
    "gap_rt": lambda _v, _i: (
        f"Hinweis je bekannter Lücke, wenn in den letzten **24 h** mindestens "
        f"**{alerts.GAP_RT_MIN_TRIPS} Fahrten** eine Prognose hatten."
    ),
}


def rule_text(kind: str, values: dict[str, Any], interval_min: int) -> str:
    """Regel als Satz mit den (eingegebenen) Werten, Zahlen fett."""
    return _RULES[kind](values, interval_min)


def is_active(kind: str, values: dict[str, Any], off_kinds: tuple[str, ...] | list[str]) -> bool:
    """Aktiv = nicht abgeschaltet und (falls die Regel über 0 abschaltbar ist) Wert über 0."""
    zero = ZERO_OFF.get(kind)
    return kind not in off_kinds and (zero is None or values[zero] > 0)


_WHEN: dict[str, Callable[[config.AlertConfig], str]] = {
    "no_rt_all": lambda a: f"nach {a.no_rt_all_minutes} min",
    "no_rt_stop": lambda a: f"nach {a.no_rt_stop_minutes} min",
    "outage": lambda a: f"nach {a.outage_window_min} min",
    "collector": lambda a: f"nach {a.collector_failed_runs} Fehlversuchen",
    "implausible": lambda a: f"nach {a.implausible_runs} Messungen",
    "slow_cycle": lambda a: f"über {_p(a.slow_cycle_share)} des Takts",
    "direct": lambda a: f"nach {a.collector_failed_runs} Runden im Browser",
    "webapp": lambda a: f"nach {a.collector_failed_runs} Runden ohne Tafel",
    "low_quote": lambda a: f"unter {_p(a.low_quote_threshold)}",
    "never_rt": lambda a: f"{a.never_rt_days} Tage ohne Prognose",
    "always_on_time": lambda a: f"{a.always_on_time_days} Tage nur Sollzeit",
    "gap_rt": lambda _a: f"ab {alerts.GAP_RT_MIN_TRIPS} Fahrten mit Prognose in 24 h",
}


def overview_rows(cfg: config.Config) -> list[dict[str, str]]:
    """Kurzübersicht als Tabelle: je Alarmart aktiv, wann und wohin; abgeschaltete zuletzt."""
    a = cfg.alerts
    values = settings.current_values(cfg)
    on_rows, off_rows = [], []
    for g in GROUPS:
        for c in g.cards:
            label = alerts.KIND_LABELS[c.kind]
            if not is_active(c.kind, values, a.off_kinds):
                off_rows.append({"Alarm": label, "aktiv": "aus", "wann": "–", "Mail": "", "Teams": ""})
            elif c.kind == "outage_line":
                n = len(a.watched_lines)
                when = f"{n} Linie{'' if n == 1 else 'n'} überwacht" if n else "keine Linie überwacht"
                on_rows.append(
                    {"Alarm": label, "aktiv": "ja", "wann": when, "Mail": "je Linie", "Teams": "je Linie"}
                )
            else:
                on_rows.append(
                    {
                        "Alarm": label,
                        "aktiv": "ja",
                        "wann": _WHEN[c.kind](a),
                        "Mail": "✓" if c.kind in a.mail_kinds else "",
                        "Teams": "✓" if c.kind in a.teams_kinds else "",
                    }
                )
    return on_rows + off_rows


# --- Streamlit ---

SETTINGS_MSG = "settings_msg"
_WIDGET_PREFIXES = ("set_", "on_", "mail_", "teams_", "watch_")
WATCH_KEY = "alerts.watched_lines"


def _flash(kind: str, text: str) -> None:
    st.session_state[SETTINGS_MSG] = (kind, text)


def _forget_form_values() -> None:
    """Felder nach Speichern/Zurücksetzen mit den gespeicherten Werten neu aufbauen."""
    for key in list(st.session_state):
        if str(key).startswith(_WIDGET_PREFIXES):
            del st.session_state[key]


def _safe(exc: Exception, secret: str) -> str:
    """Fehlertext ohne die geheime Webhook-Adresse."""
    return f"{type(exc).__name__}: {exc}".replace(secret, "(Webhook-Adresse)")


def _number(key: str, current: Any, disabled: bool = False, positive: bool = False) -> Any:
    """Zahlenfeld mit kurzer Beschriftung; Anteile in Prozent, zurück als Anteil (0–1)."""
    spec = settings.BY_KEY[key]
    label = SHORT_LABELS.get(key, spec.label)
    if spec.kind == "pct":
        lo = 1 if positive else 0
        pct = st.number_input(
            label, lo, 100, max(round(current * 100), lo), step=1, key=f"set_{key}", disabled=disabled
        )
        return current if pct == round(current * 100) else round(pct / 100, 4)  # unverändert: exakt
    lo = max(spec.lo, 1) if positive else spec.lo
    return st.number_input(
        label,
        min_value=min(lo, current) if not positive else lo,  # die Datei darf z. B. einen kürzeren Takt haben
        max_value=max(spec.hi, current),
        value=max(current, lo) if positive else current,
        step=1,
        key=f"set_{key}",
        disabled=disabled,
    )


def _card(card: Card, current: dict[str, Any], a: config.AlertConfig, interval: int) -> dict[str, Any]:
    """Eine Karte; liefert die eingegebenen Werte der Karte und den Zustand der Schalter."""
    kind = card.kind
    per_line = kind == "outage_line"
    out: dict[str, Any] = {}
    with st.container(border=True):
        c1, c2, c3, c4 = st.columns([5, 1, 1, 1])
        c1.markdown(f"**{alerts.KIND_LABELS[kind]}**", help=card.meaning)
        on = c2.checkbox("aktiv", value=is_active(kind, current, a.off_kinds), key=f"on_{kind}")
        hint = "je Linie bei der Linie einstellen" if per_line else None
        out["mail"] = c3.checkbox(
            "Mail",
            value=kind in a.mail_kinds and not per_line,
            key=f"mail_{kind}",
            disabled=per_line,
            help=hint,
        )
        out["teams"] = c4.checkbox(
            "Teams",
            value=kind in a.teams_kinds and not per_line,
            key=f"teams_{kind}",
            disabled=per_line,
            help=hint,
        )
        out["on"] = on
        shown = dict(current)
        if card.fields:
            cols = st.columns(3)
            for i, key in enumerate(card.fields):
                positive = key in ON_DEFAULTS
                value = current[key] if not (positive and current[key] <= 0) else ON_DEFAULTS[key]
                with cols[i % len(cols)]:
                    shown[key] = out[key] = _number(key, value, disabled=not on, positive=positive)
        st.markdown(rule_text(kind, shown, interval) if on else "_Nicht aktiv – es wird nicht gemeldet._")
    return out


def _pending(values: dict[str, Any], current: dict[str, Any]) -> int:
    return sum(1 for k, v in values.items() if _norm(v) != _norm(current[k]))


def _norm(v: Any) -> Any:
    """Listen von Alarmarten ohne Reihenfolge vergleichen."""
    return frozenset(v) if isinstance(v, list | tuple) else v


def _alarm_values(cards: dict[str, dict[str, Any]], current: dict[str, Any]) -> dict[str, Any]:
    """Eingaben → Einstellungen. Ausgeschaltet: Werte bleiben, Alarmart in off_kinds – außer die Regel ist
    schon über 0 aus (keine Scheinänderung)."""
    values: dict[str, Any] = {}
    off = []
    for kind in config.ALERT_KINDS:
        got = cards[kind]
        zero = ZERO_OFF.get(kind)
        if got["on"]:
            values.update({k: v for k, v in got.items() if k.startswith("alerts.")})
        elif not (zero and current[zero] <= 0):
            off.append(kind)
    values["alerts.off_kinds"] = off
    values["alerts.mail_kinds"] = [k for k in config.ALERT_KINDS if cards[k]["mail"]]
    values["alerts.teams_kinds"] = [k for k in config.ALERT_KINDS if cards[k]["teams"]]
    return values


def _save(conn: sqlite3.Connection, file_cfg: config.Config, values: dict[str, Any], now: datetime) -> None:
    try:
        changed = settings.save_form(conn, file_cfg, values, now, file_mail=config.mail_config())
    except settings.SettingError as exc:
        _flash("error", f"Nicht gespeichert: {exc}")
    else:
        n = len(changed)
        _flash(
            "success", "Keine Änderung." if not n else f"{n} Einstellung{'en' if n != 1 else ''} gespeichert."
        )
        _forget_form_values()
    st.rerun()


def render(conn: sqlite3.Connection, file_cfg: config.Config, now: datetime) -> None:
    msg = st.session_state.pop(SETTINGS_MSG, None)
    eff = settings.apply(conn, file_cfg)
    mail = settings.mail_config(conn, config.mail_config())
    current = settings.current_values(eff, mail)
    st.subheader("Alarme & Benachrichtigung")
    if msg:
        {"success": st.success, "error": st.error}[msg[0]](msg[1])
    st.markdown("**Kurzübersicht – was wird wann wohin gemeldet**")
    ui.table(overview_rows(eff))
    tab_alarms, tab_ways, tab_schedule, tab_log = st.tabs(["Alarme", "Meldewege", "Messbetrieb", "Protokoll"])
    with tab_alarms:
        _alarms_tab(conn, file_cfg, eff, current, now)
    with tab_ways:
        _channels_tab(conn, file_cfg, eff, mail, current, now)
    with tab_schedule:
        _schedule_tab(conn, file_cfg, current, now)
    with tab_log:
        _log_tab(conn, file_cfg, now)


def _alarms_tab(
    conn: sqlite3.Connection,
    file_cfg: config.Config,
    eff: config.Config,
    current: dict[str, Any],
    now: datetime,
) -> None:
    pending = st.empty()
    st.caption(
        "Je Alarmart: „aktiv“ schaltet die Regel ein oder aus, „Mail“/„Teams“ legt den Meldeweg fest (aktive "
        "Alarme stehen immer auch in der Übersicht). Änderungen gelten erst nach „Alarme speichern“ unten."
    )
    interval = eff.schedule.interval_min
    cards: dict[str, dict[str, Any]] = {}
    for g in GROUPS:
        box = (
            st.expander(f"{g.title} ({len(g.cards)} Alarmarten)", expanded=False)
            if g.folded
            else st.container()
        )
        with box:
            if not g.folded:
                st.markdown(f"#### {g.title}")
            st.caption(g.intro)
            for c in g.cards:
                cards[c.kind] = _card(c, current, eff.alerts, interval)
                if c.kind == "outage_line":
                    watched_lines(conn, eff, now)
    values = _alarm_values(cards, current)
    n = _pending(values, current)
    if n:
        pending.warning(f"{n} ungespeicherte Änderung{'en' if n != 1 else ''} – unten „Alarme speichern“.")
    if st.button("Alarme speichern", key="save_alarms", type="primary"):
        _save(conn, file_cfg, values, now)


def _channels_tab(
    conn: sqlite3.Connection,
    file_cfg: config.Config,
    eff: config.Config,
    mail: config.MailConfig,
    current: dict[str, Any],
    now: datetime,
) -> None:
    if not (mail.host and mail.sender):
        st.warning(
            "Mailversand nicht eingerichtet: SMTP-Zugang in /etc/rmv-monitor/monitor.env eintragen "
            "(siehe docs/betrieb.md). Bis dahin stehen Alarme nur hier im Dashboard."
        )
    elif not mail.recipients:
        st.warning("Keine Mail-Empfänger eingetragen – unten eintragen.")
    else:
        st.info(f"Mailversand über {mail.host}:{mail.port} an {len(mail.recipients)} Empfänger.")
    teams_url = config.teams_url()
    if teams_url:
        st.info("Teams ist eingerichtet (Kanal-Webhook aus monitor.env).")
    else:
        st.info(
            "Teams nicht eingerichtet: TEAMS_WEBHOOK_URL in /etc/rmv-monitor/monitor.env eintragen "
            "(siehe docs/betrieb.md)."
        )
    with st.form("channel_settings"):
        values: dict[str, Any] = {}
        values["mail.recipients"] = st.text_input(
            "Mail-Empfänger, mit Komma getrennt (leer = MAIL_TO aus monitor.env)",
            value=", ".join(current["mail.recipients"]),
            key="set_mail.recipients",
        )
        c1, _c2 = st.columns([1, 2])
        with c1:
            values["alerts.reminder_hours"] = _number(
                "alerts.reminder_hours", current["alerts.reminder_hours"]
            )
        st.caption(
            "Ein Alarm wird einmal gemeldet, solange er besteht nach dieser Zeit erinnert und als „behoben“ "
            "gemeldet – die OK-Meldung nur auf den Wegen, über die der Alarm ging."
        )
        if st.form_submit_button("Meldewege speichern"):
            _save(conn, file_cfg, values, now)

    st.markdown("**Ausprobieren**")
    c1, c2, c3 = st.columns(3)
    if c1.button("Testmail senden", key="test_mail"):
        if not mail.configured:
            _flash("error", "Mailversand nicht eingerichtet (SMTP-Zugang oder Empfänger fehlen).")
        else:
            try:
                mailer.send_mail(
                    mail,
                    "[RMV-Monitor] Testmail",
                    "Diese Testmail aus dem Dashboard bestätigt, dass der Mailversand funktioniert.",
                )
            except Exception as exc:  # Meldung des Mailservers anzeigen (enthält kein Passwort)
                _flash("error", f"Testmail fehlgeschlagen: {type(exc).__name__}: {exc}")
            else:
                _flash("success", f"Testmail gesendet an {len(mail.recipients)} Empfänger.")
        st.rerun()
    if c2.button("Testnachricht an Teams", key="test_teams"):
        if not teams_url:
            _flash("error", "Teams nicht eingerichtet: TEAMS_WEBHOOK_URL in monitor.env eintragen.")
        else:
            try:
                teams.send_teams(
                    teams_url,
                    "[RMV-Monitor] Testnachricht",
                    "Testnachricht aus dem Dashboard: Meldungen kommen in diesem Kanal an.",
                )
            except Exception as exc:
                _flash("error", f"Teams-Nachricht fehlgeschlagen: {_safe(exc, teams_url)}")
            else:
                _flash("success", "Testnachricht an Teams gesendet.")
        st.rerun()
    if c3.button(
        "Probealarm senden",
        key="probe_alarm",
        help="Schickt „Keine Echtzeit an allen Haltestellen“ und die OK-Meldung dazu, als PROBE markiert "
        "(per Mail und Teams, soweit eingerichtet). Der Alarmzustand bleibt unberührt.",
    ):
        _probe(conn, eff, mail, teams_url, now)
    st.caption(
        "Testmail/Testnachricht: kommt der Meldeweg an? Probealarm: so sieht ein echter Alarm samt "
        "OK-Meldung "
        "aus (Betreff mit PROBE)."
    )


def _probe(
    conn: sqlite3.Connection, eff: config.Config, mail: config.MailConfig, teams_url: str, now: datetime
) -> None:
    if not (mail.configured or teams_url):
        _flash("error", "Weder Mail (SMTP-Zugang/Empfänger) noch Teams eingerichtet.")
        st.rerun()
    n_stops = len(stops.effective(conn, eff, sync=False)[0].stops)
    probe = alerts.probe_mails(n_stops, eff.alerts.no_rt_all_minutes, now, eff.tz)
    done: list[str] = []
    errors: list[str] = []
    if mail.configured:
        try:
            for subject, body in probe:
                mailer.send_mail(mail, subject, body)
            done.append(f"2 Mails an {len(mail.recipients)} Empfänger")
        except Exception as exc:  # Meldung des Mailservers anzeigen (enthält kein Passwort)
            errors.append(f"Mail: {type(exc).__name__}: {exc}")
    if teams_url:
        try:
            for subject, body in probe:
                teams.send_teams(teams_url, subject, body)
            done.append("2 Teams-Nachrichten")
        except Exception as exc:
            errors.append(f"Teams: {_safe(exc, teams_url)}")
    if errors:
        _flash("error", "Probealarm fehlgeschlagen – " + "; ".join(errors))
    else:
        _flash("success", "Probealarm gesendet (" + ", ".join(done) + ").")
    st.rerun()


def _schedule_tab(
    conn: sqlite3.Connection, file_cfg: config.Config, current: dict[str, Any], now: datetime
) -> None:
    st.caption(
        "Wie oft und wann gemessen wird. Wie lange eine Messrunde dauert und wie viele Haltestellen noch "
        "passen, zeigt die Kachel „Messrunde“ in der Übersicht."
    )
    with st.form("schedule_settings"):
        values: dict[str, Any] = {}
        c1, c2, c3 = st.columns(3)
        with c1:
            values["schedule.interval_min"] = st.number_input(
                "Messtakt in Minuten",
                min_value=min(10, current["schedule.interval_min"]),
                max_value=max(240, current["schedule.interval_min"]),
                value=current["schedule.interval_min"],
                step=1,
                key="set_schedule.interval_min",
            )
        values["schedule.start"] = c2.time_input(
            "Betriebszeit von", current["schedule.start"], step=300, key="set_schedule.start"
        )
        values["schedule.end"] = c3.time_input(
            "Betriebszeit bis", current["schedule.end"], step=300, key="set_schedule.end"
        )
        values["schedule.weekdays"] = st.multiselect(
            "Wochentage",
            list(settings.WEEKDAYS),
            default=list(current["schedule.weekdays"]),
            format_func=lambda d: settings.WEEKDAYS[d],
            key="set_schedule.weekdays",
        )
        values["schedule.parallel"] = st.radio(
            "Gleichzeitige Abfragen",
            list(range(1, config.MAX_PARALLEL + 1)),
            index=min(current["schedule.parallel"], config.MAX_PARALLEL) - 1,
            format_func=lambda n: "1 – nacheinander" if n == 1 else f"{n} – versetzt gleichzeitig",
            horizontal=True,
            key="set_schedule.parallel",
            help="Bei 2 misst ein zweiter Browser gleichzeitig. Browserstart, Seite laden und Cookie-Dialog "
            "macht immer nur einer, Suche und Warten laufen gleichzeitig. Die Runde wird kürzer, braucht "
            "aber etwa 300 MB mehr Arbeitsspeicher und fragt rmv.de dichter ab.",
        )
        d1, d2 = st.columns(2)
        values["schedule.direct_query"] = d1.radio(
            "Abfrage",
            [True, False],
            index=0 if current["schedule.direct_query"] else 1,
            format_func=lambda on: (
                "Mischbetrieb – Stichprobe im Browser, übrige direkt" if on else "nur Browser"
            ),
            key="set_schedule.direct_query",
            help="Mischbetrieb: Je Runde misst der Browser einige Haltestellen wie ein Fahrgast (reihum), "
            "alle anderen fragt der Collector direkt bei der Auskunft ab – dieselben Daten, die die Web-App "
            "bekommt, "
            "in 0,2 s statt rund 18 s. Klappt die direkte Abfrage nicht, misst er automatisch im Browser "
            "(Alarm „Direktabfrage gestört“). „nur Browser“: alle Haltestellen wie bis Dezember 2026.",
        )
        values["schedule.browser_sample"] = d2.number_input(
            "Stichprobe im Browser je Runde",
            min_value=1,
            max_value=config.MAX_BROWSER_SAMPLE,
            value=current["schedule.browser_sample"],
            step=1,
            key="set_schedule.browser_sample",
            help="So viele Haltestellen misst der Browser je Runde (reihum, jede kommt regelmäßig dran). Sie "
            "prüfen die Endkundensicht (Alarm „Web-App gestört“) und die direkte Abfrage. Nur im "
            "Mischbetrieb.",
        )
        values["schedule.keep_days"] = st.number_input(
            "Messdaten aufbewahren (Tage, 0 = unbegrenzt)",
            min_value=0,
            max_value=3650,
            value=current["schedule.keep_days"],
            step=10,
            key="set_schedule.keep_days",
            help=f"Ältere Messungen löscht der Collector jede Nacht ab 3 Uhr. 0 oder mindestens "
            f"{config.KEEP_DAYS_MIN} Tage (Alarme vergleichen mit bis zu {config.ALERT_DAYS_MAX} Tagen). Je "
            "Tag Aufbewahrung braucht die Datenbank bei rund 80 Haltestellen etwa 120 MB; ältere Zeiträume "
            "sind danach im "
            "Dashboard nicht mehr auswertbar.",
        )
        st.caption("Messtakt im Dashboard mindestens 10 min (Last auf rmv.de). Gilt ab dem nächsten Takt.")
        if st.form_submit_button("Messbetrieb speichern"):
            _save(conn, file_cfg, values, now)


def _log_tab(conn: sqlite3.Connection, file_cfg: config.Config, now: datetime) -> None:
    history = settings.history(conn)
    if history:
        ui.table(
            [
                {
                    "Zeit": e.ts.astimezone(file_cfg.tz).strftime("%d.%m.%Y %H:%M"),
                    "Einstellung": e.label,
                    "vorher": e.old,
                    "nachher": e.new,
                }
                for e in history
            ],
        )
    else:
        st.caption("Noch keine Änderungen – es gilt monitor.toml.")
    st.markdown("**Alle Einstellungen auf Standard zurücksetzen**")
    st.caption(
        "Löscht alle im Dashboard gespeicherten Einstellungen (Alarme, Meldewege, Messbetrieb, überwachte "
        "Linien); danach gilt wieder /etc/rmv-monitor/monitor.toml. Das Protokoll bleibt."
    )
    sure = st.checkbox("Ja, alle Einstellungen zurücksetzen", key="reset_confirm")
    if st.button("Zurücksetzen", key="reset_settings", disabled=not sure):
        n = settings.reset_all(conn, now)
        _forget_form_values()
        st.session_state.pop("reset_confirm", None)
        _flash("success", f"{n} Einstellungen zurückgesetzt – es gilt monitor.toml.")
        st.rerun()


# --- Überwachte Linien (in der Karte „Ausfall Echtzeit Linie“) ---


def _save_watch(conn: sqlite3.Connection, lines: list[config.WatchedLine], now: datetime, text: str) -> None:
    try:
        if lines:
            settings.set_value(conn, WATCH_KEY, lines, now)
        else:
            settings.reset(conn, WATCH_KEY, now)
    except settings.SettingError as exc:
        _flash("error", f"Nicht gespeichert: {exc}")
    else:
        _flash("success", text)
        _forget_form_values()


def watched_lines(conn: sqlite3.Connection, eff: config.Config, now: datetime) -> None:
    """Linien-Alarme nur für ausdrücklich überwachte Linien, je Linie eigene Werte (sofort gespeichert)."""
    with st.container(border=True):
        st.markdown("**Überwachte Linien** (Änderungen hier gelten sofort)")
        current = list(eff.alerts.watched_lines)
        if not current:
            st.caption("Keine Linie überwacht.")
        for i, w in enumerate(current):
            c1, c2 = st.columns([5, 1])
            c1.markdown(settings.describe_line(w))
            if c2.button("Entfernen", key=f"unwatch_{i}"):
                rest = [x for x in current if x.line != w.line]
                _save_watch(conn, rest, now, f"Linie {w.line} wird nicht mehr überwacht.")
                st.rerun()
        at = cache.stand(now)  # Auswahlliste: alle Abfahrten durchsuchen, einmal je 10-Minuten-Stand
        pairs = cache.memo(
            cache.token(conn, at),
            ("line_pairs", 7),
            lambda: cache.hourly_union(
                conn, "line_pairs", at - timedelta(days=7), at, partial(metrics.line_pairs, conn)
            ),
        )
        known = metrics.line_choices(pairs, metrics.default_filter(conn))
        options = sorted(set(known) | {w.line for w in current})
        if not options:
            st.caption("Noch keine Linien gemessen – Auswahl erscheint nach den ersten Messungen.")
            return
        with st.form("watch_form"):
            st.markdown("Linie hinzufügen (gleiche Linie erneut: Werte ersetzen)")
            line = st.selectbox("Linie", options, key="watch_line")
            c1, c2 = st.columns(2)
            window = c1.number_input("Minuten ohne Prognose", 10, 1440, 30, step=5, key="watch_window")
            trips = c2.number_input("mindestens Fahrten", 1, 1000, 2, step=1, key="watch_trips")
            c1, c2, c3 = st.columns(3)
            mail = c1.checkbox("per Mail", value=True, key="watch_mail")
            team = c2.checkbox("per Teams", value=True, key="watch_teams")
            allday = c3.checkbox("ganztags", value=True, key="watch_allday")
            c1, c2 = st.columns(2)
            start = c1.time_input("überwachen von", time(5, 0), step=900, key="watch_from")
            end = c2.time_input("bis", time(22, 0), step=900, key="watch_to")
            st.caption("Ohne „ganztags“ entstehen neue Alarme nur in dieser Zeit (über Mitternacht möglich).")
            if st.form_submit_button("Linie überwachen") and line:
                new = config.WatchedLine(
                    line=line,
                    window_min=int(window),
                    min_trips=int(trips),
                    mail=bool(mail),
                    teams=bool(team),
                    active_from=None if allday else start,
                    active_to=None if allday else end,
                )
                lines = [x for x in current if x.line != line] + [new]
                _save_watch(conn, lines, now, f"Linie {line} wird überwacht.")
                st.rerun()
