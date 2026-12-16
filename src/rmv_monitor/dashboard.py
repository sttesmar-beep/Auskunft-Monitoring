"""Streamlit-Dashboard. Start: rmv-monitor-dashboard bzw. `streamlit run dashboard.py`.

Alle Zahlen kommen aus metrics.py – dieselbe Berechnung wie für die Alarme. Geschrieben wird nur die
Haltestellenliste (stops.py); Messdaten liest das Dashboard nur.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, time, timedelta, tzinfo
from typing import Any

import altair as alt
import streamlit as st

from rmv_monitor import alerts, config, db, metrics, stops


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


STATUS_LABELS = {
    "ok": "🟢 Echtzeit",
    "no_rt": "🔴 keine Echtzeit",
    "no_departures": "⚪ keine Abfahrten",
    "failed": "⚪ Messung gestört",
    "no_data": "⚪ noch keine Messung",
}
PENDING_LABEL = "⏳ wird eingerichtet"


def stop_lights(
    conn: sqlite3.Connection, entries: list[stops.StopEntry], tz: tzinfo, now: datetime
) -> list[dict[str, Any]]:
    """Ampel je aktiver Haltestelle nach ihrer letzten Messung (24 h), Reihenfolge wie Haltestellenliste."""
    runs = metrics.stop_runs(conn, now - timedelta(days=1))
    rows: list[dict[str, Any]] = []
    for e in entries:
        if not e.active:
            continue
        if e.hafas_id is None:
            rows.append(
                {
                    "Status": PENDING_LABEL,
                    "Haltestelle": e.name,
                    "Letzte Messung": "",
                    "Abfahrten": None,
                    "mit Echtzeit": None,
                    "Hinweis": e.note or "HAFAS-ID wird bei der nächsten Messung ermittelt",
                }
            )
            continue
        stop_runs = runs.get(e.hafas_id) or []
        last = stop_runs[-1] if stop_runs else None
        rows.append(
            {
                "Status": STATUS_LABELS[metrics.stop_status(last)],
                "Haltestelle": e.name,
                "Letzte Messung": last.run_ts.astimezone(tz).strftime("%d.%m. %H:%M") if last else "",
                "Abfahrten": last.departures if last else None,
                "mit Echtzeit": last.with_rt if last else None,
                "Hinweis": (last.error if last and last.error else e.note),
            }
        )
    return rows


def _flash(kind: str, text: str) -> None:
    """Meldung über den nächsten Seitenaufbau hinweg merken (st.rerun löscht sonst alles)."""
    st.session_state["stop_msg"] = (kind, text)


def manage_stops(conn: sqlite3.Connection, now: datetime) -> None:
    """Haltestellen hinzufügen (nur Name), aktivieren/deaktivieren, ohne Messdaten entfernen."""
    msg = st.session_state.pop("stop_msg", None)
    with st.expander("Haltestellen verwalten", expanded=msg is not None):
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
                    _flash(
                        "success",
                        f"„{entry.name}“ angelegt – die HAFAS-ID ermittelt der Collector "
                        "bei der nächsten Messung.",
                    )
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
        c1, c2 = st.columns(2)
        if c1.button("Deaktivieren" if chosen.active else "Aktivieren", key="toggle_stop"):
            stops.set_active(conn, chosen.rowid, not chosen.active, now)
            _flash("success", f"„{chosen.name}“ {'deaktiviert' if chosen.active else 'aktiviert'}.")
            st.rerun()
        if c2.button(
            "Entfernen",
            key="remove_stop",
            disabled=not chosen.pending,
            help="Nur ohne HAFAS-ID möglich; Haltestellen mit Messdaten werden deaktiviert.",
        ):
            try:
                stops.remove_stop(conn, chosen.rowid)
            except stops.StopError as exc:
                _flash("error", str(exc))
            else:
                _flash("success", f"„{chosen.name}“ entfernt.")
            st.rerun()


def main() -> None:
    st.set_page_config(page_title="RMV Echtzeit-Monitoring", layout="wide")
    st.title("RMV Echtzeit-Monitoring")
    try:
        cfg = config.load_config()
    except config.ConfigError as exc:
        st.error(f"Konfiguration fehlerhaft: {exc}")
        return
    path = config.db_path()
    tz = cfg.tz
    with db.opened(path) as conn:  # legt die Datenbank an, falls der Collector noch nie lief
        manage_stops(conn, datetime.now(tz))
        cfg, _pending = stops.effective(conn, cfg)
        entries = stops.list_stops(conn)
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
        lights = stop_lights(conn, entries, tz, datetime.now(tz))
        runs = metrics.recent_runs(conn, datetime.now(tz) - timedelta(hours=24))
        last = db.last_run_ts(conn)

    st.subheader("Echtzeit je Haltestelle (letzte Messung)")
    if lights:
        st.dataframe(lights, hide_index=True, use_container_width=True)
    else:
        st.info("Keine aktive Haltestelle – unter „Haltestellen verwalten“ eine hinzufügen.")
    st.caption(
        "🟢 mindestens eine Abfahrt mit Prognose · 🔴 Abfahrten, aber keine einzige Prognose · "
        "⚪ keine Aussage möglich. Gezählt wird die ganze Tafel."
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

    tab_op, tab_line, tab_stop, tab_runs = st.tabs(["Betreiber", "Linien", "Abfahrtsorte", "Messungen 24 h"])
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
