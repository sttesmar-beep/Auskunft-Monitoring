"""Dashboard-Seite „Abdeckung“: Wie gut erfassen die abgefragten Haltestellen Betreiber und ITCS-Systeme?

Zahlen aus metrics.py (operator_coverage, coverage_by, stop_coverage, feed_coverage); diese Seite ordnet und
zeigt nur. Reiter „RMV-Gebiet“: Abdeckungsquote gegen den Soll-Fahrplan (gtfs.py, `rmv-monitor fahrplan`).
Reiter „Optimieren“: wo eine weitere Haltestelle hilft, welche Haltestellen nichts Eigenes beitragen (auch
gemeinsam), welche unverzichtbar sind, welche neue Haltestelle die meisten nicht gesehenen Linien bringt
(metrics.suggest_stops) und Tauschpaare daraus, je mit der bisherigen Echtzeitquote der Betreiber.
Reiter „Lücken“: Betreiber/Linien ohne oder mit geringer Echtzeit zum Weitergeben (CSV) und „bekannt ohne
Echtzeit“ markieren (gaps.py). Alle Tabellen lassen sich (Streamlit) als CSV herunterladen.
"""

from __future__ import annotations

import csv
import io
import json
import sqlite3
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import streamlit as st

from rmv_monitor import cache, config, db, gaps, gtfs, metrics, operators, stops, ui

THIN = "dünn"
OK = "ok"
NEVER = "nie gemessen"
ESSENTIAL = "unverzichtbar"
REPLACEABLE = "ersetzbar"
SHARED = "eigene Linien"
NO_TRIPS = "keine Fahrten"

_QUOTE_COL = {"Echtzeitquote %": ui.quote_column("Echtzeitquote %")}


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
    rows: list[metrics.StopCoverage],
    names: dict[str, str],
    durations: dict[str, float],
    joint: frozenset[str] = frozenset(),
) -> list[dict[str, Any]]:
    """Tabelle der Haltestellen: unverzichtbare zuerst (meiste eigene Betreiber), dann eigene Linien, dann
    ersetzbare. Ersetzbar = kein eigener Betreiber und keine eigene Linie (wie „nichts Eigenes“ auf der Seite
    „Haltestellen“); `joint`: davon gemeinsam weglassbar (metrics.spare_stops)."""
    out = []
    for r in rows:
        if not r.operators:
            rating = NO_TRIPS
        elif r.only_here:
            rating = ESSENTIAL
        elif r.lines_only_here:
            rating = SHARED
        else:
            rating = REPLACEABLE
        out.append(
            {
                "Haltestelle": names.get(r.stop_id, r.stop_id),
                "Bewertung": rating,
                "Betreiber": len(r.operators),
                "nur hier": len(r.only_here),
                "Linien nur hier": r.lines_only_here,
                "Fahrten/Tag": round(r.per_day, 1),
                "Echtzeitquote %": _pct(r.quote),
                "Ø Messdauer s": durations.get(r.stop_id),
                "nur hier gemessen": _join(list(r.only_here)),
                "ersetzbar durch": _join([names.get(s, s) for s in r.covered_by], 3) or "mehrere zusammen",
                "gemeinsam weglassbar": "✓" if r.stop_id in joint else "",
            }
        )
    order = {ESSENTIAL: 0, SHARED: 1, REPLACEABLE: 2, NO_TRIPS: 3}
    return sorted(
        out,
        key=lambda d: (
            order[d["Bewertung"]],
            -d["nur hier"],
            -d["Linien nur hier"],
            *ui.name_key(d["Haltestelle"]),
        ),
    )


def spare_order(
    rows: list[metrics.StopCoverage], durations: dict[str, float], names: dict[str, str]
) -> list[str]:
    """Haltestellen ohne eigenen Beitrag, längste Messdauer zuerst (spart am meisten), dann nach Name."""
    spare = [r.stop_id for r in rows if r.operators and not r.only_here and not r.lines_only_here]
    return sorted(spare, key=lambda sid: (-(durations.get(sid) or 0.0), *ui.name_key(names.get(sid) or sid)))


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
    st.header("Abdeckung", help=INTRO_HELP)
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
    tok = cache.token(conn, now)
    base = (since, until, cfg.metrics.horizon_min, with_hidden)  # wovon die Fahrten abhängen
    active = [e.hafas_id for e in entries if e.active and e.hafas_id]
    # Nur aktive Haltestellen: gelöschte/deaktivierte haben noch Messdaten im Zeitraum, werden aber nicht mehr
    # gemessen – sie würden Betreiber scheinbar abdecken (und stünden als HAFAS-Nummer in den Tabellen).
    keep = set(active)
    names = {e.hafas_id: e.name for e in entries if e.hafas_id}

    def evaluate() -> tuple[
        Any, ...
    ]:  # teurer Teil, einmal je Datenstand (Haltestellen/Betreiber im Datenstand)
        all_states = [
            s
            for s in cache.trip_states(conn, tok, since, until, cfg.metrics.horizon_min, metrics.OpFilter())
            if s.stop_id in keep
        ]
        states = [s for s in all_states if ops.keep(s.operator)]
        stop_cov = metrics.stop_coverage(states, days, active)
        durations = metrics.mean_durations(conn, since)
        return (
            all_states,
            states,
            metrics.operator_coverage(states, days, cfg.tz),
            metrics.coverage_by(states, days, cfg.tz, lambda s: view.systems.get(s.operator, ())),
            stop_cov,
            durations,
            metrics.spare_stops(states, spare_order(stop_cov, durations, names)),
        )

    found = cache.memo(tok, ("coverage", *base, str(cfg.tz)), evaluate)
    # Kopien: Aufrufer dürfen ihre Listen verändern, der Speicher bleibt heil
    all_states, states, op_cov, itcs_cov, stop_cov = (list(x) for x in found[:5])
    durations, joint = dict(found[5]), list(found[6])
    measured = {r.key for r in op_cov}
    unseen = sorted(
        (op for op in view.systems if op not in measured and (with_hidden or op not in view.hidden)),
        key=str.casefold,
    )
    op_tab = operator_rows(op_cov, view, names, cfg.tz, min_stops, min_per_day)
    itcs_tab = itcs_rows(
        itcs_cov,
        view,
        measured,
        min_stops,
        min_per_day,
    )
    stop_tab = stop_rows(stop_cov, names, durations, frozenset(joint))
    feed = cache.memo(
        tok,
        ("feed", *base),
        lambda: feed_data(conn, view, states, frozenset() if with_hidden else view.hidden, all_states),
    )

    st.markdown(summary(op_tab, itcs_tab, stop_tab, len(unseen)))  # nur Zahlen
    if not view.has_itcs:
        st.info(
            "Ohne ITCS-Zuordnung fehlen die Angaben zu ITCS und rms-RBL – Liste auf der Seite "
            "„Betreiber & ITCS verwalten“ einfügen."
        )

    known = gaps.load(conn)
    hint = rt_hinter(feed, op_cov, known)
    t_area, t_opt, t_gaps, t_ops, t_itcs, t_unseen = st.tabs(
        ["RMV-Gebiet", "Optimieren", "Lücken", "Betreiber", "ITCS", f"Nie gemessen ({len(unseen)})"]
    )
    with t_area:
        feed_section(conn, feed, now, cfg.tz)
    with t_opt:
        _optimize(op_tab, stop_tab, unseen, view)
        _swap(
            feed,
            [names.get(sid) or sid for sid in joint],
            durations,
            joint,
            [e.name for e in entries],
            [where for (sid, _name), where in db.load_places(conn).items() if sid in keep],
            None
            if feed is None
            else suggest_goals(
                feed,
                op_cov,
                itcs_cov,
                view,
                frozenset() if with_hidden else view.hidden,
                min_stops,
                min_per_day,
            ),
            lambda key, compute: cache.memo(tok, (*base, min_stops, min_per_day, *key), compute),
            conn,
            {e.hafas_id: e.rowid for e in entries if e.hafas_id},
            datetime.now(cfg.tz),  # Anlegen/Tauschen: echte Uhrzeit, nicht der Stand der Seite
            hint,
        )
    with t_gaps:
        gaps_section(
            conn,
            lambda max_quote: cache.memo(
                tok,
                ("gaps", *base, str(cfg.tz), max_quote),
                lambda: metrics.realtime_gaps(states, days, cfg.tz, max_quote),
            ),
            names,
            metrics.first_days(conn),
            known,
            cfg.tz,
            datetime.now(cfg.tz),
        )
    with t_ops:
        ui.table(op_tab, _QUOTE_COL)
    with t_itcs:
        if itcs_tab:
            st.caption("Ein Betreiber mit mehreren Systemen zählt bei jedem davon.")
            ui.table(itcs_tab, _QUOTE_COL)
        else:
            st.info("Keine ITCS-Zuordnung gepflegt.")
    with t_unseen:
        st.caption("Betreiber aus der ITCS-Zuordnung, die im Zeitraum an keiner Haltestelle vorkamen.")
        ui.table(
            [
                {
                    "Betreiber": op,
                    "ITCS": ", ".join(view.systems[op]),
                    "rms-RBL": rms_label(view, op),
                }
                for op in sorted(unseen, key=lambda o: (_rms_first(rms_label(view, o)), o.casefold()))
            ],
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
        ui.table(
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
        )
        st.caption(
            "Tipp: eine Haltestelle in der Gegend der bisherigen wählen, an der der Betreiber mit mehr "
            "Linien "
            "fährt (Abfahrtstafel in der RMV-Auskunft ansehen)."
        )
    else:
        st.success("Kein Betreiber dünn abgedeckt.")

    spare = [s for s in stop_tab if s["Bewertung"] == REPLACEABLE]
    together = [s for s in spare if s["gemeinsam weglassbar"]]
    saved = sum(s["Ø Messdauer s"] or 0 for s in together)
    st.markdown(
        f"**2. Ohne eigenen Beitrag** – {len(spare)} Haltestellen, deren Betreiber und Linien alle auch an "
        f"anderen erfasst werden; davon {len(together)} gemeinsam weglassbar (zusammen ca. {saved:.0f} s "
        "Messzeit je Runde)"
    )
    if spare:
        ui.table(
            [
                {
                    k: s[k]
                    for k in (
                        "Haltestelle",
                        "Betreiber",
                        "Fahrten/Tag",
                        "Ø Messdauer s",
                        "ersetzbar durch",
                        "gemeinsam weglassbar",
                    )
                }
                for s in spare
            ],
        )
        st.caption(
            "Jede einzeln ist ersetzbar. Zwei können sich aber gegenseitig abdecken – ohne ✓ ginge beim "
            "gleichzeitigen Weglassen etwas verloren. Vorher prüfen, ob die Haltestelle aus anderen Gründen "
            "gebraucht wird (eigener Alarm „Keine Echtzeit an Haltestelle“, wichtiger Knoten)."
        )

    essential = [s for s in stop_tab if s["Bewertung"] == ESSENTIAL]
    st.markdown(
        f"**3. Unverzichtbar** – {len(essential)} Haltestellen sind für mindestens einen Betreiber der "
        "einzige Messpunkt"
    )
    if essential:
        ui.table(
            [
                {k: s[k] for k in ("Haltestelle", "nur hier", "Linien nur hier", "nur hier gemessen")}
                for s in essential
            ],
        )


ITCS_PREFIX = "ITCS "  # Ziele in Vorschlägen: Betreiber heißen wie in der Auskunft, ITCS mit Vorsatz


def suggest_goals(
    feed: FeedData,
    op_cov: list[metrics.CoverageRow],
    itcs_cov: list[metrics.CoverageRow],
    view: operators.OperatorView,
    excluded_ops: frozenset[str],
    min_stops: int,
    min_per_day: float,
) -> metrics.SuggestGoals:
    """Ziele für Vorschläge mit gültigen Daten: je Fahrplan-Linie ihr Betreiber der Auskunft
    (wiedergefunden oder zugeordnet, ohne ausgeblendete) und dessen ITCS; Lücken = nie gemessen oder dünn
    (gleiche Schwelle wie oben auf der Seite)."""
    ops_by = {r.key: r for r in op_cov}
    itcs_by = {r.key: r for r in itcs_cov}
    targets: dict[tuple[str, str], tuple[str, ...]] = {}
    gap_map: dict[str, metrics.Gap] = {}

    def add_gap(key: str, row: metrics.CoverageRow | None, rms: bool) -> None:
        if key not in gap_map and (row is None or row.thin(min_stops, min_per_day)):
            gap_map[key] = metrics.Gap(len(row.stops) if row else 0, row.per_day if row else 0.0, rms)

    for ln in feed.cov.lines:
        found = feed.line_ops.get((ln.agency, ln.line)) or ({ln.operator} if ln.operator else set())
        ops = sorted((o for o in found if o not in excluded_ops), key=metrics.name_key)
        keys: list[str] = []
        for op in ops:
            keys.append(op)
            add_gap(op, ops_by.get(op), view.rms_class(op) is True)
            for itcs in view.systems.get(op, ()):
                keys.append(ITCS_PREFIX + itcs)
                add_gap(ITCS_PREFIX + itcs, itcs_by.get(itcs), view.rms.get(itcs, False))
        if keys:
            targets[(ln.agency, ln.line)] = tuple(dict.fromkeys(keys))
    return metrics.SuggestGoals(targets, gap_map, min_stops, min_per_day)


RT_UNKNOWN = "unbekannt (nie gemessen)"
RT_KNOWN = "bekannt ohne Echtzeit"
RT_NO_OPERATOR = "unbekannt (Betreiber nicht zugeordnet)"
Hint = Callable[[metrics.StopSuggestion], str]


def rt_hint(
    s: metrics.StopSuggestion,
    line_ops: dict[tuple[str, str], frozenset[str]],
    quotes: dict[str, metrics.QuoteRow],
    known: gaps.GapSet,
) -> str:
    """Bisherige Echtzeitquote der Betreiber, die ein Vorschlag bringt (Ziele und Betreiber seiner neuen
    Linien): „Lust 17 %, Müller unbekannt (nie gemessen)“. Bringt er nur Betreiber ohne Echtzeit, misst die
    neue Haltestelle vermutlich nur Lücken."""
    ops = [t for t in (*s.new_targets, *s.thin_targets) if not t.startswith(ITCS_PREFIX)]
    for line in s.new_lines:
        ops.extend(sorted(line_ops.get(line, ()), key=metrics.name_key))
    parts = []
    for op in dict.fromkeys(ops):
        if op in known.operators:
            parts.append(f"{op} {RT_KNOWN}")
        elif op in quotes and quotes[op].quote is not None:
            parts.append(f"{op} {_pct_text(quotes[op].quote)}")
        else:
            parts.append(f"{op} {RT_UNKNOWN}")
    if not parts:
        return RT_NO_OPERATOR if s.new_lines else "–"
    return _join(parts, 4)


def _pct_text(value: float | None) -> str:
    return "–" if value is None else f"{value * 100:.0f} %"


def rt_hinter(feed: FeedData | None, op_cov: list[metrics.CoverageRow], known: gaps.GapSet) -> Hint | None:
    """rt_hint mit den Daten der Seite; Betreiber je Fahrplan-Linie wie in suggest_goals."""
    if feed is None:
        return None
    line_ops = {
        (ln.agency, ln.line): feed.line_ops.get((ln.agency, ln.line))
        or (frozenset({ln.operator}) if ln.operator else frozenset())
        for ln in feed.cov.lines
    }
    quotes = {r.key: r.quote for r in op_cov}
    return lambda s: rt_hint(s, line_ops, quotes, known)


def suggestion_rows(sugg: list[metrics.StopSuggestion], hint: Hint | None = None) -> list[dict[str, Any]]:
    """Vorschläge neuer Haltestellen (Reihenfolge wie berechnet: jeder bringt etwas dazu)."""
    return [
        {
            "Nr.": i,
            "Haltestelle (Fahrplan)": s.name,
            "Kreis": gtfs.DISTRICTS.get(s.district, s.district),
            "erstmals gemessen": _join(s.new_targets, 4) or "–",
            "stärkt (dünn)": _join(s.thin_targets, 4) or "–",
            **({"Echtzeit bisher": hint(s)} if hint else {}),
            "neue Linien": len(s.new_lines),
            "Linien": _join([f"{line} ({agency})" for agency, line in s.new_lines], 6),
            "Abfahrten/Tag dieser Linien": s.departures,
        }
        for i, s in enumerate(sugg, 1)
    ]


def gain_text(s: metrics.StopSuggestion) -> str:
    """Was ein Vorschlag bringt, kurz: „2 erstmals, stärkt 1, +3 Linien“."""
    parts = []
    if s.new_targets:
        parts.append(f"{len(s.new_targets)} erstmals")
    if s.thin_targets:
        parts.append(f"stärkt {len(s.thin_targets)}")
    if s.new_lines:
        parts.append(f"+{len(s.new_lines)} Linie{'' if len(s.new_lines) == 1 else 'n'}")
    return ", ".join(parts) or "–"


def swap_rows(
    spare: list[str],
    sugg: list[metrics.StopSuggestion],
    durations: dict[str, float],
    ids: list[str],
    hint: Hint | None = None,
) -> list[dict[str, Any]]:
    """Tauschpaare: gemeinsam weglassbare Haltestelle (längste Messdauer zuerst) gegen den nächsten Vorschlag.
    `spare`: Namen, `ids`: zugehörige HAFAS-IDs (für die Messdauer)."""
    return [
        {
            "weglassen": name,
            "Ø Messdauer s": durations.get(sid),
            "verliert": "0 Betreiber, 0 Linien",
            "dafür neu": s.name,
            "Kreis": gtfs.DISTRICTS.get(s.district, s.district),
            "gewinnt": gain_text(s),
            **({"Echtzeit bisher": hint(s)} if hint else {}),
        }
        for name, sid, s in zip(spare, ids, sugg, strict=False)
    ]


ALL_DISTRICTS = "alle Kreise"
BY_DATA = "gültige Daten"
BY_LINES = "neue Linien"


def _swap(
    feed: FeedData | None,
    spare: list[str],
    durations: dict[str, float],
    spare_ids: list[str],
    known_names: list[str],
    places: list[tuple[float, float]],
    goals: metrics.SuggestGoals | None = None,
    remember: Callable[[tuple[Any, ...], Callable[[], Any]], Any] = lambda _key, compute: compute(),
    conn: sqlite3.Connection | None = None,
    rowids: dict[str, int] | None = None,
    now: datetime | None = None,
    hint: Hint | None = None,
) -> None:
    """Abschnitte 4 und 5; `remember(key, compute)`: Zwischenspeicher der Seite (cache.memo).
    Mit `conn`, `rowids` (HAFAS-ID → Haltestelle) und `now`: Zeile anklicken → anlegen bzw. tauschen."""
    msg = st.session_state.pop(_MSG_KEY, None)
    if msg:
        {"success": st.success, "error": st.error}[msg[0]](msg[1])
    st.markdown(
        f"**4. Neue Haltestelle** – die {metrics.SUGGEST_LIMIT} Orte, an denen eine weitere Haltestelle die "
        "Messung am meisten verbessert"
    )
    if feed is None or not feed.stored.stop_names:
        st.info(
            "Dafür den Fahrplan (neu) einlesen – die Namen der Fahrplan-Haltestellen fehlen noch:\n\n"
            f"`{FEED_COMMAND}`"
        )
        return
    choices = [ALL_DISTRICTS, *sorted(gtfs.DISTRICTS, key=lambda c: gtfs.DISTRICTS[c].casefold())]
    c1, c2 = st.columns([3, 2], vertical_alignment="bottom")
    pick = c1.selectbox(
        "Kreis",
        choices,
        format_func=lambda c: c if c == ALL_DISTRICTS else gtfs.DISTRICTS[c],
        key="cov_suggest_district",
    )
    by = c2.radio("Reihenfolge", [BY_DATA, BY_LINES], horizontal=True, key="cov_suggest_order")
    unseen = {(ln.agency, ln.line): ln.departures for ln in feed.cov.lines if not ln.seen}
    sugg: list[metrics.StopSuggestion] = remember(
        ("suggest", pick, by),
        lambda: metrics.suggest_stops(
            feed.stored.stop_lines,
            feed.stored.stop_names,
            unseen,
            known_names,
            None if pick == ALL_DISTRICTS else pick,
            skip_places=places,
            goals=goals if by == BY_DATA else None,
        ),
    )
    if not sugg:
        st.success("Keine Fahrplan-Haltestelle mit nicht gesehenen Linien gefunden.")
        return
    round_ = st.session_state.get(_ROUND_KEY, 0)  # neuer Schlüssel nach jeder Aktion: Auswahl aufheben
    can_write = conn is not None and now is not None
    event = ui.table(
        suggestion_rows(sugg, hint),
        **_selectable(can_write, f"cov_sugg_sel_{round_}"),
    )
    picked = _selected(event, len(sugg))
    if conn is not None and now is not None and picked is not None:
        _add_form(conn, sugg[picked], now)
    elif can_write:
        st.caption("Zeile anklicken (Kästchen links), um die Haltestelle anzulegen.")
    st.caption(
        "Reihenfolge „gültige Daten“: zuerst Betreiber/ITCS, die hier erstmals gemessen würden, dann "
        "dünne (Schwelle oben auf der Seite), die einen Messpunkt dazubekommen – jeweils rms-RBL zuerst –, "
        "dann neue Linien. Schrittweise: jede Zeile zählt nur, was die Zeilen darüber nicht schon bringen "
        "(ein dünner Betreiber zählt, bis er mit den Abfahrten laut Fahrplan die Schwelle erreicht). "
        "Abfahrten = der neuen Linien im ganzen Gebiet. „Echtzeit bisher“: Quote der Betreiber an den "
        "bisherigen Haltestellen – „unbekannt“ heißt noch nie gemessen, 0 % heißt: die neue Haltestelle "
        "misst vermutlich nur eine Lücke (Reiter „Lücken“). Der Name stammt aus dem Fahrplan und muss nicht "
        "genau dem Vorschlag der RMV-Auskunft entsprechen – vor dem Anlegen dort nachsehen. Ausgeblendete "
        "Betreiber und „nicht zählen“ sind nicht dabei."
    )
    st.markdown(
        f"**5. Tauschpaare** – gemeinsam weglassbare Haltestelle gegen den nächsten Vorschlag "
        f"({min(len(spare), len(sugg))})"
    )
    if spare:
        pairs = swap_rows(spare, sugg, durations, spare_ids, hint)
        event = ui.table(
            pairs,
            **_selectable(can_write, f"cov_swap_sel_{round_}"),
        )
        picked = _selected(event, len(pairs))
        old = (rowids or {}).get(spare_ids[picked]) if picked is not None else None
        if conn is not None and now is not None and picked is not None and old is not None:
            _swap_form(conn, old, spare[picked], sugg[picked], now)
        st.caption(
            "Gleiche Messzeit, mehr Nutzen: links geht nichts verloren (gemeinsam weglassbar), rechts kommt "
            "dazu, was Vorschlag 4 bringt. Paar anklicken → „Tauschen“: die neue Haltestelle wird angelegt, "
            "die alte deaktiviert (nicht gelöscht, Verlauf bleibt; auf der Seite „Haltestellen“ → Verwalten "
            "wieder aktivierbar). Den Namen vorher in der RMV-Auskunft prüfen."
        )
    else:
        st.caption("Keine Haltestelle ist ohne Verlust weglassbar – neue Haltestellen nur zusätzlich.")


GAP_ALL = "alle"
GAP_OPEN = "nur offene"
GAP_KNOWN = "nur bekannte"
_GAP_MSG = "cov_gap_msg"


def gap_rows(
    found: list[metrics.GapRow],
    names: dict[str, str],
    first: dict[str, Any],
    known: gaps.GapSet,
    tz: Any,
    notes: dict[tuple[str, str], str] | None = None,
) -> list[dict[str, Any]]:
    """Lückenliste zum Weitergeben: je Betreiber bzw. Linie Quote, Fahrten/Tag, Haltestellen, seit wann."""
    notes = notes or {}
    rows = []
    for g in found:
        c = g.coverage
        is_known = known.covers(g.line, g.operator) if g.line else g.operator in known.operators
        since = first.get(g.operator)
        rows.append(
            {
                "Art": "Linie" if g.line else "Betreiber",
                "Betreiber": g.operator,
                "Linie": g.line or "(alle)",
                "Status": RT_KNOWN if is_known else "offen",
                "Echtzeitquote %": _pct(c.quote),
                "Fahrten mit Echtzeit": c.quote.with_rt,
                "Fahrten/Tag": round(c.per_day, 1),
                "Haltestellen": len(c.stops),
                "an Haltestellen": _join([names.get(sid) or sid for sid in c.stops], 6),
                "Betreiber gemessen seit": since.strftime("%d.%m.%Y") if since else "–",
                "zuletzt gesehen": c.last_seen.astimezone(tz).strftime("%d.%m.%Y %H:%M")
                if c.last_seen
                else "–",
                "Notiz": notes.get((g.operator, g.line), notes.get((g.operator, ""), "")) if is_known else "",
            }
        )
    return rows


def _csv_cell(value: Any) -> Any:
    if isinstance(value, float):
        return str(value).replace(".", ",")
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value  # Excel: Text, keine Formel (Namen kommen aus der Auskunft)
    return value


def csv_bytes(rows: list[dict[str, Any]]) -> bytes:
    """CSV für Excel (Semikolon, Komma als Dezimaltrennzeichen, UTF-8 mit BOM, keine Formeln)."""
    out = io.StringIO()
    if rows:
        w = csv.DictWriter(out, fieldnames=list(rows[0]), delimiter=";", lineterminator="\r\n")
        w.writeheader()
        for r in rows:
            w.writerow({k: _csv_cell(v) for k, v in r.items()})
    return ("\ufeff" + out.getvalue()).encode("utf-8")


def gaps_section(
    conn: sqlite3.Connection,
    compute: Callable[[float], list[metrics.GapRow]],
    names: dict[str, str],
    first: dict[str, Any],
    known: gaps.GapSet,
    tz: Any,
    now: datetime,
) -> None:
    """Reiter „Lücken“: Liste + CSV, markieren als „bekannt ohne Echtzeit“ und Markierung entfernen."""
    msg = st.session_state.pop(_GAP_MSG, None)
    if msg:
        st.success(msg)
    c1, c2 = st.columns([2, 3], vertical_alignment="bottom")
    limit = c1.slider(
        "Echtzeitquote höchstens %", 0, 100, int(metrics.GAP_MAX_QUOTE * 100), 5, key="cov_gap_max"
    )
    show = c2.radio("Zeigen", [GAP_ALL, GAP_OPEN, GAP_KNOWN], horizontal=True, key="cov_gap_show")
    marked = gaps.listing(conn)
    notes = {(g.operator, g.line): g.note for g in marked}
    rows = gap_rows(compute(limit / 100), names, first, known, tz, notes)
    if show != GAP_ALL:
        rows = [r for r in rows if (r["Status"] == RT_KNOWN) == (show == GAP_KNOWN)]
    n_ops = sum(1 for r in rows if r["Art"] == "Betreiber")
    st.markdown(
        f"**{n_ops} Betreiber und {len(rows) - n_ops} Linien** mit höchstens {limit} % Echtzeit im Zeitraum "
        "– zum Weitergeben an Betreiber oder Leitstelle."
    )
    if not rows:
        st.success("Keine Lücken in dieser Auswahl.")
    else:
        round_ = st.session_state.get(_ROUND_KEY, 0)
        event = ui.table(
            rows,
            {**_QUOTE_COL, "Status": st.column_config.TextColumn("Status", width="medium")},
            on_select="rerun",
            selection_mode="multi-row",
            key=f"cov_gap_sel_{round_}",
        )
        st.download_button(
            "Lückenliste als CSV (Excel)",
            csv_bytes(rows),
            file_name=f"echtzeit-luecken-{now:%Y-%m-%d}.csv",
            mime="text/csv",
            key="cov_gap_csv",
        )
        picked = [rows[i] for i in _selected_rows(event, len(rows)) if rows[i]["Status"] != RT_KNOWN]
        if picked:
            with st.form("cov_gap_mark"):
                st.markdown(
                    f"**{len(picked)} als „bekannt ohne Echtzeit“ markieren**: "
                    + _join([_gap_label(r) for r in picked], 6)
                )
                note = st.text_input("Notiz (z. B. Ansprechpartner, Datum der Rückfrage)", max_chars=200)
                if st.form_submit_button("Markieren"):
                    items = [(r["Betreiber"], "" if r["Art"] == "Betreiber" else r["Linie"]) for r in picked]
                    n = gaps.mark(conn, items, note, now)
                    st.session_state[_GAP_MSG] = f"{n} markiert."
                    st.session_state[_ROUND_KEY] = round_ + 1
                    st.rerun()
        else:
            st.caption("Zeilen anklicken (Kästchen links), um sie als „bekannt ohne Echtzeit“ zu markieren.")
    st.caption(
        "„Bekannt ohne Echtzeit“: kein Alarm „Keine Echtzeit an Haltestelle“ (diese Fahrten zählen dort "
        "nicht mit) und kein „Nie Echtzeit“ mehr; in allen Quoten zählen sie weiter. Zeigt die Auskunft "
        "für sie "
        "doch Prognosen, meldet der Hinweis „Echtzeit neu da“. Linien = Liniennummer + Betreiber. "
        "„Betreiber gemessen seit“ aus den Tageswerten; Quote und Fahrten im gewählten Zeitraum."
    )
    if marked:
        with st.expander(f"Markiert als „bekannt ohne Echtzeit“ ({len(marked)})"):
            ui.table(
                [
                    {
                        "Betreiber": g.operator,
                        "Linie": g.line or "(alle)",
                        "Notiz": g.note,
                        "seit": db.from_db_ts(g.created).astimezone(tz).strftime("%d.%m.%Y"),
                    }
                    for g in marked
                ]
            )
            labels = {g.label: g for g in marked}
            drop = st.selectbox("Markierung entfernen", ["–", *labels], key="cov_gap_drop")
            if drop != "–" and st.button("Entfernen", key="cov_gap_drop_btn"):
                g = labels[drop]
                gaps.unmark(conn, g.operator, g.line, now)
                st.session_state[_GAP_MSG] = f"Markierung entfernt: {drop}"
                st.rerun()


def _gap_label(row: dict[str, Any]) -> str:
    return row["Betreiber"] if row["Art"] == "Betreiber" else f"{row['Linie']} · {row['Betreiber']}"


def _selected_rows(event: Any, size: int) -> list[int]:
    try:
        rows = list(event.selection.rows)
    except AttributeError:
        return []
    return [r for r in rows if 0 <= r < size]


_MSG_KEY = "cov_stop_msg"
_ROUND_KEY = "cov_stop_round"
RMV_NAME_LABEL = "Name in der RMV-Auskunft"
RMV_NAME_HELP = (
    "Genau wie im Vorschlag der RMV-Auskunft (Eingabefeld „Von“) – der Fahrplanname weicht manchmal ab. "
    "Die HAFAS-ID ermittelt der Collector bei der nächsten Messung."
)


def _selectable(on: bool, key: str) -> dict[str, Any]:
    """Zusatzangaben für ui.table: eine Zeile anklickbar (nur mit Schreibzugriff)."""
    return {"on_select": "rerun", "selection_mode": "single-row", "key": key} if on else {}


def _selected(event: Any, size: int) -> int | None:
    """Gewählte Zeile einer Tabelle mit Auswahl (st.dataframe on_select), sonst None."""
    try:
        rows = list(event.selection.rows)
    except AttributeError:
        return None
    return rows[0] if rows and 0 <= rows[0] < size else None


def add_suggested(conn: sqlite3.Connection, name: str, now: datetime) -> tuple[str, str]:
    """Vorschlag als Haltestelle anlegen; Rückgabe (Art, Meldung) für st.success/st.error."""
    try:
        entry = stops.add_stop(conn, name, now)
    except stops.StopError as exc:
        return ("error", str(exc))
    if entry.hafas_id:
        return ("success", f"„{entry.name}“ wiederhergestellt (HAFAS-ID {entry.hafas_id}, mit Verlauf).")
    return (
        "success",
        f"„{entry.name}“ angelegt – die HAFAS-ID ermittelt der Collector bei der nächsten Messung.",
    )


def swap_stop(conn: sqlite3.Connection, old_rowid: int, new_name: str, now: datetime) -> tuple[str, str]:
    """Tausch: neue Haltestelle anlegen, dann die alte deaktivieren (nicht löschen). Scheitert das Anlegen,
    bleibt die alte unverändert aktiv."""
    kind, text = add_suggested(conn, new_name, now)
    if kind != "success":
        return (kind, text)
    old = stops.get(conn, old_rowid)
    stops.set_active(conn, old_rowid, False, now)
    return ("success", f"{text} „{old.name}“ deaktiviert (Verlauf bleibt).")


def _done(result: tuple[str, str]) -> None:
    """Meldung merken, Auswahl aufheben, Seite neu aufbauen."""
    st.session_state[_MSG_KEY] = result
    st.session_state[_ROUND_KEY] = st.session_state.get(_ROUND_KEY, 0) + 1
    st.rerun()


def _add_form(conn: sqlite3.Connection, s: metrics.StopSuggestion, now: datetime) -> None:
    with st.form(f"cov_add_{s.name}", border=True):
        name = st.text_input(RMV_NAME_LABEL, s.name, max_chars=stops.NAME_MAX, help=RMV_NAME_HELP)
        if st.form_submit_button("Haltestelle anlegen", type="primary"):
            _done(add_suggested(conn, name, now))


def _swap_form(
    conn: sqlite3.Connection, old_rowid: int, old_name: str, s: metrics.StopSuggestion, now: datetime
) -> None:
    with st.form(f"cov_swap_{old_rowid}_{s.name}", border=True):
        name = st.text_input(RMV_NAME_LABEL, s.name, max_chars=stops.NAME_MAX, help=RMV_NAME_HELP)
        sure = st.checkbox(f"Ja, „{old_name}“ deaktivieren und die neue Haltestelle anlegen")
        if st.form_submit_button("Tauschen", type="primary"):
            if sure:
                _done(swap_stop(conn, old_rowid, name, now))
            else:
                _done(("error", "Bitte den Tausch erst mit dem Haken bestätigen."))


AUTO = "(automatisch)"
IGNORED = "(nicht zählen)"
INTRO_HELP = (
    "Wie gut erfassen die abgefragten Haltestellen die Betreiber und ITCS-Systeme? „Dünn“ = an weniger "
    "Haltestellen oder mit weniger Fahrten je Tag als eingestellt – dort kann ein Ausfall unbemerkt bleiben "
    "oder ein Alarm auf wenigen Fahrten beruhen. Je Haltestelle (Beitrag, Linien nur hier): Seite "
    "„Haltestellen“. Es zählen nur **aktive** Haltestellen: gelöschte und deaktivierte nicht, auch wenn ihre "
    "Messdaten noch im Zeitraum liegen. "
    "Jede Tabelle lässt sich über das Symbol oben rechts als CSV herunterladen."
)
FEED_HELP = (
    "Grundgesamtheit: alle Abfahrten im RMV-Gebiet laut Soll-Fahrplan (DELFI) an einem Werktag. "
    "**Linie gesehen**: Die Linie fuhr im Zeitraum an einer unserer Haltestellen ab (gleiche Liniennummer an "
    "einer Fahrplan-Haltestelle im Umkreis von 300 m) – dann zählen alle ihre Abfahrten im Gebiet. "
    "**Betreiber gemessen**: weiter gefasst, der Betreiber der Linie kam vor – seine Echtzeitquote ist damit "
    "bekannt, auch für Fahrten anderswo. Lücken: Reiter „Landkreise“ (wo) und „Fahrplan-Betreiber“ (wer)."
)


def _thousands(n: int) -> str:
    return f"{n:,}".replace(",", ".")


def _share(value: float | None) -> float | None:
    return None if value is None else round(value * 100, 1)


_SHARE_COLS = {k: ui.quote_column(k) for k in ("Betreiber gemessen %", "Linien gesehen %")}


def district_rows(cov: metrics.FeedCoverage) -> list[dict[str, Any]]:
    """Landkreise: geringste Abdeckung zuerst."""
    out = [
        {
            "Landkreis / Stadt": gtfs.DISTRICTS.get(d.key, d.key),
            "Abfahrten/Tag": d.departures,
            "Betreiber gemessen %": _share(d.op_share),
            "Linien gesehen %": _share(d.line_share),
            "nicht erfasst (Abfahrten)": d.departures - d.op_covered,
        }
        for d in cov.districts
    ]
    return sorted(
        out,
        key=lambda r: (
            r["Betreiber gemessen %"] if r["Betreiber gemessen %"] is not None else 101.0,
            r["Landkreis / Stadt"].casefold(),
        ),
    )


def agency_rows(cov: metrics.FeedCoverage) -> list[dict[str, Any]]:
    """Fahrplan-Betreiber: nicht gemessene zuerst, darin die mit den meisten Abfahrten."""
    out = []
    for m, sh in cov.agencies:
        out.append(
            {
                "Fahrplan-Betreiber": m.agency,
                "Betreiber in der Auskunft": m.operator or ", ".join(m.via_lines) or "–",
                "Zuordnung": _how(m),
                "gemessen": "ja" if sh.op_covered else "nein",
                "Abfahrten/Tag": sh.departures,
                "Linien gesehen %": _share(sh.line_share),
            }
        )
    return sorted(
        out, key=lambda r: (r["gemessen"] == "ja", -r["Abfahrten/Tag"], r["Fahrplan-Betreiber"].casefold())
    )


def _how(m: metrics.AgencyMatch) -> str:
    """Wie der Fahrplan-Betreiber zugeordnet ist (Spalte „Zuordnung“)."""
    if m.manual:
        return "von Hand"
    if m.operator and metrics.norm_operator(m.operator) == metrics.norm_operator(m.agency):
        return "gleicher Name"
    if m.operator:
        return "über Linien"
    return "mehrere (über Linien)" if m.via_lines else "keine"


def line_rows(cov: metrics.FeedCoverage) -> list[dict[str, Any]]:
    return [
        {
            "Linie": r.line,
            "Fahrplan-Betreiber": r.agency,
            "Betreiber in der Auskunft": r.operator or "–",
            "Abfahrten/Tag": r.departures,
            "Betreiber gemessen": "ja" if r.measured else "nein",
            "Linie gesehen": "ja" if r.seen else "nein",
        }
        for r in cov.lines
    ]


FEED_COMMAND = "cd /opt/rmv-monitor && sudo docker compose run --rm collector nice -n 19 rmv-monitor fahrplan"


@dataclass(frozen=True)
class FeedData:
    """Fahrplan und Abgleich mit den Messungen – einmal je Seitenaufruf berechnet (Reiter RMV-Gebiet und
    Optimieren nutzen dasselbe)."""

    stored: gtfs.Stored
    manual: dict[str, str]
    known: set[str]
    line_ops: dict[tuple[str, str], frozenset[str]]
    cov: metrics.FeedCoverage


def feed_data(
    conn: sqlite3.Connection,
    view: operators.OperatorView,
    states: list[metrics.TripState],
    excluded_ops: frozenset[str],
    all_states: list[metrics.TripState] | None = None,
) -> FeedData | None:
    """`states`: angezeigte Fahrten; `all_states`: auch die ausgeblendeter Betreiber (für den Linienabgleich,
    damit deren Linien aus der Grundgesamtheit fallen). None, wenn noch kein Fahrplan eingelesen ist."""
    stored = gtfs.load(conn)
    if stored is None:
        return None
    manual = gtfs.mapping(conn)
    agencies = sorted({v.agency for v in stored.rows}, key=lambda a: (a.casefold(), a))
    known = {s.operator for s in states if s.operator} | set(view.systems) | set(view.hidden)
    line_ops = metrics.line_operators(
        states if all_states is None else all_states, db.load_places(conn), stored.stop_lines
    )
    matches = metrics.match_agencies(agencies, known, manual, gtfs.IGNORE, line_ops)
    cov = metrics.feed_coverage(stored.rows, matches, states, excluded_ops, gtfs.DISTRICTS, line_ops)
    return FeedData(stored, manual, known, line_ops, cov)


def feed_section(conn: sqlite3.Connection, feed: FeedData | None, now: datetime, tz: Any) -> None:
    if feed is None:
        st.info(
            "Noch kein Fahrplan eingelesen. Auf dem Server einmal (danach monatlich) ausführen – siehe "
            "Hilfe bzw. docs/betrieb.md, Abschnitt „Fahrplan für die Abdeckungsquote“:\n\n"
            f"`{FEED_COMMAND}`"
        )
        return
    stored, manual, known, line_ops, cov = feed.stored, feed.manual, feed.known, feed.line_ops, feed.cov
    t = cov.total

    c1, c2, c3 = st.columns(3)
    c1.metric("Betreiber gemessen", f"{_share(t.op_share) or 0:.1f} %".replace(".", ","), help=FEED_HELP)
    c2.metric("Linien gesehen", f"{_share(t.line_share) or 0:.1f} %".replace(".", ","), help=FEED_HELP)
    c3.metric("Abfahrten/Tag laut Fahrplan", _thousands(t.departures))
    age = (now - stored.imported).days
    st.caption(
        f"Fahrplan: Stichtag {stored.day:%d.%m.%Y} (Werktag), eingelesen "
        f"{stored.imported.astimezone(tz):%d.%m.%Y}"
        f"{' – älter als 45 Tage, bitte neu einlesen' if age > 45 else ''}. "
        f"Nicht gezählt: {_thousands(cov.excluded)} Abfahrten (ausgeblendete Betreiber, „nicht zählen“)."
    )
    for w in stored.warnings:
        st.warning(w)
    if not stored.stop_lines:
        st.warning(
            "Fahrplan vor dem Update eingelesen: Linien werden nur über die Zuordnung erkannt. Einmal neu "
            f"einlesen: `{FEED_COMMAND}`"
        )

    t_dist, t_ag, t_lines, t_map = st.tabs(["Landkreise", "Fahrplan-Betreiber", "Linien", "Zuordnung"])
    with t_dist:
        ui.table(district_rows(cov), _SHARE_COLS)
    with t_ag:
        st.caption(
            "„über Linien“ = seine Linien wurden an unseren Haltestellen wiedergefunden. „mehrere“ = "
            "Aufgabenträger mit Linien verschiedener Betreiber (z. B. traffiQ): zählt je Linie. „keine“ = "
            "nichts wiedergefunden – bei Bedarf im Reiter „Zuordnung“ von Hand nachtragen."
        )
        ui.table(agency_rows(cov), _SHARE_COLS)
    with t_lines:
        ui.table(line_rows(cov))
    with t_map:
        _mapping_editor(conn, cov, manual, known, now, line_ops)


def _auto_text(found: metrics.AgencyMatch | None) -> str:
    if found is None:
        return "–"
    if found.operator:
        return found.operator
    return f"mehrere: {', '.join(found.via_lines)}" if found.via_lines else "–"


def mapping_table(
    cov: metrics.FeedCoverage, manual: dict[str, str], auto: dict[str, metrics.AgencyMatch]
) -> list[dict[str, Any]]:
    """Zuordnung zum Bearbeiten: ohne Treffer zuerst (dort ist etwas zu tun), dann nach Abfahrten."""
    out = []
    for m, sh in cov.agencies:
        choice = AUTO
        if m.agency in manual:
            choice = IGNORED if manual[m.agency] == gtfs.IGNORE else manual[m.agency]
        found = auto.get(m.agency)
        out.append(
            {
                "Fahrplan-Betreiber": m.agency,
                "Abfahrten/Tag": sh.departures,
                "automatisch erkannt": _auto_text(found),
                "Zuordnung": choice,
            }
        )
    return sorted(
        out,
        key=lambda r: (
            r["automatisch erkannt"] != "–" or r["Zuordnung"] != AUTO,
            -r["Abfahrten/Tag"],
            r["Fahrplan-Betreiber"].casefold(),
        ),
    )


def editor_key(table: list[dict[str, Any]], manual: dict[str, str]) -> str:
    """Schlüssel der Bearbeitungstabelle: ändert sich mit Reihenfolge und gespeicherter Zuordnung.

    Streamlit merkt sich Bearbeitungen je Zeilennummer; ändert sich die Reihenfolge (z. B. nach dem Speichern
    oder anderem Zeitraum), landeten sie sonst beim falschen Fahrplan-Betreiber. Neuer Schlüssel = frische
    Tabelle (ungespeicherte Eingaben verfallen)."""
    state = json.dumps([[r["Fahrplan-Betreiber"] for r in table], sorted(manual.items())], ensure_ascii=False)
    return f"feed_map_{zlib.crc32(state.encode()):08x}"


def mapping_from_table(rows: list[dict[str, Any]]) -> dict[str, str]:
    """Tabelle -> von Hand gepflegte Zuordnung (nur Einträge ungleich „automatisch“)."""
    out = {}
    for r in rows:
        choice = r.get("Zuordnung") or AUTO
        if choice == AUTO:
            continue
        out[str(r["Fahrplan-Betreiber"])] = gtfs.IGNORE if choice == IGNORED else str(choice)
    return out


def _mapping_editor(
    conn: sqlite3.Connection,
    cov: metrics.FeedCoverage,
    manual: dict[str, str],
    known: set[str],
    now: datetime,
    line_ops: dict[tuple[str, str], frozenset[str]] | None = None,
) -> None:
    msg = st.session_state.pop("feed_map_msg", None)
    if msg:
        st.success(msg)
    st.caption(
        "Welcher Betreiber der Auskunft gehört zu welchem Fahrplan-Betreiber? „(automatisch)“ = gleicher "
        "Name "
        "(ohne Rechtsform). „(nicht zählen)“ = gehört nicht zur Grundgesamtheit (z. B. Fernverkehr)."
    )
    options = [AUTO, IGNORED, *sorted(known | {v for v in manual.values() if v}, key=str.casefold)]
    auto = metrics.match_agencies([m.agency for m, _s in cov.agencies], known, {}, gtfs.IGNORE, line_ops)
    table = mapping_table(cov, manual, auto)
    edited = st.data_editor(
        table,
        hide_index=True,
        disabled=["Fahrplan-Betreiber", "Abfahrten/Tag", "automatisch erkannt"],
        column_config={
            "Zuordnung": st.column_config.SelectboxColumn("Zuordnung", options=options, required=True)
        },
        key=editor_key(table, manual),
    )
    if st.button("Zuordnung speichern", key="feed_map_save"):
        rows = edited if isinstance(edited, list) else edited.to_dict("records")
        new = mapping_from_table(rows)
        # Einträge für Fahrplan-Betreiber, die im aktuellen Fahrplan fehlen, bleiben erhalten
        current = {r["Fahrplan-Betreiber"] for r in table}
        new.update({a: op for a, op in manual.items() if a not in current})
        n = gtfs.save_mapping(conn, new, now)
        st.session_state["feed_map_msg"] = (
            f"Zuordnung gespeichert ({n} {'Änderung' if n == 1 else 'Änderungen'})."
        )
        st.rerun()
