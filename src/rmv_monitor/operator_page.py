"""Dashboard-Seite „Betreiber & ITCS verwalten“: Betreiber ausblenden, Zuordnung zu ITCS-Systemen pflegen."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, tzinfo
from functools import partial

import streamlit as st

from rmv_monitor import alerts, cache, db, operators, ui

SEEN_DAYS = 30  # Auswahl beim Ausblenden: Betreiber der letzten 30 Tage
CHECK_DAYS = 7  # Abgleich Zuordnung <-> gesehene Betreiber


def _flash(kind: str, text: str) -> None:
    st.session_state["op_msg"] = (kind, text)


def _show_flash() -> None:
    msg = st.session_state.pop("op_msg", None)
    if msg:
        {"success": st.success, "error": st.error, "info": st.info}[msg[0]](msg[1])


def seen_operators(conn: sqlite3.Connection, now: datetime, days: int) -> list[str]:
    """operators.seen_operators über alle Abfahrten – aus dem Zwischenspeicher, je 10-Minuten-Stand einmal."""
    at = cache.stand(now)
    found = cache.memo(
        cache.token(conn, at),
        ("seen_operators", days),
        lambda: tuple(
            sorted(
                cache.hourly_union(
                    conn,
                    "seen_operators",
                    at - timedelta(days=days),
                    at,
                    partial(operators.seen_operators, conn),
                )
            )
        ),
    )
    return list(found)


def _hidden_section(conn: sqlite3.Connection, now: datetime, tz: tzinfo) -> None:
    st.subheader("Ausgeblendete Betreiber")
    st.caption(
        "Ausgeblendete Betreiber fehlen in allen Ansichten, Quoten und Alarmen (z. B. weil sie keine "
        "Echtzeit "
        "liefern und das bekannt ist). Ihre Messdaten bleiben gespeichert – wieder einblenden zeigt auch die "
        "Vergangenheit. Offene Alarme des Betreibers werden beim Ausblenden ohne OK-Meldung beendet."
    )
    hidden = operators.hidden(conn)
    seen = [op for op in seen_operators(conn, now, SEEN_DAYS) if op not in hidden]
    with st.form("hide_operator", clear_on_submit=True):
        c1, c2 = st.columns([3, 2])
        name = c1.selectbox(
            f"Betreiber (gesehen in den letzten {SEEN_DAYS} Tagen)",
            seen,
            index=None,
            key="hide_pick",
            placeholder="Betreiber auswählen",
        )
        reason = c2.text_input("Grund (optional)", max_chars=operators.MAX_NAME, key="hide_reason")
        if st.form_submit_button("Ausblenden"):
            if not name:
                _flash("error", "Bitte einen Betreiber auswählen.")
            else:
                operators.hide(conn, name, reason, now)
                ended = alerts.end_for_operator(conn, name, now)
                extra = f" {ended} offene Alarme still beendet." if ended else ""
                _flash("success", f"„{name}“ ausgeblendet.{extra}")
            st.rerun()
    if not hidden:
        st.info("Kein Betreiber ausgeblendet.")
        return
    rows = conn.execute("SELECT operator, created_ts FROM operator_hidden ORDER BY operator").fetchall()
    since = {r[0]: db.from_db_ts(r[1]).astimezone(tz).strftime("%d.%m.%Y %H:%M") for r in rows}
    ui.table(
        [{"Betreiber": op, "Grund": reason, "seit": since.get(op, "")} for op, reason in hidden.items()],
    )
    c1, c2 = st.columns([3, 2])
    back = c1.selectbox(
        "Wieder einblenden", list(hidden), index=None, key="unhide_pick", placeholder="Betreiber auswählen"
    )
    c2.write("")
    if c2.button("Einblenden", key="unhide") and back:
        operators.unhide(conn, back, now)
        _flash("success", f"„{back}“ wird wieder angezeigt.")
        st.rerun()


def _itcs_section(conn: sqlite3.Connection, now: datetime) -> None:
    st.subheader("Zuordnung zu ITCS-Systemen")
    rows = operators.assignments(conn)
    view = operators.load_view(conn)
    if rows:
        n_sys = len(view.rms)
        n_rms = sum(view.rms.values())
        multi = sorted(op for op, sys in view.systems.items() if len(sys) > 1)
        st.caption(
            f"{n_sys} Systeme, davon {n_rms} im Haus (rms-RBL) · {len(view.systems)} Betreiber, davon "
            f"{len(multi)} bei mehreren Systemen (zählen in der ITCS-Wabe unter „{operators.MULTI}“ und im "
            "Filter rms-RBL nur, wenn alle ihre Systeme gleich sind)."
        )
        ui.table(
            [{"ITCS": a.itcs, "rms-RBL": "Ja" if a.rms else "Nein", "Betreiber": a.operator} for a in rows],
        )
        _check(conn, now, view)
        with st.expander("Zuordnung als Text (zum Kopieren in die Tabellenkalkulation)"):
            st.code(operators.as_text(rows), language=None)
    else:
        st.info("Noch keine Zuordnung – unten einfügen. Bis dahin gibt es keine ITCS-Wabe und keinen Filter.")
    with st.form("itcs_import"):
        text = st.text_area(
            "Zuordnung einfügen: je Zeile ITCS-System, rms-RBL (Ja/Nein), Betreiber – getrennt durch "
            "Tabulator "
            "(aus der Tabellenkalkulation kopiert) oder Semikolon. Kopfzeile, Leerzeilen und "
            "Doppellieferungen "
            "werden übergangen, kaputte Umlaute („GieÃen“) repariert.",
            height=220,
            key="itcs_text",
            placeholder="22 - ese\tJa\tVerkehrsgesellschaft Gießen mbH\n2 - vgf\tNein\tIn-der-City-Bus",
        )
        confirm = st.checkbox("Ja, die bisherige Zuordnung vollständig ersetzen", key="itcs_confirm")
        if st.form_submit_button("Zuordnung übernehmen"):
            try:
                parsed, notes = operators.parse_itcs_text(text)
            except ValueError as exc:
                _flash("error", f"Nichts übernommen: {exc}")
            else:
                if not parsed:
                    _flash("error", "Nichts übernommen: keine gültige Zeile gefunden.")
                elif rows and not confirm:
                    _flash("error", "Bitte das Ersetzen der bisherigen Zuordnung mit dem Haken bestätigen.")
                else:
                    n = operators.replace_assignments(conn, parsed, now)
                    extra = (" Hinweise: " + " · ".join(notes)) if notes else ""
                    _flash("success", f"{n} Zeilen übernommen.{extra}")
            st.rerun()


def _check(conn: sqlite3.Connection, now: datetime, view: operators.OperatorView) -> None:
    """Abgleich: gesehene Betreiber ohne Zuordnung und zugeordnete, die nie vorkamen (Schreibweise?)."""
    seen = set(seen_operators(conn, now, CHECK_DAYS))
    missing = sorted(seen - set(view.systems) - view.hidden)
    unused = sorted(set(view.systems) - seen)
    if missing:
        st.warning(
            f"In den letzten {CHECK_DAYS} Tagen gesehen, aber ohne Zuordnung ({len(missing)}): "
            + ", ".join(missing)
            + f" – erscheinen in der ITCS-Wabe unter „{operators.UNASSIGNED}“."
        )
    if unused:
        st.caption(
            f"Zugeordnet, aber in den letzten {CHECK_DAYS} Tagen an keiner Haltestelle gesehen "
            f"({len(unused)}): "
            + ", ".join(unused)
            + ". Entweder fahren sie an keiner überwachten Haltestelle, oder der Name ist anders geschrieben "
            "als bei rmv.de."
        )


def render(conn: sqlite3.Connection, now: datetime, tz: tzinfo) -> None:
    st.header("Betreiber & ITCS verwalten")
    _show_flash()
    _hidden_section(conn, now, tz)
    _itcs_section(conn, now)
