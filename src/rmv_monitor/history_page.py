"""Seite „Verlauf“: Echtzeitquote je Betreiber oder ITCS-System über Tage, Wochen und Monate.

Quelle sind die Linien-Tageswerte (Tabelle daily_line_stats), die der Collector jede Nacht schreibt; sie
bleiben, wenn alte Messdaten gelöscht werden. ITCS nach der aktuellen Zuordnung (rückwirkend). Alle Zahlen
kommen aus metrics.history*; hier wird nur angezeigt.
"""

import sqlite3
from datetime import date, datetime, timedelta
from typing import Any

import altair as alt
import streamlit as st

from rmv_monitor import coverage_page, metrics, operators, ui

GROUPS = {"Betreiber": "operator", "ITCS": "itcs"}
STEPS = {"Tag": "day", "Woche": "week", "Monat": "month"}
DEFAULT_DAYS = 30
TOP_N = 7  # Linien im Diagramm, der Rest als „Sonstige“
# Kategorische Farben in fester Reihenfolge (für dunklen Hintergrund abgestuft), „Sonstige“ neutral grau
COLORS = ("#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef")
OTHER_COLOR = "#9c9c9c"
TICKS = {"day": "day", "week": "week", "month": "month"}  # eine Achsenmarke je Periode


def _pct(q: float | None) -> float | None:
    return None if q is None else round(q * 100, 1)


def period_label(period: date, step: str) -> str:
    if step == "week":
        return f"KW {period.isocalendar().week:02d}/{period.isocalendar().year}"
    if step == "month":
        return f"{period:%m/%Y}"
    return f"{period:%d.%m.%Y}"


def summary_rows(summary: list[metrics.HistorySummary], label: str, step: str) -> list[dict[str, Any]]:
    """Tabelle je Gruppe: Zeitraum gesamt, letzte Periode, Veränderung gegen die vorletzte."""
    return [
        {
            label: s.total.key,
            "Echtzeitquote %": _pct(s.total.quote),
            "Fahrten": s.total.eligible,
            "ohne Echtzeit": s.total.without_rt,
            "Ausfälle": s.total.cancelled,
            "Prognose = Soll %": _pct(s.exact_share),
            "letzte Periode": period_label(s.last.period, step) if s.last else "–",
            "Quote letzte %": _pct(s.last.row.quote) if s.last else None,
            "Veränderung Pkt.": s.change,
        }
        for s in summary
    ]


def pivot_rows(rows: list[metrics.HistoryRow], label: str, step: str) -> list[dict[str, Any]]:
    """Quote je Gruppe (Zeilen) und Periode (Spalten), neueste Periode zuerst."""
    periods = sorted({h.period for h in rows}, reverse=True)
    by_key: dict[str, dict[date, metrics.HistoryRow]] = {}
    for h in rows:
        by_key.setdefault(h.row.key, {})[h.period] = h
    out = []
    for key in sorted(by_key, key=metrics.name_key):
        line: dict[str, Any] = {label: key}
        for p in periods:
            cell = by_key[key].get(p)
            line[period_label(p, step)] = _pct(cell.row.quote) if cell else None
        out.append(line)
    return out


def csv_rows(rows: list[metrics.HistoryRow], label: str, step: str) -> list[dict[str, Any]]:
    return [
        {
            "Periode": period_label(h.period, step),
            "ab": h.period.isoformat(),
            label: h.row.key,
            "Fahrten": h.row.eligible,
            "mit Echtzeit": h.row.with_rt,
            "ohne Echtzeit": h.row.without_rt,
            "Ausfälle": h.row.cancelled,
            "Prognose = Soll": h.rt_exact,
            "Echtzeitquote %": _pct(h.row.quote),
        }
        for h in rows
    ]


def chart(rows: list[metrics.HistoryRow], label: str, step: str) -> Any:
    top = metrics.history_top(rows, TOP_N)
    size: dict[str, int] = {}
    for h in top:
        size[h.row.key] = size.get(h.row.key, 0) + h.row.trips
    # Farbe nach Größe (feste Reihenfolge), „Sonstige“ immer zuletzt
    order = sorted(size, key=lambda k: (k == metrics.HISTORY_OTHER, -size[k], metrics.name_key(k)))
    colors = [OTHER_COLOR if k == metrics.HISTORY_OTHER else COLORS[i] for i, k in enumerate(order)]
    data = [
        {
            "Periode": f"{h.period.isoformat()}T00:00:00",
            "Gruppe": h.row.key,
            "Quote": _pct(h.row.quote),
            "Zeitraum": period_label(h.period, step),
            "Quote %": "–" if h.row.quote is None else f"{h.row.quote * 100:.1f} %".replace(".", ","),
            "Fahrten": f"{h.row.eligible:,}".replace(",", "."),
        }
        for h in top
        if h.row.quote is not None
    ]
    fmt = {"day": "%d.%m.", "week": "KW %V", "month": "%m/%Y"}[step]
    return (
        alt.Chart(alt.Data(values=data))  # type: ignore[no-untyped-call]
        .mark_line(point=alt.OverlayMarkDef(size=64), strokeWidth=2)
        .encode(
            x=alt.X(
                "Periode:T",
                title=None,
                axis=alt.Axis(format=fmt, labelOverlap=True, tickCount={"interval": TICKS[step], "step": 1}),
            ),
            y=alt.Y(
                "Quote:Q",
                title="Echtzeitquote %",
                scale=alt.Scale(zero=False),
                axis=alt.Axis(labelExpr="replace(format(datum.value, '.0f'), '.', ',')"),
            ),
            color=alt.Color(
                "Gruppe:N",
                title=label,
                sort=order,
                scale=alt.Scale(domain=order, range=colors),
                legend=alt.Legend(orient="bottom", columns=2, labelLimit=320),
            ),
            tooltip=[
                alt.Tooltip("Gruppe:N", title=label),
                alt.Tooltip("Zeitraum:N"),
                "Quote %:N",
                "Fahrten:N",
            ],
        )
        .properties(height=320)
    )


def render(conn: sqlite3.Connection, now: datetime) -> None:
    st.subheader("Verlauf je Betreiber und ITCS")
    span = metrics.history_days(conn)
    if span is None:
        st.info(
            "Noch keine Tageswerte je Linie – der Collector schreibt sie jede Nacht ab 3 Uhr "
            "(beim ersten Mal für alle Tage, deren Messdaten noch vorhanden sind)."
        )
        return
    first_day, last_day = span
    view = operators.load_view(conn)
    c1, c2, c3 = st.columns([1, 1, 2])
    group_label = c1.radio("Gruppe", list(GROUPS), horizontal=True, key="hist_group")
    step_label = c2.radio("Auflösung", list(STEPS), horizontal=True, key="hist_step")
    default_first = max(first_day, last_day - timedelta(days=DEFAULT_DAYS - 1))
    picked = c3.date_input(
        "Zeitraum",
        (default_first, last_day),
        min_value=first_day,
        max_value=last_day,
        format="DD.MM.YYYY",
        key="hist_range",
    )
    if not isinstance(picked, tuple) or len(picked) != 2:
        st.info("Bitte Anfang und Ende des Zeitraums wählen.")
        return
    first, last = picked
    by, step = GROUPS[str(group_label)], STEPS[str(step_label)]
    label = "ITCS" if by == "itcs" else "Betreiber"
    if by == "itcs" and not view.has_itcs:
        st.info("Noch keine ITCS-Zuordnung – auf der Seite „Betreiber & ITCS verwalten“ einfügen.")
        return
    rows = metrics.history(conn, first, last, step, metrics.group_key(view, by))
    if not rows:
        st.info("Im gewählten Zeitraum keine Fahrten.")
        return
    total = metrics.history_summary(metrics.history(conn, first, last, step, lambda _op, _line: "alle"))[0]
    trips = f"{total.total.eligible:,}".replace(",", ".")
    st.caption(
        f"{first:%d.%m.%Y} bis {last:%d.%m.%Y} · gesamt {_fmt_pct(total.total.quote)} Echtzeit bei "
        f"{trips} Fahrten · ohne heute (Tageswerte entstehen nachts) · ausgeblendete Betreiber fehlen"
        + (" · ITCS nach aktueller Zuordnung, auch für zurückliegende Tage" if by == "itcs" else "")
    )
    st.altair_chart(chart(rows, label, step), width="stretch")
    st.caption(
        f"Die {TOP_N} {label} mit den meisten Fahrten einzeln, die übrigen als „Sonstige“ (zusammengezählt). "
        "Woche ab Montag; angebrochene Perioden am Rand zählen nur die gewählten Tage."
    )
    summary = metrics.history_summary(rows)
    quote_cols = {c: ui.quote_column(c) for c in ("Echtzeitquote %", "Quote letzte %", "Prognose = Soll %")}
    ui.table(summary_rows(summary, label, step), quote_cols)
    st.caption(
        "Schlechteste zuerst. **Veränderung**: letzte gegen vorletzte Periode in Prozentpunkten (erst ab "
        f"{metrics.MIN_TREND_TRIPS} Fahrten in der vorletzten). **Prognose = Soll**: Anteil der Fahrten mit "
        "Echtzeit, deren Prognose nie vom Fahrplan abwich – hoch heißt oft Scheinechtzeit."
    )
    with st.expander(f"Echtzeitquote % je {step_label} (Tabelle)"):
        ui.table(pivot_rows(rows, label, step))
    st.download_button(
        "Verlauf als CSV (Excel)",
        coverage_page.csv_bytes(csv_rows(rows, label, step)),
        file_name=f"verlauf_{by}_{step}_{first:%Y%m%d}-{last:%Y%m%d}.csv",
        mime="text/csv",
        key="hist_csv",
    )
    _lines(conn, view, by, label, step, first, last, [s.total.key for s in summary])


def _fmt_pct(q: float | None) -> str:
    return "–" if q is None else f"{q * 100:.1f} %".replace(".", ",")


def _lines(
    conn: sqlite3.Connection,
    view: operators.OperatorView,
    by: str,
    label: str,
    step: str,
    first: date,
    last: date,
    keys: list[str],
) -> None:
    st.markdown(f"##### Linien je {label}")
    selected = st.selectbox(label, sorted(keys, key=metrics.name_key), key="hist_pick")
    if selected is None:
        return
    rows = metrics.history(conn, first, last, step, metrics.line_key(view, by, selected))
    summary = metrics.history_summary(rows)
    quote_cols = {c: ui.quote_column(c) for c in ("Echtzeitquote %", "Quote letzte %", "Prognose = Soll %")}
    ui.table(summary_rows(summary, "Linie · Betreiber", step), quote_cols)
    st.download_button(
        "Linien als CSV (Excel)",
        coverage_page.csv_bytes(csv_rows(rows, "Linie · Betreiber", step)),
        file_name=f"verlauf_linien_{step}_{first:%Y%m%d}-{last:%Y%m%d}.csv",
        mime="text/csv",
        key="hist_lines_csv",
    )
