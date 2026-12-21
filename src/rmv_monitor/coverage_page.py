"""Dashboard-Seite „Abdeckung“: Wie gut erfassen die abgefragten Haltestellen Betreiber und ITCS-Systeme?

Zahlen aus metrics.py (operator_coverage, coverage_by, stop_coverage); diese Seite ordnet und zeigt nur.
Reiter „Optimieren“: wo eine weitere Haltestelle hilft, welche Haltestellen nichts Eigenes beitragen und
welche unverzichtbar sind. Alle Tabellen lassen sich (Streamlit) als CSV herunterladen.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any

import streamlit as st

from rmv_monitor import config, metrics, operators, stops

THIN = "dünn"
OK = "ok"
NEVER = "nie gemessen"
ESSENTIAL = "unverzichtbar"
REPLACEABLE = "ersetzbar"
SHARED = "teilt Betreiber"
NO_TRIPS = "keine Fahrten"

_QUOTE_COL = {
    "Echtzeitquote %": st.column_config.ProgressColumn(
        "Echtzeitquote %", min_value=0, max_value=100, format="%.1f %%", color="#338ced"
    )
}


def _pct(row: metrics.QuoteRow) -> float | None:
    return None if row.quote is None else round(row.quote * 100, 1)


def _join(items: list[str] | tuple[str, ...], limit: int = 8) -> str:
    shown = ", ".join(items[:limit])
    return shown + (f" … (+{len(items) - limit})" if len(items) > limit else "")


def rms_label(view: operators.OperatorView, operator: str) -> str:
    rms = view.rms_class(operator)
    if rms is None:
        return "gemischt" if view.systems.get(operator) else "–"
    return "Ja" if rms else "Nein"


def _rms_first(label: str) -> int:
    return {"Ja": 0, "gemischt": 1, "Nein": 2}.get(label, 3)


def operator_rows(
    rows: list[metrics.CoverageRow],
    view: operators.OperatorView,
    names: dict[str, str],
    tz: Any,
    min_stops: int,
    min_per_day: float,
) -> list[dict[str, Any]]:
    """Tabelle „Betreiber“: rms-RBL zuerst, darin dünne zuerst, dann nach Name."""
    out = []
    for r in rows:
        rms = rms_label(view, r.key)
        out.append(
            {
                "Betreiber": r.key,
                "ITCS": ", ".join(s.split(" ")[0] for s in view.systems.get(r.key, ())) or "–",
                "rms-RBL": rms,
                "Bewertung": THIN if r.thin(min_stops, min_per_day) else OK,
                "Haltestellen": len(r.stops),
                "Fahrten/Tag": round(r.per_day, 1),
                "Echtzeitquote %": _pct(r.quote),
                "Stunden mit Fahrten": r.hours,
                "zuletzt": r.last_seen.astimezone(tz).strftime("%d.%m. %H:%M") if r.last_seen else "–",
                "ausgeblendet": "ja" if r.key in view.hidden else "",
                "an Haltestellen": _join([names.get(s, s) for s in r.stops]),
            }
        )
    return sorted(
        out, key=lambda d: (_rms_first(d["rms-RBL"]), d["Bewertung"] != THIN, d["Betreiber"].casefold())
    )


def itcs_rows(
    rows: list[metrics.CoverageRow],
    view: operators.OperatorView,
    measured: set[str],
    min_stops: int,
    min_per_day: float,
) -> list[dict[str, Any]]:
    """Tabelle „ITCS“: alle Systeme der Zuordnung, auch ohne Daten; im Haus zuerst."""
    by_key = {r.key: r for r in rows}
    assigned: dict[str, list[str]] = {}
    for op, systems in view.systems.items():
        for s in systems:
            assigned.setdefault(s, []).append(op)
    out = []
    for itcs in sorted(view.rms, key=lambda k: (not view.rms[k], operators.itcs_sort_key(k))):
        ops = sorted(assigned.get(itcs, []), key=str.casefold)
        missing = [o for o in ops if o not in measured]
        r = by_key.get(itcs)
        out.append(
            {
                "ITCS": itcs,
                "rms-RBL": "Ja" if view.rms[itcs] else "Nein",
                "Bewertung": NEVER if r is None else THIN if r.thin(min_stops, min_per_day) else OK,
                "Betreiber": len(ops),
                "davon gemessen": len(ops) - len(missing),
                "Haltestellen": len(r.stops) if r else 0,
                "Fahrten/Tag": round(r.per_day, 1) if r else 0.0,
                "Echtzeitquote %": _pct(r.quote) if r else None,
                "nicht gemessen": _join(missing),
            }
        )
    return out


def stop_rows(
    rows: list[metrics.StopCoverage], names: dict[str, str], durations: dict[str, float]
) -> list[dict[str, Any]]:
    """Tabelle „Haltestellen“: unverzichtbare zuerst (meiste eigene Betreiber), dann ersetzbare."""
    out = []
    for r in rows:
        if not r.operators:
            rating = NO_TRIPS
        elif r.only_here:
            rating = ESSENTIAL
        elif r.covered_by:
            rating = REPLACEABLE
        else:
            rating = SHARED
        out.append(
            {
                "Haltestelle": names.get(r.stop_id, r.stop_id),
                "Bewertung": rating,
                "Betreiber": len(r.operators),
                "nur hier": len(r.only_here),
                "Fahrten/Tag": round(r.per_day, 1),
                "Echtzeitquote %": _pct(r.quote),
                "Ø Messdauer s": durations.get(r.stop_id),
                "nur hier gemessen": _join(list(r.only_here)),
                "ersetzbar durch": _join([names.get(s, s) for s in r.covered_by], 3),
            }
        )
    order = {ESSENTIAL: 0, SHARED: 1, REPLACEABLE: 2, NO_TRIPS: 3}
    return sorted(out, key=lambda d: (order[d["Bewertung"]], -d["nur hier"], d["Haltestelle"].casefold()))


def summary(
    ops: list[dict[str, Any]], itcs: list[dict[str, Any]], stops_: list[dict[str, Any]], unseen: int
) -> str:
    """Eine Zeile mit den wichtigsten Zahlen (nur Zahlen, keine freien Texte)."""
    thin = [o for o in ops if o["Bewertung"] == THIN]
    thin_rms = [o for o in thin if o["rms-RBL"] == "Ja"]
    parts = [
        f"**{len(stops_)} Haltestellen** · **{len(ops)} Betreiber**, davon **{len(thin)} dünn** "
        f"({len(thin_rms)} mit rms-RBL)",
        f"{sum(1 for s in stops_ if s['Bewertung'] == ESSENTIAL)} Haltestellen unverzichtbar, "
        f"{sum(1 for s in stops_ if s['Bewertung'] == REPLACEABLE)} ersetzbar",
    ]
    if itcs:
        weak = sum(1 for i in itcs if i["Bewertung"] != OK)
        parts.append(f"**{len(itcs)} ITCS-Systeme**, davon {weak} dünn oder nie gemessen")
        parts.append(f"**{unseen} zugeordnete Betreiber nie gemessen**")
    return " · ".join(parts)


def render(
    conn: sqlite3.Connection, cfg: config.Config, entries: list[stops.StopEntry], now: datetime
) -> None:
    st.header("Abdeckung")
    st.caption(
        "Wie gut erfassen die abgefragten Haltestellen die Betreiber und ITCS-Systeme? „Dünn“ = an "
        "weniger Haltestellen oder mit weniger Fahrten je Tag als unten eingestellt – dort kann ein "
        "Ausfall unbemerkt bleiben oder ein Alarm auf wenigen Fahrten beruhen. Jede Tabelle lässt sich über "
        "das Symbol oben rechts als CSV herunterladen."
    )
    c1, c2, c3, c4 = st.columns([3, 2, 2, 3], vertical_alignment="bottom")
    days = c1.radio(
        "Zeitraum",
        metrics.COVERAGE_DAYS,
        index=metrics.COVERAGE_DAYS.index(7),
        format_func=lambda d: f"{d} Tag" if d == 1 else f"{d} Tage",
        horizontal=True,
        key="cov_days",
    )
    min_stops = int(
        c2.number_input("dünn unter … Haltestellen", 1, 50, metrics.THIN_MIN_STOPS, key="cov_min_stops")
    )
    min_per_day = float(
        c3.number_input(
            "… oder unter … Fahrten/Tag",
            0,
            100000,
            int(metrics.THIN_MIN_TRIPS_PER_DAY),
            10,
            key="cov_min_day",
        )
    )
    view = operators.load_view(conn)
    with_hidden = c4.checkbox(
        f"Ausgeblendete Betreiber einbeziehen ({len(view.hidden)})",
        key="cov_hidden",
        disabled=not view.hidden,
    )

    since, until = metrics.window(now, days)
    ops = metrics.OpFilter() if with_hidden else metrics.OpFilter(exclude=view.hidden)
    states = metrics.trip_states(conn, since, until, cfg.metrics.horizon_min, ops)
    names = {e.hafas_id: e.name for e in entries if e.hafas_id}
    active = [e.hafas_id for e in entries if e.active and e.hafas_id]
    op_cov = metrics.operator_coverage(states, days, cfg.tz)
    measured = {r.key for r in op_cov}
    unseen = sorted(
        (op for op in view.systems if op not in measured and (with_hidden or op not in view.hidden)),
        key=str.casefold,
    )
    op_tab = operator_rows(op_cov, view, names, cfg.tz, min_stops, min_per_day)
    itcs_tab = itcs_rows(
        metrics.coverage_by(states, days, cfg.tz, lambda s: view.systems.get(s.operator, ())),
        view,
        measured,
        min_stops,
        min_per_day,
    )
    stop_tab = stop_rows(
        metrics.stop_coverage(states, days, active), names, metrics.mean_durations(conn, since)
    )

    st.markdown(summary(op_tab, itcs_tab, stop_tab, len(unseen)))  # nur Zahlen
    if not view.has_itcs:
        st.info(
            "Ohne ITCS-Zuordnung fehlen die Angaben zu ITCS und rms-RBL – Liste auf der Seite "
            "„Betreiber & ITCS verwalten“ einfügen."
        )

    t_opt, t_ops, t_itcs, t_stops, t_unseen = st.tabs(
        ["Optimieren", "Betreiber", "ITCS", "Haltestellen", f"Nie gemessen ({len(unseen)})"]
    )
    with t_opt:
        _optimize(op_tab, stop_tab, unseen, view)
    with t_ops:
        st.dataframe(op_tab, hide_index=True, use_container_width=True, column_config=_QUOTE_COL)
    with t_itcs:
        if itcs_tab:
            st.caption("Ein Betreiber mit mehreren Systemen zählt bei jedem davon.")
            st.dataframe(itcs_tab, hide_index=True, use_container_width=True, column_config=_QUOTE_COL)
        else:
            st.info("Keine ITCS-Zuordnung gepflegt.")
    with t_stops:
        st.caption(
            "**unverzichtbar**: mindestens ein Betreiber kommt nur hier vor · **ersetzbar**: eine andere "
            "Haltestelle erfasst alle Betreiber von hier · **teilt Betreiber**: Betreiber kommen auch "
            "anderswo vor, aber keine einzelne Haltestelle deckt alle ab."
        )
        st.dataframe(stop_tab, hide_index=True, use_container_width=True, column_config=_QUOTE_COL)
    with t_unseen:
        st.caption("Betreiber aus der ITCS-Zuordnung, die im Zeitraum an keiner Haltestelle vorkamen.")
        st.dataframe(
            [
                {
                    "Betreiber": op,
                    "ITCS": ", ".join(view.systems[op]),
                    "rms-RBL": rms_label(view, op),
                }
                for op in sorted(unseen, key=lambda o: (_rms_first(rms_label(view, o)), o.casefold()))
            ],
            hide_index=True,
            use_container_width=True,
        )


def _optimize(
    op_tab: list[dict[str, Any]],
    stop_tab: list[dict[str, Any]],
    unseen: list[str],
    view: operators.OperatorView,
) -> None:
    thin = [o for o in op_tab if o["Bewertung"] == THIN]
    st.markdown(
        f"**1. Weitere Haltestelle hilft hier** – {len(thin)} dünn abgedeckte Betreiber, rms-RBL zuerst"
    )
    if unseen:
        rms_unseen = sum(1 for op in unseen if rms_label(view, op) == "Ja")
        st.caption(
            f"Dazu {len(unseen)} zugeordnete Betreiber, die nie vorkamen ({rms_unseen} mit rms-RBL) – "
            "Reiter „Nie gemessen“."
        )
    if thin:
        st.dataframe(
            [
                {
                    k: o[k]
                    for k in (
                        "Betreiber",
                        "rms-RBL",
                        "ITCS",
                        "Haltestellen",
                        "Fahrten/Tag",
                        "an Haltestellen",
                    )
                }
                for o in thin
            ],
            hide_index=True,
            use_container_width=True,
        )
        st.caption(
            "Tipp: eine Haltestelle in der Gegend der bisherigen wählen, an der der Betreiber mit mehr "
            "Linien "
            "fährt (Abfahrtstafel in der RMV-Auskunft ansehen)."
        )
    else:
        st.success("Kein Betreiber dünn abgedeckt.")

    spare = [s for s in stop_tab if s["Bewertung"] == REPLACEABLE]
    saved = sum(s["Ø Messdauer s"] or 0 for s in spare)
    st.markdown(
        f"**2. Ohne eigenen Beitrag** – {len(spare)} Haltestellen, deren Betreiber alle auch an einer "
        f"anderen erfasst werden (zusammen ca. {saved:.0f} s Messzeit je Runde)"
    )
    if spare:
        st.dataframe(
            [
                {
                    k: s[k]
                    for k in ("Haltestelle", "Betreiber", "Fahrten/Tag", "Ø Messdauer s", "ersetzbar durch")
                }
                for s in spare
            ],
            hide_index=True,
            use_container_width=True,
        )
        st.caption(
            "Kandidaten zum Einsparen – vorher prüfen, ob die Haltestelle aus anderen Gründen gebraucht wird "
            "(eigener Alarm „Keine Echtzeit an Haltestelle“, wichtiger Knoten, andere Linien)."
        )

    essential = [s for s in stop_tab if s["Bewertung"] == ESSENTIAL]
    st.markdown(
        f"**3. Unverzichtbar** – {len(essential)} Haltestellen sind für mindestens einen Betreiber der "
        "einzige Messpunkt"
    )
    if essential:
        st.dataframe(
            [{k: s[k] for k in ("Haltestelle", "nur hier", "nur hier gemessen")} for s in essential],
            hide_index=True,
            use_container_width=True,
        )
