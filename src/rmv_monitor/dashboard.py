"""Streamlit-Dashboard. Start: rmv-monitor-dashboard bzw. `streamlit run dashboard.py`.

Alle Zahlen kommen aus metrics.py – dieselbe Berechnung wie für die Alarme. Geschrieben werden nur die
Haltestellenliste (stops.py) und die Einstellungen (settings.py); Messdaten liest das Dashboard nur.
"""

from __future__ import annotations

import html
import sqlite3
from dataclasses import dataclass
from datetime import datetime, time, timedelta, tzinfo
from pathlib import Path
from typing import Any

import altair as alt
import streamlit as st

from rmv_monitor import alerts, config, db, mailer, metrics, report, settings, stops, teams


def _pct(q: float | None) -> str:
    return "–" if q is None else f"{q * 100:.1f} %".replace(".", ",")


def _rows(rows: list[metrics.QuoteRow], key_title: str) -> list[dict[str, Any]]:
    return [
        {
            key_title: r.key,
            "Echtzeitquote %": None if r.quote is None else round(r.quote * 100, 1),
            "Fahrten": r.eligible,
            "mit Echtzeit": r.with_rt,
            "ohne Echtzeit": r.without_rt,
            "Ausfälle": r.cancelled,
        }
        for r in rows
    ]


@dataclass(frozen=True)
class StopLight:
    """Zustand einer aktiven Haltestelle nach ihrer letzten Messung (Tabelle und Kacheln)."""

    name: str
    status: str  # Schlüssel aus metrics.STATUS_LABELS oder "pending" (wird eingerichtet)
    last: datetime | None
    departures: int | None
    with_rt: int | None
    share: float | None  # Anteil mit Prognose (Füllstand)
    hint: str


def stop_light_data(
    conn: sqlite3.Connection, entries: list[stops.StopEntry], tz: tzinfo, now: datetime
) -> list[StopLight]:
    """Je aktiver Haltestelle der Zustand nach der letzten Messung (24 h), Reihenfolge wie die Liste."""
    runs = metrics.stop_runs(conn, now - timedelta(days=1))
    out: list[StopLight] = []
    for e in entries:
        if not e.active:
            continue
        if e.hafas_id is None:
            hint = e.note or "HAFAS-ID wird bei der nächsten Messung ermittelt"
            out.append(StopLight(e.name, "pending", None, None, None, None, hint))
            continue
        stop_runs = runs.get(e.hafas_id) or []
        last = stop_runs[-1] if stop_runs else None
        out.append(
            StopLight(
                name=e.name,
                status=metrics.stop_status(last),
                last=last.run_ts.astimezone(tz) if last else None,
                departures=last.departures if last else None,
                with_rt=last.with_rt if last else None,
                share=last.rt_share if last else None,
                hint=(last.error if last and last.error else e.note) or "",
            )
        )
    return out


def stop_lights(
    conn: sqlite3.Connection, entries: list[stops.StopEntry], tz: tzinfo, now: datetime
) -> list[dict[str, Any]]:
    """Ampel als Tabelle (Seite Haltestellen); fehlende Werte als „–“ statt „None“."""
    return [
        {
            "Status": metrics.PENDING_LABEL if x.status == "pending" else metrics.STATUS_LABELS[x.status],
            "Haltestelle": x.name,
            "Letzte Messung": x.last.strftime("%d.%m. %H:%M") if x.last else "",
            "Abfahrten": "–" if x.departures is None else x.departures,
            "mit Echtzeit": "–" if x.with_rt is None else x.with_rt,
            "Hinweis": x.hint,
        }
        for x in stop_light_data(conn, entries, tz, now)
    ]


# Sechseck-Kacheln: Farbe = Status (metrics.stop_status), Füllstand von unten = Anteil mit Prognose.
# Farben mit weißer Schrift und Schatten: lesbar im hellen und im dunklen Design.
_HEX_CSS = (
    "<style>"
    ".hex-wabe{overflow-x:auto;padding:4px 0 18px 0}"
    ".hex-row{display:flex;gap:6px;width:max-content}"
    ".hex-row:nth-child(even){margin-left:83px}"  # halbe Kachel + halber Abstand: Spitzen greifen ineinander
    ".hex-row+.hex-row{margin-top:-40px}"
    ".hex{width:160px;height:184px;clip-path:polygon(50% 0,100% 25%,100% 75%,50% 100%,0 75%,0 25%);"
    "display:flex;flex-direction:column;align-items:center;justify-content:center;text-align:center;"
    "padding:40px 22px;box-sizing:border-box;color:#fff;text-shadow:0 1px 2px rgba(0,0,0,.85);"
    "font-size:12px;line-height:1.25;"
    "background:linear-gradient(to top,var(--full) var(--fill),var(--empty) var(--fill))}"
    ".hex b{font-size:13px;margin-bottom:4px;word-break:break-word}"
    ".hex small{opacity:.9}"
    ".hex-ok{--full:#1f9d48;--empty:#14532d}"
    ".hex-no_rt{--full:#c62828;--empty:#c62828}"
    ".hex-no_departures,.hex-failed,.hex-no_data{--full:#6b7280;--empty:#6b7280}"
    ".hex-pending{--full:#4b5563;--empty:#4b5563;opacity:.75}"
    "</style>"
)
HEX_PER_ROW = 5  # Kacheln je Wabenreihe (jede zweite Reihe versetzt)
_HEX_TEXT = {
    "no_rt": "keine Prognose",
    "no_departures": "keine Abfahrten",
    "failed": "Messung gestört",
    "no_data": "noch keine Messung",
    "pending": "⏳ wird eingerichtet",
}


def hex_tiles(lights: list[StopLight]) -> str:
    """HTML der Kacheln (eine Zeile, ohne Leerzeilen – sonst macht Markdown Code-Blöcke daraus)."""
    if not lights:
        return ""
    tiles = []
    for x in lights:
        fill = 100 if x.status != "ok" else round((x.share or 0) * 100)
        lines = [f"<b>{html.escape(x.name)}</b>"]
        if x.status in ("ok", "no_rt") and x.departures is not None:
            pct = round((x.share or 0) * 100)
            lines.append(f"{x.with_rt} / {x.departures} mit Prognose")
            lines.append(f"<b>{pct}&nbsp;%</b>")
        else:
            lines.append(_HEX_TEXT.get(x.status, ""))
        if x.last:
            lines.append(f"<small>{x.last:%H:%M}</small>")
        title = html.escape(" – ".join(t for t in (x.name, x.hint) if t), quote=True)
        tiles.append(
            f'<div class="hex hex-{x.status}" style="--fill:{fill}%" title="{title}">'
            + "<br>".join(lines)
            + "</div>"
        )
    rows = ["".join(tiles[i : i + HEX_PER_ROW]) for i in range(0, len(tiles), HEX_PER_ROW)]
    return (
        _HEX_CSS
        + '<div class="hex-wabe">'
        + "".join(f'<div class="hex-row">{r}</div>' for r in rows)
        + "</div>"
    )


def _flash(kind: str, text: str) -> None:
    """Meldung über den nächsten Seitenaufbau hinweg merken (st.rerun löscht sonst alles)."""
    st.session_state["stop_msg"] = (kind, text)


def manage_stops(conn: sqlite3.Connection, now: datetime) -> None:
    """Haltestellen hinzufügen (nur Name), aktivieren/deaktivieren, löschen (Messdaten bleiben)."""
    msg = st.session_state.pop("stop_msg", None)
    st.subheader("Haltestellen verwalten")
    with st.container():
        if msg:
            {"success": st.success, "error": st.error}[msg[0]](msg[1])
        with st.form("new_stop", clear_on_submit=True):
            name = st.text_input(
                "Neue Haltestelle (Name genau wie im Vorschlag der RMV-Auskunft)",
                key="new_stop_name",
                max_chars=stops.NAME_MAX,
                placeholder="z. B. Wiesbaden Hauptbahnhof",
            )
            if st.form_submit_button("Hinzufügen"):
                try:
                    entry = stops.add_stop(conn, name, now)
                except stops.StopError as exc:
                    _flash("error", str(exc))
                else:
                    if entry.hafas_id:
                        text = f"„{entry.name}“ wiederhergestellt (HAFAS-ID {entry.hafas_id}, mit Verlauf)."
                    else:
                        text = (
                            f"„{entry.name}“ angelegt – die HAFAS-ID ermittelt der Collector "
                            "bei der nächsten Messung."
                        )
                    _flash("success", text)
                st.rerun()
        entries = stops.list_stops(conn)
        if not entries:
            st.info("Noch keine Haltestelle angelegt.")
            return
        st.dataframe(
            [
                {
                    "Haltestelle": e.name,
                    "HAFAS-ID": e.hafas_id or "(wird ermittelt)",
                    "aktiv": e.active,
                    "Hinweis": e.note,
                }
                for e in entries
            ],
            hide_index=True,
            use_container_width=True,
        )
        by_id = {e.rowid: e for e in entries}
        picked = st.selectbox(
            "Haltestelle auswählen",
            list(by_id),
            key="manage_stop",
            format_func=lambda i: by_id[i].name if i in by_id else str(i),
        )
        chosen = by_id.get(picked) if picked is not None else None
        if chosen is None:
            return
        if st.session_state.get("confirm_for") != chosen.rowid:  # Bestätigung gilt nur für diese Haltestelle
            st.session_state["confirm_delete"] = False
            st.session_state["confirm_for"] = chosen.rowid
        c1, c2 = st.columns(2)
        if c1.button("Deaktivieren" if chosen.active else "Aktivieren", key="toggle_stop"):
            stops.set_active(conn, chosen.rowid, not chosen.active, now)
            _flash("success", f"„{chosen.name}“ {'deaktiviert' if chosen.active else 'aktiviert'}.")
            st.rerun()
        with c2:
            confirmed = st.checkbox(f"Ja, „{chosen.name}“ wirklich löschen", key="confirm_delete")
            if st.button(
                "Löschen",
                key="delete_stop",
                help="Wird nicht mehr gemessen und verschwindet aus der Liste. Messdaten bleiben erhalten; "
                "derselbe Name neu angelegt holt die Haltestelle mit ihrem Verlauf zurück.",
            ):
                if not confirmed:
                    _flash("error", "Bitte das Löschen erst mit dem Haken bestätigen.")
                else:
                    try:
                        stops.delete_stop(conn, chosen.rowid, now)
                    except stops.StopError as exc:
                        _flash("error", str(exc))
                    else:
                        kept = "" if chosen.pending else " – Messdaten bleiben erhalten"
                        _flash("success", f"„{chosen.name}“ gelöscht{kept}.")
                    st.session_state.pop("confirm_for", None)
                st.rerun()


SETTINGS_MSG = "settings_msg"
_WIDGET_PREFIXES = ("set_", "on_", "mail_", "teams_", "watch_")


def _settings_flash(kind: str, text: str) -> None:
    st.session_state[SETTINGS_MSG] = (kind, text)


def _forget_form_values() -> None:
    """Formular nach Speichern/Zurücksetzen mit den gespeicherten Werten neu aufbauen."""
    for key in list(st.session_state):
        if str(key).startswith(_WIDGET_PREFIXES):
            del st.session_state[key]


def _number(spec: settings.Setting, current: Any) -> Any:
    """Zahlenfeld; Anteile werden in Prozent angezeigt und als Anteil (0–1) zurückgegeben."""
    if spec.kind == "pct":
        pct = st.number_input(
            f"{spec.label} (%)", 0, 100, round(current * 100), step=1, key=f"set_{spec.key}"
        )
        return current if pct == round(current * 100) else round(pct / 100, 4)  # unverändert: exakt
    return st.number_input(
        spec.label,
        min_value=min(spec.lo, current),  # die Datei darf z. B. einen kürzeren Takt haben
        max_value=max(spec.hi, current),
        value=current,
        step=1,
        key=f"set_{spec.key}",
    )


def _safe(exc: Exception, secret: str) -> str:
    """Fehlertext ohne die geheime Webhook-Adresse."""
    return f"{type(exc).__name__}: {exc}".replace(secret, "(Webhook-Adresse)")


def alarm_settings(conn: sqlite3.Connection, file_cfg: config.Config, now: datetime) -> None:
    """Alarme, Mail-Empfänger, Takt und Betriebszeit einstellen; Testmail; Änderungsprotokoll."""
    msg = st.session_state.pop(SETTINGS_MSG, None)
    eff = settings.apply(conn, file_cfg)
    mail = settings.mail_config(conn, config.mail_config())
    st.subheader("Alarme & Benachrichtigung")
    with st.container():
        if msg:
            {"success": st.success, "error": st.error}[msg[0]](msg[1])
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

        current = settings.current_values(eff, mail)
        with st.form("alarm_settings"):
            st.markdown("**Alarmarten**")
            for kind in config.ALERT_KINDS:
                c1, c2, c3, c4 = st.columns([3, 1, 1, 1])
                c1.write(alerts.KIND_LABELS[kind])
                c2.checkbox("aktiv", value=kind not in eff.alerts.off_kinds, key=f"on_{kind}")
                per_line = kind == "outage_line"  # Mail/Teams stellt man je Linie ein (unten)
                hint = "je Linie unter „Überwachte Linien“" if per_line else None
                c3.checkbox(
                    "per Mail",
                    value=kind in eff.alerts.mail_kinds and not per_line,
                    key=f"mail_{kind}",
                    disabled=per_line,
                    help=hint,
                )
                c4.checkbox(
                    "per Teams",
                    value=kind in eff.alerts.teams_kinds and not per_line,
                    key=f"teams_{kind}",
                    disabled=per_line,
                    help=hint,
                )
            st.markdown("**Schwellen**")
            numeric = [
                s for s in settings.SETTINGS if s.key.startswith("alerts.") and s.kind in ("int", "pct")
            ]
            cols = st.columns(2)
            values: dict[str, Any] = {}
            for i, spec in enumerate(numeric):
                with cols[i % 2]:
                    values[spec.key] = _number(spec, current[spec.key])
            st.markdown("**Mail-Empfänger**")
            values["mail.recipients"] = st.text_input(
                "Adressen, mit Komma getrennt (leer = MAIL_TO aus monitor.env)",
                value=", ".join(current["mail.recipients"]),
                key="set_mail.recipients",
            )
            st.markdown("**Messtakt und Betriebszeit**")
            c1, c2, c3 = st.columns(3)
            with c1:
                values["schedule.interval_min"] = _number(
                    settings.BY_KEY["schedule.interval_min"], current["schedule.interval_min"]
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
            st.caption(
                "Messtakt im Dashboard mindestens 10 min (Last auf rmv.de). Gilt ab dem nächsten Takt."
            )
            if st.form_submit_button("Speichern"):
                values["alerts.off_kinds"] = [
                    k for k in config.ALERT_KINDS if not st.session_state[f"on_{k}"]
                ]
                values["alerts.mail_kinds"] = [k for k in config.ALERT_KINDS if st.session_state[f"mail_{k}"]]
                values["alerts.teams_kinds"] = [
                    k for k in config.ALERT_KINDS if st.session_state[f"teams_{k}"]
                ]
                try:
                    changed = settings.save_form(conn, file_cfg, values, now, file_mail=config.mail_config())
                except settings.SettingError as exc:
                    _settings_flash("error", f"Nicht gespeichert: {exc}")
                else:
                    n = len(changed)
                    _settings_flash(
                        "success",
                        "Keine Änderung."
                        if not n
                        else f"{n} Einstellung{'en' if n != 1 else ''} gespeichert.",
                    )
                    _forget_form_values()
                st.rerun()

        c1, c2, c3, c4 = st.columns(4)
        if c3.button(
            "Probealarm senden",
            key="probe_alarm",
            help="Schickt „Keine Echtzeit an allen Haltestellen“ und die OK-Meldung dazu, als PROBE markiert "
            "(per Mail und Teams, soweit eingerichtet).",
        ):
            if not (mail.configured or teams_url):
                _settings_flash("error", "Weder Mail (SMTP-Zugang/Empfänger) noch Teams eingerichtet.")
            else:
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
                    _settings_flash("error", "Probealarm fehlgeschlagen – " + "; ".join(errors))
                else:
                    _settings_flash("success", "Probealarm gesendet (" + ", ".join(done) + ").")
            st.rerun()
        if c2.button("Testnachricht an Teams", key="test_teams"):
            if not teams_url:
                _settings_flash(
                    "error", "Teams nicht eingerichtet: TEAMS_WEBHOOK_URL in monitor.env eintragen."
                )
            else:
                try:
                    teams.send_teams(
                        teams_url,
                        "[RMV-Monitor] Testnachricht",
                        "Testnachricht aus dem Dashboard: Meldungen kommen in diesem Kanal an.",
                    )
                except Exception as exc:
                    _settings_flash("error", f"Teams-Nachricht fehlgeschlagen: {_safe(exc, teams_url)}")
                else:
                    _settings_flash("success", "Testnachricht an Teams gesendet.")
            st.rerun()
        if c1.button("Testmail senden", key="test_mail"):
            if not mail.configured:
                _settings_flash(
                    "error", "Mailversand nicht eingerichtet (SMTP-Zugang oder Empfänger fehlen)."
                )
            else:
                try:
                    mailer.send_mail(
                        mail,
                        "[RMV-Monitor] Testmail",
                        "Diese Testmail aus dem Dashboard bestätigt, dass der Mailversand funktioniert.",
                    )
                except Exception as exc:  # Meldung des Mailservers anzeigen (enthält kein Passwort)
                    _settings_flash("error", f"Testmail fehlgeschlagen: {type(exc).__name__}: {exc}")
                else:
                    _settings_flash("success", f"Testmail gesendet an {len(mail.recipients)} Empfänger.")
            st.rerun()
        if c4.button("Alle Einstellungen auf Standard (monitor.toml)", key="reset_settings"):
            n = settings.reset_all(conn, now)
            _forget_form_values()
            _settings_flash("success", f"{n} Einstellungen zurückgesetzt – es gilt monitor.toml.")
            st.rerun()

        watched_lines(conn, eff, now)

        st.markdown("**Änderungsprotokoll**")
        history = settings.history(conn)
        if history:
            st.dataframe(
                [
                    {
                        "Zeit": e.ts.astimezone(file_cfg.tz).strftime("%d.%m.%Y %H:%M"),
                        "Einstellung": e.label,
                        "vorher": e.old,
                        "nachher": e.new,
                    }
                    for e in history
                ],
                hide_index=True,
                use_container_width=True,
            )
        else:
            st.caption("Noch keine Änderungen – es gilt monitor.toml.")


WATCH_KEY = "alerts.watched_lines"


def _save_watch(conn: sqlite3.Connection, lines: list[config.WatchedLine], now: datetime, text: str) -> None:
    try:
        if lines:
            settings.set_value(conn, WATCH_KEY, lines, now)
        else:
            settings.reset(conn, WATCH_KEY, now)
    except settings.SettingError as exc:
        _settings_flash("error", f"Nicht gespeichert: {exc}")
    else:
        _settings_flash("success", text)
        _forget_form_values()


def watched_lines(conn: sqlite3.Connection, eff: config.Config, now: datetime) -> None:
    """Linien-Alarme nur für ausdrücklich überwachte Linien, je Linie eigene Werte."""
    st.markdown("**Überwachte Linien**")
    st.caption(
        "Alarm „Ausfall Echtzeit Linie“ gibt es nur für diese Linien: wenn die Linie an allen Haltestellen "
        "so lange keine Prognose hatte, bei mindestens so vielen Fahrten. Mail/Teams je Linie."
    )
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
    known = metrics.known_lines(conn, now - timedelta(days=7))
    options = sorted(set(known) | {w.line for w in current})
    if not options:
        st.caption("Noch keine Linien gemessen – Auswahl erscheint nach den ersten Messungen.")
        return
    with st.form("watch_form"):
        st.markdown("Linie überwachen (gleiche Linie erneut: Werte ersetzen)")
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


def alarm_history(rows: list[sqlite3.Row], tz: tzinfo, now: datetime) -> list[dict[str, Any]]:
    out = []
    for r in rows:
        start = db.from_db_ts(r["first_ts"])
        end = db.from_db_ts(r["resolved_ts"]) if r["resolved_ts"] else None
        out.append(
            {
                "Art": alerts.KIND_LABELS.get(r["kind"], r["kind"]),
                "Betrifft": r["subject"],
                "Beginn": start.astimezone(tz).strftime("%d.%m. %H:%M"),
                "Ende": end.astimezone(tz).strftime("%d.%m. %H:%M") if end else "aktiv",
                "Dauer": alerts.duration_text((end or now) - start),
                "Grund": r["end_note"] or ("behoben" if end else ""),
                "per Mail": "ja" if r["last_sent_ts"] else "nein",
                "Details": r["detail"],
            }
        )
    return out


PAGES = {"uebersicht": "Übersicht", "haltestellen": "Haltestellen", "alarme": "Alarme & Benachrichtigung"}


def _page() -> str:
    """Seitenwahl in der Seitenleiste; Adresse …?seite=alarme öffnet direkt die Seite (Lesezeichen)."""
    slugs = list(PAGES)
    if "page" not in st.session_state:
        wanted = st.query_params.get("seite", "")
        st.session_state["page"] = PAGES.get(wanted, PAGES["uebersicht"])
    label = st.sidebar.radio("Ansicht", list(PAGES.values()), key="page")
    slug = slugs[list(PAGES.values()).index(label)]
    if st.query_params.get("seite") != slug:
        st.query_params["seite"] = slug
    return slug


def main() -> None:
    st.set_page_config(page_title="RMV Echtzeit-Monitoring", layout="wide")
    st.title("RMV Echtzeit-Monitoring")
    page = _page()
    try:
        cfg = config.load_config()
    except config.ConfigError as exc:
        st.error(f"Konfiguration fehlerhaft: {exc}")
        return
    path = config.db_path()
    tz = cfg.tz
    file_cfg = cfg
    with db.opened(path) as conn:  # legt die Datenbank an, falls der Collector noch nie lief
        stops.effective(conn, file_cfg)  # Haltestellen aus monitor.toml übernehmen (jede Seite)
        if page == "haltestellen":
            manage_stops(conn, datetime.now(tz))
            lights = stop_lights(conn, stops.list_stops(conn), tz, datetime.now(tz))
            if lights:
                st.markdown("**Status je Haltestelle (letzte Messung)**")
                st.dataframe(lights, hide_index=True, use_container_width=True)
            return
        if page == "alarme":
            alarm_settings(conn, file_cfg, datetime.now(tz))
            return
        cfg, _pending = stops.effective(conn, settings.apply(conn, file_cfg))
        entries = stops.list_stops(conn)
    overview(cfg, path, entries)


def overview(cfg: config.Config, path: Path, entries: list[stops.StopEntry]) -> None:
    """Auswertung: Ampel, Kennzahlen, Alarme, Verlauf; Filter in der Seitenleiste."""
    tz = cfg.tz
    names = {e.hafas_id: e.name for e in entries if e.hafas_id}

    today = datetime.now(tz).date()
    with st.sidebar:
        st.header("Filter")
        picked = st.date_input(
            "Zeitraum (Sollzeit)", (today - timedelta(days=6), today), max_value=today, format="DD.MM.YYYY"
        )
        start_d, end_d = picked if isinstance(picked, tuple) and len(picked) == 2 else (today, today)
        stop_names = {s.id: s.name for s in cfg.stops}  # nur aktive, eingerichtete
        chosen = st.multiselect(
            "Abgefragte Haltestellen",
            list(stop_names),
            default=list(stop_names),
            format_func=lambda i: stop_names.get(i, i),
        )
        st.caption(
            "Echtzeitquote = Fahrten mit Prognose / nicht ausgefallene Fahrten, nur Abfahrten in den "
            f"nächsten {cfg.metrics.horizon_min} min nach der Messung. Je Fahrt zählt der beste Zustand."
        )
    since = datetime.combine(start_d, time.min, tz)
    until = datetime.combine(end_d + timedelta(days=1), time.min, tz)

    with db.opened(path, readonly=True) as conn:
        states = [
            s for s in metrics.trip_states(conn, since, until, cfg.metrics.horizon_min) if s.stop_id in chosen
        ]
        active = alerts.active_alerts(conn)
        history_rows = alerts.recent_alerts(conn, datetime.now(tz) - timedelta(days=7))
        lights = stop_light_data(conn, entries, tz, datetime.now(tz))
        runs = metrics.recent_runs(conn, datetime.now(tz) - timedelta(hours=24))
        last = db.last_run_ts(conn)

    st.subheader("Echtzeit je Haltestelle (letzte Messung)")
    if lights:
        st.markdown(hex_tiles(lights), unsafe_allow_html=True)  # Namen in hex_tiles maskiert
    else:
        st.info("Keine aktive Haltestelle – auf der Seite „Haltestellen“ (links) eine hinzufügen.")
    if len(lights) == 1:
        st.warning(report.coverage_warning(1))
    st.caption(
        "🟢 mindestens eine Abfahrt mit Prognose (Füllstand = Anteil mit Prognose) · 🔴 Abfahrten, aber "
        "keine einzige Prognose · ⚪ keine Aussage möglich. Gezählt wird die ganze Tafel. Details: Maus auf "
        "die Kachel bzw. Seite „Haltestellen“."
    )

    total = metrics.overall(states)
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Echtzeitquote", _pct(total.quote))
    c2.metric("Fahrten", f"{total.eligible:,}".replace(",", "."))
    c3.metric("ohne Echtzeit", f"{total.without_rt:,}".replace(",", "."))
    c4.metric("Ausfälle", f"{total.cancelled:,}".replace(",", "."))
    if last:
        st.caption(f"Letzte Messung: {last.astimezone(tz):%d.%m.%Y %H:%M}")

    st.subheader("Aktive Alarme")
    if active:
        st.dataframe(
            [
                {
                    "Art": alerts.KIND_LABELS.get(a["kind"], a["kind"]),
                    "Betrifft": a["subject"],
                    "Details": a["detail"],
                    "seit": db.from_db_ts(a["first_ts"]).astimezone(tz).strftime("%d.%m. %H:%M"),
                }
                for a in active
            ],
            hide_index=True,
            use_container_width=True,
        )
    else:
        st.success("Keine aktiven Alarme.")

    st.subheader("Verlauf der Gesamtquote")
    bucket = "hour" if (end_d - start_d) <= timedelta(days=1) else "day"
    series = metrics.timeseries(states, tz, bucket=bucket)
    if series:
        data = [
            {
                "zeit": b.replace(tzinfo=None).isoformat(),
                "quote": None if r.quote is None else round(r.quote * 100, 1),
                "fahrten": r.eligible,
            }
            for b, _k, r in series
        ]
        fmt = "%d.%m. %H:%M" if bucket == "hour" else "%d.%m."
        chart = (
            alt.Chart(alt.Data(values=data))  # type: ignore[no-untyped-call]
            .mark_line(point=True, strokeWidth=2)
            .encode(
                x=alt.X(
                    "zeit:T",
                    title=None,
                    axis=alt.Axis(format=fmt, labelAngle=0, tickCount="day" if bucket == "day" else "hour"),
                ),
                y=alt.Y("quote:Q", title="Echtzeitquote %", scale=alt.Scale(domain=[0, 100])),
                tooltip=[
                    alt.Tooltip("zeit:T", title="Zeit", format=fmt),
                    alt.Tooltip("quote:Q", title="Echtzeitquote %"),
                    alt.Tooltip("fahrten:Q", title="Fahrten"),
                ],
            )
            .properties(height=320)
        )
        st.altair_chart(chart, use_container_width=True)
    else:
        st.info("Keine Fahrten im gewählten Zeitraum.")

    tab_op, tab_line, tab_stop, tab_runs, tab_alerts = st.tabs(
        ["Betreiber", "Linien", "Abfahrtsorte", "Messungen 24 h", "Alarme 7 Tage"]
    )
    with tab_alerts:
        st.caption("Aktive und in den letzten 7 Tagen behobene Alarme (je Alarm die letzte Störung).")
        st.dataframe(
            alarm_history(history_rows, tz, datetime.now(tz)), hide_index=True, use_container_width=True
        )
    with tab_op:
        st.dataframe(
            _rows(metrics.quote_by(states, "operator"), "Betreiber"),
            hide_index=True,
            use_container_width=True,
        )
    with tab_line:
        st.dataframe(
            _rows(metrics.quote_by(states, "line"), "Linie"), hide_index=True, use_container_width=True
        )
    with tab_stop:
        st.dataframe(
            _rows(metrics.quote_by(states, "stop"), "Abfahrtsort"), hide_index=True, use_container_width=True
        )
    with tab_runs:
        failed = [r for r in runs if not r.ok]
        st.caption(f"{len(runs)} Messungen, davon {len(failed)} fehlgeschlagen.")
        st.dataframe(
            [
                {
                    "Zeit": r.run_ts.astimezone(tz).strftime("%d.%m. %H:%M"),
                    "Haltestelle": names.get(r.stop_id) or cfg.stop_name(r.stop_id),
                    "ok": r.ok,
                    "Quelle": r.source or "",
                    "Abfahrten": r.n_departures,
                    "Fehler": r.error or "",
                }
                for r in reversed(runs)
            ],
            hide_index=True,
            use_container_width=True,
        )


def _is_streamlit() -> bool:
    try:
        from streamlit.runtime.scriptrunner import get_script_run_ctx

        return get_script_run_ctx() is not None
    except ImportError:
        return False


def run() -> None:
    """Einstiegspunkt `rmv-monitor-dashboard`: startet Streamlit mit dieser Datei."""
    import sys

    from streamlit.web import cli as stcli

    from rmv_monitor.web import streamlit_args

    sys.argv = ["streamlit", "run", __file__, *streamlit_args()]
    sys.exit(stcli.main())


if _is_streamlit():
    main()
