"""Streamlit-Dashboard. Start: rmv-monitor-dashboard bzw. `streamlit run dashboard.py`.

Alle Zahlen kommen aus metrics.py – dieselbe Berechnung wie für die Alarme. Geschrieben werden nur die
Haltestellenliste (stops.py), die Einstellungen (settings.py) und Ausblendliste/ITCS-Zuordnung
(operators.py); Messdaten liest das Dashboard nur.
"""

from __future__ import annotations

import html
import re
import sqlite3
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import altair as alt
import streamlit as st

from rmv_monitor import (
    alarm_page,
    alerts,
    cache,
    config,
    coverage_page,
    db,
    history_page,
    metrics,
    operator_page,
    operators,
    report,
    settings,
    stops,
    stops_page,
    ui,
)


def _pct(q: float | None) -> str:
    return "–" if q is None else f"{q * 100:.1f} %".replace(".", ",")


def table_rows(
    rows: list[metrics.QuoteRow], key_title: str, min_trips: int
) -> tuple[list[dict[str, Any]], int]:
    """Zeilen ab `min_trips` Fahrten, meiste ohne Echtzeit zuerst; dazu Zahl der ausgeblendeten Zeilen."""
    shown = sorted(
        (r for r in rows if r.eligible >= min_trips), key=lambda r: (-r.without_rt, -r.eligible, r.key)
    )
    return [
        {
            key_title: r.key,
            "Echtzeitquote %": None if r.quote is None else round(r.quote * 100, 1),
            "Fahrten": r.eligible,
            "mit Echtzeit": r.with_rt,
            "ohne Echtzeit": r.without_rt,
            "Ausfälle": r.cancelled,
        }
        for r in shown
    ], len(rows) - len(shown)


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
    stop_id: str | None = None  # HAFAS-ID (None = wird eingerichtet)


def stop_light_data(
    conn: sqlite3.Connection,
    entries: list[stops.StopEntry],
    tz: tzinfo,
    now: datetime,
    ops: metrics.OpFilter | None = None,
) -> list[StopLight]:
    """Je aktiver Haltestelle der Zustand nach der letzten Messung (24 h), Reihenfolge wie die Liste."""
    runs = metrics.stop_runs(conn, now - timedelta(days=1), ops)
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
                stop_id=e.hafas_id,
            )
        )
    return out


def stop_lights(
    conn: sqlite3.Connection, entries: list[stops.StopEntry], tz: tzinfo, now: datetime
) -> list[dict[str, Any]]:
    """Ampel als Tabelle (Seite Haltestellen); fehlende Werte als „–“ statt „None“."""
    durations = metrics.mean_durations(conn, now - timedelta(days=1))

    def dur(stop_id: str | None) -> str:
        d = durations.get(stop_id or "")
        return "–" if d is None else f"{d:g} s".replace(".", ",")

    return [
        {
            "Status": metrics.PENDING_LABEL if x.status == "pending" else metrics.STATUS_LABELS[x.status],
            "Haltestelle": x.name,
            "Letzte Messung": x.last.strftime("%d.%m. %H:%M") if x.last else "",
            "Abfahrten": "–" if x.departures is None else x.departures,
            "mit Echtzeit": "–" if x.with_rt is None else x.with_rt,
            "Ø Dauer": dur(x.stop_id),
            "Hinweis": x.hint,
        }
        for x in stop_light_data(conn, entries, tz, now)
    ]


# Sechseck-Kacheln: Farbe = Status (metrics.stop_status), Füllstand von unten = Anteil mit Prognose.
# Farben mit weißer Schrift und Schatten: lesbar im hellen und im dunklen Design.
_HEX_CSS = (
    "<style>"
    # Wabe ohne feste Reihen: Kachel 160×184 + 3px Rand = 166px Raster; Reihen überlappen um ein Viertel
    # der Höhe (Reihenabstand 184 + 3 − 43 = 144px). Container-Abfragen (_HEX_ROWS) legen je Breite die
    # Kachelzahl n fest und rücken die erste Kachel jeder zweiten Reihe um eine halbe Kachel ein
    # (n, n−1, n, …) – feste Ränder statt shape-outside, damit Zoom/Rundung die Reihen nicht verschiebt.
    ".hex-main{display:flex}"
    ".hex-wabe{flex:1;min-width:0;container-type:inline-size;padding:4px 0 46px 0}"
    ".hex-grid{display:flex;flex-wrap:wrap;align-items:flex-start}"
    ".hex-grid>div{flex:none;margin:3px 3px -43px 3px}"
    ".hex{width:160px;height:184px;clip-path:polygon(50% 0,100% 25%,100% 75%,50% 100%,0 75%,0 25%);"
    "display:flex;flex-direction:column;align-items:center;justify-content:center;text-align:center;"
    "padding:40px 22px;box-sizing:border-box;color:#fff;text-shadow:0 1px 2px rgba(0,0,0,.85);"
    "font-size:12px;line-height:1.25;"
    "background:linear-gradient(to top,var(--full) var(--fill),var(--empty) var(--fill))}"
    ".hex b{font-size:13px;margin-bottom:4px;word-break:break-word}"
    # Name der Haltestelle: höchstens zwei Zeilen auf dunklem Grund, lesbar über hellem und dunklem Teil
    ".hex .sname{display:block;max-height:32px;overflow:hidden;line-height:16px;margin:0 0 4px 0;"
    "padding:0 5px;border-radius:4px;background:rgba(0,0,0,.28);flex-shrink:0}"
    ".hex small{opacity:.9}"
    ".hex-ok{--full:#1f9d48;--empty:#14532d}"
    ".hex-no_rt{--full:#c62828;--empty:#c62828}"
    ".hex-no_departures,.hex-failed,.hex-no_data{--full:#6b7280;--empty:#6b7280}"
    ".hex-pending{--full:#4b5563;--empty:#4b5563;opacity:.75}"
    # Alarm: rotes Sechseck dahinter, Kachel etwas kleiner – wirkt wie ein roter Rand
    ".hex-alarm{width:160px;height:184px;flex:none;display:flex;align-items:center;justify-content:center;"
    "clip-path:polygon(50% 0,100% 25%,100% 75%,50% 100%,0 75%,0 25%);background:#dc3c3d}"
    ".hex-alarm>.hex{width:146px;height:168px;padding:30px 16px}"
    ".hex-multi{--full:#4b5563;--empty:#4b5563}"
    # Zählung je Wabe: Punkte mit weißem Rand, damit sie auf jeder Kachelfarbe sichtbar sind
    # Waben Betreiber/ITCS: Zeilen als Blöcke, Name höchstens zwei Zeilen (passt sicher ins Sechseck)
    ".hex-g{padding:30px 12px;gap:2px;hyphens:auto}.hex-g>div{width:100%}"
    ".hex-alarm>.hex-g{padding:28px 10px}"
    ".hex .gname{display:block;max-height:30px;overflow:hidden;font-size:12px;line-height:15px;margin:0}"
    ".hex .dots{white-space:nowrap;margin-top:3px}"
    ".hex .dots i{display:inline-block;width:9px;height:9px;border-radius:50%;border:1.5px solid #fff;"
    "margin:0 2px 0 6px;vertical-align:-1px}"
    ".hex .dots i:first-child{margin-left:0}"
    ".hex .d-ok{background:#22c55e}.hex .d-no_rt{background:#ef4444}.hex .d-no_data{background:#9ca3af}"
    "</style>"
)
_HEX_PITCH = 166  # Kachelbreite + Rand links/rechts


def _hex_rows_css(max_per_row: int = 30) -> str:
    """Je Breite: Wabe genau n Kacheln breit (+1px gegen Rundung), jede zweite Reihe eine Kachel weniger und
    eingerückt – Muster wiederholt sich alle 2n−1 Kacheln, ab Kachel n+1."""
    rules = []
    for n in range(2, max_per_row + 1):
        lo, hi = n * _HEX_PITCH + 1, (n + 1) * _HEX_PITCH + 1
        rules.append(
            f"@container (width >= {lo}px) and (width < {hi}px){{.hex-grid{{width:{lo}px}}"
            f".hex-grid>div:nth-child({2 * n - 1}n+{n + 1}){{margin-left:{3 + _HEX_PITCH // 2}px}}}}"
        )
    return "<style>" + "".join(rules) + "</style>"


_HEX_ROWS = _hex_rows_css()
_HEX_TEXT = {
    "no_rt": "keine Prognose",
    "no_departures": "keine Abfahrten",
    "failed": "Messung gestört",
    "no_data": "noch keine Messung",
    "pending": "⏳ wird eingerichtet",
}


def alarmed_stops(active: list[sqlite3.Row]) -> set[str]:
    """HAFAS-IDs der Haltestellen mit aktivem Alarm (Schlüssel no_rt_stop:/collector:/implausible:<id>)."""
    out = set()
    for a in active:
        kind, _sep, stop_id = str(a["key"]).partition(":")
        if kind in ("no_rt_stop", "collector", "implausible") and stop_id:
            out.add(stop_id)
    return out


def hex_tiles(lights: list[StopLight], alarmed: set[str] | frozenset[str] = frozenset()) -> str:
    """HTML der Kacheln (eine Zeile, ohne Leerzeilen – sonst macht Markdown Code-Blöcke daraus).

    Haltestellen in `alarmed` (HAFAS-IDs) bekommen einen roten Rand und „⚠ Alarm“.
    """
    if not lights:
        return ""
    tiles = []
    for x in lights:
        fill = 100 if x.status != "ok" else round((x.share or 0) * 100)
        alarm = x.stop_id is not None and x.stop_id in alarmed
        lines = [f'<b class="sname">{html.escape(_short(x.name, 34))}</b>']
        if x.status in ("ok", "no_rt") and x.departures is not None:
            pct = round((x.share or 0) * 100)
            lines.append(f"{x.with_rt} / {x.departures} mit Prognose")
            lines.append(f"<b>{pct}&nbsp;%</b>")
        else:
            lines.append(_HEX_TEXT.get(x.status, ""))
        foot = [t for t in ("⚠ Alarm" if alarm else "", f"{x.last:%H:%M}" if x.last else "") if t]
        if foot:  # eine Zeile, damit die Kachel mit rotem Rand nicht überläuft
            lines.append(f"<small>{' · '.join(foot)}</small>")
        title = html.escape(" – ".join(t for t in (x.name, x.hint) if t), quote=True)
        tile = (
            f'<div class="hex hex-{x.status}" style="--fill:{fill}%" title="{title}">'
            + lines[0]  # Name ist ein Block: ohne <br> danach, sonst Leerzeile
            + "<br>".join(lines[1:])
            + "</div>"
        )
        tiles.append(f'<div class="hex-alarm">{tile}</div>' if alarm else tile)
    return (
        _HEX_CSS
        + _HEX_ROWS
        + '<div class="hex-main"><div class="hex-wabe"><div class="hex-grid">'
        + "".join(tiles)
        + "</div></div></div>"
    )


_STOP_ICON = {"ok": "🟢", "no_rt": "🔴", "no_data": "⚪"}


def _short(name: str, limit: int = 42) -> str:
    return name if len(name) <= limit else name[: limit - 1].rstrip() + "…"


def alarmed_operators(active: list[sqlite3.Row]) -> set[str]:
    """Betreiber mit aktivem Alarm (Schlüssel …:operator:<Name>)."""
    return {str(a["key"]).split(":operator:", 1)[1] for a in active if ":operator:" in str(a["key"])}


def group_tiles(
    groups: list[metrics.GroupLight],
    stop_names: dict[str, str],
    members: dict[str, set[str]],
    alarmed: set[str],
    note: dict[str, str] | None = None,
) -> str:
    """Waben je Betreiber oder ITCS-System, mit Zählung der Haltestellen grün/rot/grau.

    `members`: Wabe -> Betreiber (für Alarmrand und Hinweis), `note`: Zusatzzeile (z. B. „rms-RBL“).
    """
    if not groups:
        return ""
    tiles = []
    for g in groups:
        grey = g.key in (operators.MULTI, operators.UNASSIGNED)
        status = "multi" if grey else g.status
        fill = round((g.share or 0) * 100) if g.status == "ok" and not grey else 100
        alarm = bool(members.get(g.key, set()) & alarmed)
        lines = [f'<b class="gname">{html.escape(_short(g.key, 34))}</b>']
        if g.trips:
            lines.append(
                f"<b>{round((g.share or 0) * 100)}&nbsp;%</b> <small>({g.with_rt}/{g.trips} Fahrten)</small>"
            )
        else:
            lines.append("<small>keine Fahrt in 60 min</small>")
        extra = [x for x in ((note or {}).get(g.key, ""), "⚠ Alarm" if alarm else "") if x]
        if extra:
            lines.append(f"<small>{html.escape(' · '.join(extra))}</small>")
        lines.append(
            '<span class="dots">'
            + "".join(f'<i class="d-{st_}"></i>{g.count(st_)}' for st_ in ("ok", "no_rt", "no_data"))
            + "</span>"
        )
        tip = [g.key]
        if members.get(g.key) and set(members[g.key]) != {g.key}:
            tip.append("Betreiber: " + ", ".join(sorted(members[g.key])))
        tip += [f"{_STOP_ICON[st_]} {stop_names.get(sid, sid)}" for sid, st_ in g.stops]
        title = html.escape("\n".join(tip), quote=True).replace("\n", "&#10;")  # Zeilen ohne Umbruch im HTML
        tile = (
            f'<div class="hex hex-g hex-{status}" lang="de" style="--fill:{fill}%" title="{title}">'
            + "".join(f"<div>{line}</div>" for line in lines)
            + "</div>"
        )
        tiles.append(f'<div class="hex-alarm">{tile}</div>' if alarm else tile)
    return (
        _HEX_CSS
        + _HEX_ROWS
        + '<div class="hex-main"><div class="hex-wabe"><div class="hex-grid">'
        + "".join(tiles)
        + "</div></div></div>"
    )


def coverage_line(recent: list[metrics.TripState], view: operators.OperatorView) -> str:
    """Kopfzeile der Wabe: aus wie vielen Haltestellen, Betreibern, ITCS-Systemen Daten kommen (60 min)."""
    n_stops = len({s.stop_id for s in recent})
    n_ops = len({s.operator for s in recent})
    text = f"Letzte 60 min: Daten aus {n_stops} Haltestellen · {n_ops} Betreiber"
    if view.has_itcs:
        groups = {view.itcs_group(s.operator) for s in recent} - {operators.MULTI, operators.UNASSIGNED}
        text += f" · {len(groups)} ITCS-Systeme"
    return text


# Statusfarben (fest): kritisch #dc3c3d, gut #0aac23, Warnung #fbb315 – immer mit Symbol und Text.
_BANNER_CSS = (
    "<style>"
    ".alarm-block{background:#dc3c3d;color:#fff;border-radius:8px;padding:12px 18px;margin:0 0 8px 0}"
    ".alarm-block h3{color:#fff;margin:0 0 6px 0;padding:0;font-size:1.35rem}"
    ".alarm-block ul{margin:0;padding-left:20px}.alarm-block li{margin:2px 0;font-size:1rem}"
    ".alarm-block .since{opacity:.85;white-space:nowrap}"
    ".alarm-block li.acked{opacity:.6}.alarm-acked{background:#4b5563}"
    ".setup-hint{border-left:6px solid #fbb315;background:rgba(251,179,21,.12);border-radius:6px;"
    "padding:6px 14px;margin:0 0 8px 0}.setup-hint ul{margin:4px 0 0 0;padding-left:20px}"
    ".alarm-none{border-left:6px solid #0aac23;background:rgba(10,172,35,.12);border-radius:6px;"
    "padding:6px 14px;margin:0 0 8px 0;font-weight:600}"
    "</style>"
)


def alarm_banner(active: list[sqlite3.Row], now: datetime, tz: tzinfo = UTC) -> str:
    """Aktive Alarme als roter Block über die volle Breite (Texte maskiert); ohne Alarm eine grüne Zeile.

    Quittierte Alarme bleiben sichtbar, aber ausgegraut; sind alle quittiert, wird der Block grau.
    """
    if not active:
        return _BANNER_CSS + '<div class="alarm-none">✓ Keine aktiven Alarme</div>'
    n = len(active)
    acked = 0
    items = []
    for a in active:
        since = alerts.duration_text(now - db.from_db_ts(a["first_ts"]))
        label = html.escape(alerts.KIND_LABELS.get(a["kind"], a["kind"]))
        title = html.escape(str(a["detail"] or ""), quote=True)
        ack = a["ack_ts"]
        mark = ""
        if ack:
            acked += 1
            mark = f" · quittiert {db.from_db_ts(ack).astimezone(tz):%H:%M}"
        cls_li = ' class="acked"' if ack else ""
        items.append(
            f'<li title="{title}"{cls_li}><b>{label}</b> – '
            f'{html.escape(str(a["subject"]))} <span class="since">· seit {since}{mark}</span></li>'
        )
    head = f"⚠ {n} aktiver Alarm" if n == 1 else f"⚠ {n} aktive Alarme"
    if acked:
        head += f" ({acked} quittiert)"
    cls = "alarm-block alarm-acked" if acked == n else "alarm-block"
    return _BANNER_CSS + f'<div class="{cls}"><h3>{head}</h3><ul>{"".join(items)}</ul></div>'


def setup_hint(stuck: list[stops.StopEntry]) -> str:
    """Gelber Hinweis unter dem Alarmblock: Haltestellen, die sich nicht einrichten lassen (maskiert)."""
    if not stuck:
        return ""
    items = "".join(f"<li><b>{html.escape(e.name)}</b> – {html.escape(e.note)}</li>" for e in stuck)
    n = len(stuck)
    head = "1 Haltestelle lässt" if n == 1 else f"{n} Haltestellen lassen"
    return (
        '<div class="setup-hint">'
        f"<b>⏳ {head} sich nicht einrichten</b> – der Name muss <b>genau</b> dem Vorschlag in der "
        "RMV-Auskunft entsprechen; auf der Seite „Haltestellen“ löschen und richtig neu anlegen."
        f"<ul>{items}</ul></div>"
    )


_KPI_CSS = (
    "<style>"
    # höchstens 2 je Reihe (40 %), bei unter 150px Platz je Zahl untereinander
    ".kpi{display:grid;grid-template-columns:repeat(auto-fit,minmax(max(150px,40%),1fr));"
    "gap:10px 18px;margin:4px 0}"
    ".kpi div{min-width:0}.kpi span{display:block;font-size:.85rem;opacity:.75}"
    ".kpi b{display:block;font-size:2.1rem;font-weight:400;line-height:1.2;white-space:nowrap}"
    ".trend{display:block;font-size:.85rem;white-space:nowrap}.trend-up{color:#1f9d48}"
    ".trend-down{color:#dc3c3d}.trend-flat{opacity:.75}"
    "</style>"
)
TREND_FLAT_PP = 0.5  # kleinere Änderungen gelten als gleich (→)


def trend_text(tr: metrics.Trend | None) -> str:
    """„▲ +1,2 Pkt. ggü. 08.12.–14.12.“ als HTML (nur Zahlen und Datum); ohne Vergleich leer.
    Pfeil und Vorzeichen tragen die Aussage, die Farbe hilft nur zusätzlich."""
    if tr is None:
        return ""
    if abs(tr.delta_pp) < TREND_FLAT_PP:
        arrow, cls = "→", "flat"
    elif tr.delta_pp > 0:
        arrow, cls = "▲", "up"
    else:
        arrow, cls = "▼", "down"
    delta = f"{tr.delta_pp:+.1f}".replace(".", ",").replace("-", "−")
    return (
        f'<small class="trend trend-{cls}" title="vorher {_pct(tr.previous.quote)} bei '
        f'{_int(tr.previous.eligible)} Fahrten">{arrow} {delta} Pkt. ggü. '
        f"{html.escape(tr.label) if tr.label else f'{tr.first:%d.%m.}–{tr.last:%d.%m.}'}"
        "</small>"
    )


def kpi_mobile(
    total: metrics.QuoteRow,
    alarms: int,
    start: date,
    end: date,
    tr: metrics.Trend | None = None,
    label: str | None = None,
) -> str:
    """Kennzahlen als eine Zeile ganz oben – nur auf dem Handy sichtbar (CSS in ui.page_head), damit die
    Quote ohne Scrollen zu sehen ist. Nur Zahlen und Datum, keine freien Texte."""
    period = label or (f"{start:%d.%m.}" if start == end else f"{start:%d.%m.}–{end:%d.%m.}")
    alarm_text = "keine Alarme" if not alarms else f"{alarms} Alarm{'e' if alarms != 1 else ''}"
    return (
        f'<div class="kpi-mobile"><span>Echtzeitquote {period}</span><b>{_pct(total.quote)}</b>'
        f"{trend_text(tr)}<span>{_int(total.eligible)} Fahrten · {alarm_text}</span></div>"
    )


def kpi_tiles(total: metrics.QuoteRow, tr: metrics.Trend | None = None) -> str:
    """Kennzahlen des Zeitraums; bricht nach verfügbarer Breite um (2×2 oder untereinander)."""
    items = (
        ("Echtzeitquote", _pct(total.quote)),
        ("Fahrten", _int(total.eligible)),
        ("ohne Echtzeit", _int(total.without_rt)),
        ("Ausfälle", _int(total.cancelled)),
    )
    extra = {"Echtzeitquote": trend_text(tr)}
    return (
        _KPI_CSS
        + '<div class="kpi">'
        + "".join(f"<div><span>{k}</span><b>{v}</b>{extra.get(k, '')}</div>" for k, v in items)
        + "</div>"
    )


_CYCLE_CSS = (
    "<style>"
    ".cyc{border-left:6px solid var(--c);background:var(--bg);border-radius:6px;padding:10px 14px;"
    "margin-top:8px;line-height:1.45}"
    ".cyc .big{font-size:1.25rem;font-weight:700}"
    ".cyc-ok{--c:#0aac23;--bg:rgba(10,172,35,.10)}"
    ".cyc-warn{--c:#fbb315;--bg:rgba(251,179,21,.12)}"
    ".cyc-high{--c:#dc3c3d;--bg:rgba(220,60,61,.12)}"
    ".cyc-none{--c:#9c9c9c;--bg:rgba(156,156,156,.10)}"
    "</style>"
)
_CYCLE_ICON = {"ok": "✓", "warn": "⚠", "high": "⛔"}


def _num(x: float) -> str:
    """Sekunden für die Kachel: ganze Zahl, unter 10 mit einer Nachkommastelle (direkt: „0,2 s“)."""
    return f"{x:.0f}" if x >= 10 or x == round(x) else f"{x:.1f}".replace(".", ",")


def cycle_mode_text(c: db.Cycle | None) -> str:
    """Art der letzten Messrunde für die Kachel „Messrunde“ (leer: alles im Browser oder noch keine)."""
    if c is None or c.mode == "browser":
        return ""
    if c.mode == "mixed":
        return f"Mischbetrieb: {c.sample_n} im Browser, {c.direct_ok} direkt"
    return f"⚠ Rückfall: alle {c.browser_n} im Browser – {html.escape(c.note or '')}"


def cycle_card(load: metrics.CycleLoad | None, cycle: db.Cycle | None = None) -> str:
    """Kachel „Messrunde“: Dauer im Verhältnis zum Takt, Ø je Haltestelle und Platz für weitere."""
    mode = cycle_mode_text(cycle)
    mode_line = f"<br>{mode}" if mode else ""
    if load is None:
        return _CYCLE_CSS + '<div class="cyc cyc-none"><b>Messrunde</b><br>noch keine Messung</div>'
    m, sec = divmod(round(load.cycle_s), 60)
    pct = round(load.share * 100)
    interval = f"{load.interval_s / 60:g}"
    limit = round(load.limit_share * 100)
    if load.level == "high":
        room = "über der Grenze – Takt verlängern oder Haltestellen reduzieren"
    else:
        room = f"→ Platz für ca. {load.free_stops} weitere Haltestellen"
    lanes = f" · {load.parallel} gleichzeitig" if load.parallel > 1 else ""
    return _CYCLE_CSS + (
        f'<div class="cyc cyc-{load.level}"><b>{_CYCLE_ICON[load.level]} Messrunde</b><br>'
        f'<span class="big">{m}:{sec:02d} min</span> von {interval} min Takt ({pct}&nbsp;%)<br>'
        f"Ø {_num(load.avg_stop_s)} s je Haltestelle + {_num(load.pause_s)} s Pause · "
        f"{load.stops} Haltestellen{lanes} · Grenze {limit}&nbsp;% des Takts{mode_line}"
        f"<br><b>{room}</b></div>"
    )


HISTORY_DAYS = 365  # Verlauf je Tag (aus den Tageswerten, bleiben beim Löschen alter Messdaten)


def history_rows(days: list[tuple[date, metrics.QuoteRow]]) -> list[dict[str, Any]]:
    """Tabelle zum Verlauf, neuester Tag oben."""
    return [
        {
            "Tag": f"{d:%d.%m.%Y}",
            "Echtzeitquote %": None if q.quote is None else round(q.quote * 100, 1),
            "Fahrten": q.eligible,
            "ohne Echtzeit": q.without_rt,
            "Ausfälle": q.cancelled,
        }
        for d, q in reversed(days)
    ]


def _history(days: list[tuple[date, metrics.QuoteRow]]) -> None:
    if not days:
        st.info(
            "Noch keine Tageswerte – der Collector schreibt sie jede Nacht ab 3 Uhr "
            "(beim ersten Mal für alle vorhandenen Tage)."
        )
        return
    data = [
        {
            "Tag": f"{d.isoformat()}T00:00:00",
            "Quote": round(q.quote * 100, 2),
            "Datum": f"{d:%d.%m.%Y}",
            "Quote %": _pct(q.quote),
            "Fahrten": _int(q.eligible),
        }
        for d, q in days
        if q.quote is not None
    ]
    chart = (
        alt.Chart(alt.Data(values=data))  # type: ignore[no-untyped-call]
        .mark_line(point=alt.OverlayMarkDef(size=40), strokeWidth=2, color=ui.QUOTE_COLOR)
        .encode(
            x=alt.X(
                "Tag:T",
                title=None,
                axis=alt.Axis(format="%d.%m.", tickCount={"interval": "day", "step": 1}, labelOverlap=True),
            ),
            y=alt.Y(
                "Quote:Q",
                title="Echtzeitquote %",
                scale=alt.Scale(zero=False),
                axis=alt.Axis(labelExpr="replace(format(datum.value, '.1f'), '.', ',')"),
            ),
            tooltip=[alt.Tooltip("Datum:N", title="Tag"), "Quote %:N", "Fahrten:N"],
        )
        .properties(height=260)
    )
    st.altair_chart(chart, width="stretch")
    st.caption(
        "Echtzeitquote je Tag (Messungen 0–24 Uhr), mit den Filtern links; ohne den heutigen Tag. "
        "Die Tageswerte bleiben erhalten, wenn alte Messdaten gelöscht werden."
    )
    ui.table(history_rows(days), {"Echtzeitquote %": ui.quote_column("Echtzeitquote %")})


HEAT_MIN_TRIPS = 3  # Zellen mit weniger Fahrten: keine Farbe (Quote nicht aussagekräftig)
HEAT_DIMENSIONS = {"Haltestelle": "query_stop", "Betreiber": "operator"}


def heatmap_rows(
    states: list[metrics.TripState], tz: ZoneInfo, dimension: str, names: dict[str, str], min_trips: int
) -> list[dict[str, Any]]:
    """Quote je Zeile (Haltestelle bzw. Betreiber) und Stunde; zu wenige Fahrten → Quote None, wenig=True."""
    out = []
    for start, key, r in metrics.timeseries(states, tz, bucket="hour", dimension=dimension):
        few = r.eligible < min_trips
        out.append(
            {
                "Zeile": names.get(key, key),
                "Stunde": start.replace(tzinfo=None).isoformat(),
                "Quote %": None if few or r.quote is None else round(r.quote * 100, 1),
                "Fahrten": r.eligible,
                "mit Echtzeit": r.with_rt,
                "wenig": few,
            }
        )
    return sorted(out, key=lambda x: (x["Zeile"], x["Stunde"]))


def heatmap_order(rows: list[dict[str, Any]]) -> list[str]:
    """Zeilen der Heatmap: niedrigste Quote im Zeitraum oben (gewichtet nach Fahrten)."""
    totals: dict[str, list[int]] = {}
    for r in rows:
        t = totals.setdefault(r["Zeile"], [0, 0])
        t[0] += r["mit Echtzeit"]
        t[1] += r["Fahrten"]
    return sorted(totals, key=lambda k: (totals[k][0] / totals[k][1] if totals[k][1] else 2.0, k))


# Divergierend um die Vergleichsquote (alerts.outage_baseline_quote): darunter rot, darüber blau,
# graue Mitte.
_HEAT_COLOURS = {
    True: ["#eb6263", "#383838", "#338ced"],  # dunkles Design: Flächen #191919
    False: ["#ec4647", "#efefef", "#257de0"],  # helles Design: Flächen #ffffff
}


def heat_scale(baseline: float, dark: bool) -> alt.Scale:
    return alt.Scale(domain=[0, round(baseline * 100), 100], range=_HEAT_COLOURS[dark], clamp=True)


def heatmap_chart(
    rows: list[dict[str, Any]], baseline: float, dark: bool, days: int
) -> alt.LayerChart | alt.FacetChart:
    """Heatmap Zeile × Stunde; Zellen mit zu wenigen Fahrten nur gestrichelt umrandet, Tooltip je Zelle."""
    order = heatmap_order(rows)
    x = alt.X(
        "yearmonthdatehours(Stunde):T",
        title=None,
        axis=alt.Axis(
            format="%H" if days == 1 else "%d.%m.",  # %a wäre englisch
            labelAngle=0,
            tickCount="hour" if days == 1 else "day",
            grid=False,
        ),
    )
    y = alt.Y("Zeile:N", title=None, sort=order, axis=alt.Axis(labelLimit=280))
    tooltip = [
        alt.Tooltip("Zeile:N", title="Zeile"),
        alt.Tooltip("yearmonthdatehours(Stunde):T", title="Stunde", format="%d.%m. %H:00"),
        alt.Tooltip("Quote %:Q", title="Echtzeitquote %"),
        alt.Tooltip("Fahrten:Q", title="Fahrten"),
        alt.Tooltip("mit Echtzeit:Q", title="mit Echtzeit"),
    ]
    base = alt.Chart(alt.Data(values=rows))  # type: ignore[no-untyped-call]
    legend = alt.Legend(title="Echtzeitquote %", orient="top", gradientLength=320)
    cells = (
        base.transform_filter("!datum.wenig")
        .mark_rect(
            stroke="#191919" if dark else "#ffffff", strokeWidth=2 if days == 1 else 0.5, cornerRadius=2
        )
        .encode(
            x=x,
            y=y,
            tooltip=tooltip,
            color=alt.Color("Quote %:Q", scale=heat_scale(baseline, dark), legend=legend),
        )
    )
    few = (
        base.transform_filter("datum.wenig")
        .mark_rect(fillOpacity=0, stroke="#9c9c9c", strokeDash=[2, 2], strokeWidth=1)
        .encode(x=x, y=y, tooltip=tooltip)
    )
    return alt.layer(cells, few).properties(height=alt.Step(26))


def _flash(kind: str, text: str) -> None:
    """Meldung über den nächsten Seitenaufbau hinweg merken (st.rerun löscht sonst alles)."""
    st.session_state["stop_msg"] = (kind, text)


def manage_stops(conn: sqlite3.Connection, now: datetime) -> None:
    """Haltestellen hinzufügen (nur Name), aktivieren/deaktivieren, löschen (Messdaten bleiben)."""
    msg = st.session_state.pop("stop_msg", None)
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
        ui.table(
            [
                {
                    "Haltestelle": e.name,
                    "HAFAS-ID": e.hafas_id or "(wird ermittelt)",
                    "aktiv": e.active,
                    "Hinweis": e.note,
                }
                for e in entries
            ],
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


PAGES = {
    "uebersicht": "Übersicht",
    "betreiber-wabe": "Betreiber",
    "itcs": "ITCS",
    "abdeckung": "Abdeckung",
    "verlauf": "Verlauf",
    "haltestellen": "Haltestellen",
    "betreiber": "Betreiber & ITCS verwalten",
    "alarme": "Alarme & Benachrichtigung",
}
# Navigation in zwei Gruppen: ansehen und einstellen (Schlüssel der Auswahlfelder: nav_<Gruppe>)
NAV_GROUPS = {
    "auswerten": ("Auswerten", ("uebersicht", "betreiber-wabe", "itcs", "verlauf", "abdeckung")),
    "einstellen": ("Einstellen", ("haltestellen", "betreiber", "alarme")),
}
GROUP_PAGES = {"betreiber-wabe": "Betreiber", "itcs": "ITCS"}  # Seite → Wabe je Betreiber/ITCS-System
# Filter der Seitenleiste, die beim Wechsel zwischen Übersicht/Betreiber/ITCS erhalten bleiben
SHARED_FILTERS = ("stop_scope", "stop_pick", "rms_filter", "show_hidden", "refresh", "period_mode")
PERIOD_24H = "letzte 24 h"
PERIOD_DAYS = "Tage wählen"
ROLLING_HOURS = 24
# Automatisch aktualisieren (nur Ansichtsseiten; auf Verwaltungsseiten gingen sonst Eingaben verloren)
REFRESH_CHOICES = {"aus": 0, "1 min": 60, "2 min": 120, "5 min": 300}
REFRESH_DEFAULT = "2 min"


def monitor_mode() -> bool:
    """Bürobildschirm: …?monitor=1 – Seitenleiste eingeklappt, Aktualisierung immer an."""
    return st.query_params.get("monitor", "") in ("1", "ja", "true")


def refresh_seconds(choice: str | None, monitor: bool) -> int:
    """Abstand der automatischen Aktualisierung in s (0 = aus); im Monitor-Betrieb nie aus."""
    default = REFRESH_CHOICES[REFRESH_DEFAULT]
    seconds = REFRESH_CHOICES.get(choice or REFRESH_DEFAULT, default)
    return seconds or (default if monitor else 0)


def auto_refresh(seconds: int) -> None:
    """Seite alle `seconds` neu berechnen, ohne sie neu zu laden (Filter und Seitenwahl bleiben).

    Ein Fragment mit Zeitgeber läuft beim Aufbau der Seite einmal mit (tut nichts) und stößt danach beim
    ersten Zeitsignal einen Lauf der ganzen Seite an; der baut das Fragment und den Zeitgeber neu auf.
    """
    if not seconds:
        return
    st.session_state["_refresh_full_run"] = True

    @st.fragment(run_every=seconds)
    def _tick() -> None:
        if st.session_state.get("_refresh_full_run"):
            st.session_state["_refresh_full_run"] = False
            return
        st.rerun()

    _tick()


def _nav_changed(group: str) -> None:
    label = st.session_state.get(f"nav_{group}")
    slug = next((k for k in NAV_GROUPS[group][1] if PAGES[k] == label), None)
    if slug:
        st.session_state["page_slug"] = slug


def _page() -> str:
    """Seitenwahl in der Seitenleiste, zwei Gruppen (Auswerten/Einstellen), in der anderen Gruppe ist nichts
    gewählt; Adresse …?seite=alarme öffnet direkt die Seite (Lesezeichen)."""
    if "page_slug" not in st.session_state:
        wanted = st.query_params.get("seite", "")
        st.session_state["page_slug"] = wanted if wanted in PAGES else "uebersicht"
    slug = str(st.session_state["page_slug"])
    for group, (title, slugs) in NAV_GROUPS.items():
        st.session_state[f"nav_{group}"] = PAGES[slug] if slug in slugs else None
        st.sidebar.radio(
            title,
            [PAGES[k] for k in slugs],
            key=f"nav_{group}",
            on_change=_nav_changed,
            args=(group,),
        )
    if st.query_params.get("seite") != slug:
        st.query_params["seite"] = slug
    return slug


def main() -> None:
    monitor = monitor_mode()
    st.set_page_config(
        page_title="RMV Echtzeit-Monitoring",
        layout="wide",
        initial_sidebar_state="collapsed" if monitor else "auto",
    )
    if monitor:  # weniger Rand oben, damit die Wabe auf den Bildschirm passt
        st.markdown(
            "<style>[data-testid=stMainBlockContainer]{padding-top:1.5rem}</style>", unsafe_allow_html=True
        )
    ui.page_head()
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
            now = cache.stand(datetime.now(tz))
            eff, _pending = stops.effective(conn, settings.apply(conn, file_cfg))
            t_last, t_manage = stops_page.render(conn, eff, stops.list_stops(conn), now)
            with t_manage:
                manage_stops(conn, datetime.now(tz))  # Schreiben: echte Uhrzeit, nicht der Stand
            with t_last:
                lights = stop_lights(conn, stops.list_stops(conn), tz, now)
                if lights:
                    st.caption("Status je Haltestelle nach ihrer letzten Messung.")
                    ui.table(lights)
                else:
                    st.info("Keine aktive Haltestelle.")
            return
        if page == "alarme":
            alarm_page.render(conn, file_cfg, datetime.now(tz))
            return
        if page == "betreiber":
            operator_page.render(conn, datetime.now(tz), tz)
            return
        if page == "verlauf":
            history_page.render(conn, datetime.now(tz))
            return
        if page == "abdeckung":
            eff, _pending = stops.effective(conn, settings.apply(conn, file_cfg))
            coverage_page.render(conn, eff, stops.list_stops(conn), cache.stand(datetime.now(tz)))
            return
        cfg, _pending = stops.effective(conn, settings.apply(conn, file_cfg))
        entries = stops.list_stops(conn)
    overview(cfg, path, entries, GROUP_PAGES.get(page))


def _dark() -> bool:
    """Dunkles Design? Feste Vorgabe des Servers (theme.base) geht vor, sonst die Einstellung des Browsers."""
    base = st.get_option("theme.base")
    if base in ("dark", "light"):
        return bool(base == "dark")
    return bool(getattr(getattr(st.context, "theme", None), "type", None) == "dark")


def _int(n: int) -> str:
    return f"{n:,}".replace(",", ".")


_MD_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+\-.!|<>~$])")


def md_text(text: str) -> str:
    """Frei eingegebenen Text in Markdown wörtlich anzeigen (Sonderzeichen maskiert)."""
    return _MD_SPECIAL.sub(r"\\\1", text)


def alarm_actions(path: Path, active: list[sqlite3.Row], tz: tzinfo) -> None:
    """Je aktivem Alarm „Quittieren“ (keine Erinnerungen mehr) und „Beenden“ (still; kommt wieder, wenn
    die Ursache weiterbesteht). Aufgeklappt nur auf Wunsch, damit der Alarmblock oben kompakt bleibt.
    Gespeichert wird die echte Uhrzeit des Klicks, nicht der Stand der Seite (cache.stand)."""
    msg = st.session_state.pop("alarm_msg", None)
    if msg:
        st.success(msg)
    if not active:
        return
    with st.expander("Alarme quittieren oder beenden"):
        st.caption(
            "**Quittieren:** Alarm bleibt sichtbar (grau), es kommen keine Erinnerungen mehr; ist er "
            "behoben, "
            "gibt es die OK-Meldung wie gewohnt. **Beenden:** Alarm endet ohne OK-Meldung, z. B. wenn er "
            "hängen geblieben ist – besteht die Ursache weiter, wird er beim nächsten Takt neu gemeldet."
        )
        for a in active:
            label = alerts.KIND_LABELS.get(a["kind"], a["kind"])
            ack = a["ack_ts"]
            c1, c2, c3 = st.columns([6, 1, 1], vertical_alignment="center")
            when = f" · quittiert {db.from_db_ts(ack).astimezone(tz):%H:%M}" if ack else ""
            c1.markdown(f"**{md_text(label)}** – {md_text(str(a['subject']))}{when}")
            done = None
            if c2.button("Quittieren", key=f"ack_{a['key']}", disabled=bool(ack)):
                with db.opened(path) as conn:
                    done = "quittiert" if alerts.acknowledge(conn, a["key"], datetime.now(tz)) else None
            if c3.button("Beenden", key=f"end_{a['key']}"):
                with db.opened(path) as conn:
                    done = "beendet" if alerts.end_manually(conn, a["key"], datetime.now(tz)) else None
            if done:
                st.session_state["alarm_msg"] = f"„{label} – {a['subject']}“ {done}."
                st.rerun()


def _stop_wabe(lights: list[StopLight], active: list[sqlite3.Row]) -> None:
    if lights:
        st.markdown(hex_tiles(lights, alarmed_stops(active)), unsafe_allow_html=True)  # Namen maskiert
    else:
        st.info("Keine aktive Haltestelle – auf der Seite „Haltestellen“ (links) eine hinzufügen.")
    if len(lights) == 1:
        st.warning(report.coverage_warning(1))
    st.caption(
        "🟢 mindestens eine Abfahrt mit Prognose (Füllstand = Anteil mit Prognose) · 🔴 Abfahrten, aber "
        "keine einzige Prognose · ⚪ keine Aussage möglich · roter Rand = aktiver Alarm. Gezählt wird "
        "die ganze Tafel (ohne ausgeblendete Betreiber). Details: Maus auf die Kachel bzw. Seite "
        "„Haltestellen“."
    )


def _group_wabe(
    kind: str,
    recent: list[metrics.TripState],
    seen: list[metrics.TripState],
    view: operators.OperatorView,
    rms_filter: str,
    names: dict[str, str],
    active: list[sqlite3.Row],
) -> None:
    """Wabe je Betreiber oder je ITCS-System (letzte 60 min) mit Zählung der Haltestellen."""
    members: dict[str, set[str]] = {}
    note: dict[str, str] = {}
    if kind == "Betreiber":
        key_fn = metrics.DIMENSIONS["operator"]
        groups = metrics.group_lights(recent, seen, key_fn)
        for g in groups:
            members[g.key] = {g.key}
            systems = view.systems.get(g.key, ())
            if systems:
                note[g.key] = "ITCS " + ", ".join(x.split(" ")[0] for x in systems)
    else:
        if not view.has_itcs:
            st.info(
                "Noch keine ITCS-Zuordnung – auf der Seite „Betreiber & ITCS verwalten“ (links) einfügen."
            )
            return
        groups = [
            g
            for g in metrics.group_lights(
                recent, seen, lambda s: view.itcs_group(s.operator), order=_itcs_order
            )
            if view.itcs_allowed(rms_filter, g.key)
        ]
        for s in [*seen, *recent]:
            members.setdefault(view.itcs_group(s.operator), set()).add(s.operator)
        for g in groups:
            if view.rms.get(g.key):
                note[g.key] = "rms-RBL (im Haus)"
    if not groups:
        st.info("Keine Fahrten in den letzten 24 Stunden (mit den gewählten Filtern).")
        return
    st.markdown(  # Namen maskiert
        group_tiles(groups, names, members, alarmed_operators(active), note), unsafe_allow_html=True
    )
    extra = (
        f" Grau: „{operators.MULTI}“ (Betreiber bei mehreren ITCS) und „{operators.UNASSIGNED}“."
        if kind == "ITCS"
        else ""
    )
    st.caption(
        "Füllstand/Prozent = Anteil der Fahrten mit Prognose in den letzten 60 min. Punkte = Haltestellen: "
        "🟢 mindestens eine Fahrt mit Prognose · 🔴 Fahrten, aber keine Prognose · ⚪ in 24 h gesehen, in "
        f"60 min keine Fahrt. Maus auf die Kachel zeigt die Haltestellen.{extra}"
    )


def _group_page(
    path: Path,
    group: str,
    now: datetime,
    horizon_min: int,
    ops: metrics.OpFilter,
    wanted: set[str],
    view: operators.OperatorView,
    rms_filter: str,
    names: dict[str, str],
    tz: tzinfo,
) -> None:
    """Seite „Betreiber“ bzw. „ITCS“: Alarmblock und Wabe über die volle Breite (letzte 60 min)."""
    until = now + timedelta(seconds=1)
    with db.opened(path, readonly=True) as conn:
        tok = cache.token(conn, now)
        recent = [
            s
            for s in cache.trip_states(conn, tok, now - metrics.GROUP_WINDOW, until, horizon_min, ops)
            if s.stop_id in wanted
        ]
        seen = [
            s
            for s in cache.trip_states(conn, tok, now - metrics.GROUP_SEEN, until, horizon_min, ops)
            if s.stop_id in wanted
        ]
        active = alerts.active_alerts(conn)
    st.markdown(alarm_banner(active, now, tz), unsafe_allow_html=True)  # Texte in alarm_banner maskiert
    alarm_actions(path, active, tz)
    st.subheader(f"Echtzeit je {'Betreiber' if group == 'Betreiber' else 'ITCS-System'} (letzte 60 min)")
    st.caption(coverage_line(recent, view))
    _group_wabe(group, recent, seen, view, rms_filter, names, active)


def _itcs_order(key: str) -> tuple[int, int, str]:
    """ITCS-Waben nach Nummer, „mehrere Systeme“ und „ohne Zuordnung“ zuletzt."""
    last = {operators.MULTI: 1, operators.UNASSIGNED: 2}.get(key, 0)
    num, text = operators.itcs_sort_key(key)
    return (last, num, text)


def overview(
    cfg: config.Config, path: Path, entries: list[stops.StopEntry], group: str | None = None
) -> None:
    """Auswertung: Alarme, Wabe + Kennzahlen + Messrunde, Heatmap, Tabellen; Filter in der Seitenleiste.

    Mit ``group`` ("Betreiber"/"ITCS") stattdessen die Seite mit der Wabe je Betreiber bzw. ITCS-System.
    """
    tz = cfg.tz
    now = cache.stand(datetime.now(tz))
    names = {e.hafas_id: e.name for e in entries if e.hafas_id}
    for key in SHARED_FILTERS:  # Streamlit vergisst Werte von Feldern, die eine Seite nicht zeigt
        if key in st.session_state:
            st.session_state[key] = st.session_state[key]

    today = now.date()
    with db.opened(path, readonly=True) as conn:
        view = operators.load_view(conn)
    with st.sidebar:
        st.header("Filter")
        start_d, end_d = today, today
        rolling = False
        if group is None:
            rolling = (
                st.radio(
                    "Zeitraum (Sollzeit)",
                    [PERIOD_24H, PERIOD_DAYS],
                    horizontal=True,
                    key="period_mode",
                    help="„letzte 24 h“ rollierend bis zum Stand; „Tage wählen“: ganze Kalendertage.",
                )
                == PERIOD_24H
            )
            if not rolling:
                picked = st.date_input(
                    "Tage",
                    (today - timedelta(days=6), today),
                    max_value=today,
                    format="DD.MM.YYYY",
                )
                start_d, end_d = picked if isinstance(picked, tuple) and len(picked) == 2 else (today, today)
        stop_names = {s.id: s.name for s in cfg.stops}  # nur aktive, eingerichtete
        scope = st.radio("Haltestellen", ["Alle", "Auswahl"], horizontal=True, key="stop_scope")
        if scope == "Auswahl":
            chosen = st.multiselect(
                "Abgefragte Haltestellen",
                list(stop_names),
                default=None if "stop_pick" in st.session_state else list(stop_names),
                format_func=lambda i: stop_names.get(i, i),
                key="stop_pick",
            )
        else:
            chosen = list(stop_names)
        rms_filter = operators.RMS_ALL
        if view.has_itcs:
            rms_filter = st.radio(
                "ITCS-Systeme",
                operators.RMS_FILTERS,
                key="rms_filter",
                help="rms-RBL = bei uns im Haus gehostete ITCS-Systeme. Betreiber, die zu Systemen mit und "
                "ohne rms-RBL gehören oder keine Zuordnung haben, zählen nur unter „alle“.",
            )
        show_hidden = bool(view.hidden) and st.checkbox(
            f"Ausgeblendete Betreiber zeigen ({len(view.hidden)})",
            key="show_hidden",
            help="Liste auf der Seite „Betreiber & ITCS verwalten“. Alarme bleiben für sie aus.",
        )
        refresh = st.selectbox(
            "Automatisch aktualisieren",
            list(REFRESH_CHOICES),
            index=0 if "refresh" in st.session_state else list(REFRESH_CHOICES).index(REFRESH_DEFAULT),
            key="refresh",
            help="Für einen Bildschirm im Büro. Adresse mit …&monitor=1: Seitenleiste eingeklappt, "
            "Aktualisierung immer an.",
        )
        st.caption(
            "Echtzeitquote = Fahrten mit Prognose / nicht ausgefallene Fahrten, nur Abfahrten in den "
            f"nächsten {cfg.metrics.horizon_min} min nach der Messung. Je Fahrt zählt der beste Zustand."
        )
    since = datetime.combine(start_d, time.min, tz)
    until = datetime.combine(end_d + timedelta(days=1), time.min, tz)
    period = f"{start_d:%d.%m.} – {end_d:%d.%m.%Y}"
    if rolling:
        since, until = now - timedelta(hours=ROLLING_HOURS), now
        start_d = since.date()
        period = PERIOD_24H  # bis zum Stand (oben „Stand HH:MM“)
    wanted = set(chosen)
    ops = metrics.dashboard_filter(view, rms_filter, show_hidden)
    h = cfg.metrics.horizon_min
    every = refresh_seconds(refresh, monitor_mode())
    auto_refresh(every)
    st.caption(f"Stand {now:%H:%M}" + (f" · aktualisiert alle {every // 60} min" if every else ""))
    if group is not None:
        _group_page(path, group, now, h, ops, wanted, view, rms_filter, names, tz)
        return

    with db.opened(path, readonly=True) as conn:
        tok = cache.token(conn, now)
        states = [s for s in cache.trip_states(conn, tok, since, until, h, ops) if s.stop_id in wanted]
        recent = [
            s
            for s in cache.trip_states(
                conn, tok, now - metrics.GROUP_WINDOW, now + timedelta(seconds=1), h, ops
            )
            if s.stop_id in wanted
        ]
        active = alerts.active_alerts(conn)
        history_rows = alerts.recent_alerts(conn, now - timedelta(days=7))
        lights = stop_light_data(conn, entries, tz, now, ops)
        stuck = stops.stuck_setups(conn, now, timedelta(minutes=3 * cfg.schedule.interval_min))
        runs = metrics.recent_runs(conn, now - timedelta(hours=24))
        last = db.last_run_ts(conn)
        load = metrics.cycle_load(
            conn,
            [s.id for s in cfg.stops],
            cfg.schedule.pause_between_stops_s,
            cfg.schedule.interval_min,
            cfg.alerts.slow_cycle_share,
            now - timedelta(days=1),
            cfg.schedule.parallel,
        )
        cycles = db.recent_cycles(conn, 1)
        last_cycle = cycles[-1] if cycles else None
        heat_days = 1 if st.session_state.get("heat_range", "24 h") == "24 h" else 7
        heat_states = [
            s
            for s in cache.trip_states(conn, tok, *metrics.window(now, heat_days), h, ops)
            if s.stop_id in wanted
        ]
        total = metrics.overall(states)
        if rolling:
            before = cache.trip_states(conn, tok, since - timedelta(hours=ROLLING_HOURS), since, h, ops)
            tr = metrics.trend_rolling(
                total, [s for s in before if s.stop_id in wanted], since, ROLLING_HOURS
            )
        else:
            tr = metrics.trend(total, conn, start_d, end_d, ops, wanted)
        history = metrics.daily_quotes(conn, today - timedelta(days=HISTORY_DAYS), today, ops, wanted)

    st.markdown(  # nur Zahlen und Datum
        kpi_mobile(total, len(active), start_d, end_d, tr, PERIOD_24H if rolling else None),
        unsafe_allow_html=True,
    )
    st.markdown(alarm_banner(active, now, tz), unsafe_allow_html=True)  # Texte in alarm_banner maskiert
    alarm_actions(path, active, tz)
    if stuck:
        st.markdown(_BANNER_CSS + setup_hint(stuck), unsafe_allow_html=True)  # Texte maskiert

    left, right = st.columns([3, 1], gap="medium")
    with left:
        st.subheader("Echtzeit je Haltestelle (letzte Messung)")
        st.caption(coverage_line(recent, view))
        _stop_wabe(lights, active)
    with right:
        st.subheader(period)
        st.markdown(kpi_tiles(total, tr), unsafe_allow_html=True)  # nur Zahlen, keine freien Texte
        st.markdown(cycle_card(load, last_cycle), unsafe_allow_html=True)
        if last:
            st.caption(f"Letzte Messung: {last.astimezone(tz):%d.%m.%Y %H:%M}")

    st.subheader("Echtzeitquote je Stunde")
    c1, c2, _ = st.columns([2, 2, 6])
    dim_label = c1.radio("Zeilen", list(HEAT_DIMENSIONS), horizontal=True, key="heat_dim")
    c2.radio("Zeitraum", ["24 h", "7 Tage"], horizontal=True, key="heat_range")
    heat = heatmap_rows(heat_states, tz, HEAT_DIMENSIONS[dim_label], names, HEAT_MIN_TRIPS)
    baseline = cfg.alerts.outage_baseline_quote
    if heat:
        tab_chart, tab_table = st.tabs(["Heatmap", "Tabelle"])
        with tab_chart:
            st.altair_chart(heatmap_chart(heat, baseline, _dark(), heat_days), width="stretch")
            st.caption(
                f"Grau = um die Vergleichsquote ({_pct(baseline)}), rot = darunter, blau = darüber. "
                f"Gestrichelt: weniger als {HEAT_MIN_TRIPS} Fahrten (keine Aussage). Sollzeit-Stunde, "
                "unabhängig vom Zeitraum-Filter links."
            )
        with tab_table:
            ui.table(
                [{k: v for k, v in r.items() if k != "wenig"} for r in heat],
            )
    else:
        st.info("Keine Fahrten im gewählten Zeitraum.")

    st.subheader("Auswertung im Zeitraum")
    min_trips = st.columns([2, 8])[0].number_input(
        "Zeilen erst ab so vielen Fahrten zeigen",
        min_value=0,
        max_value=100000,
        value=20,
        step=10,
        key="min_trips",
    )
    quote_col = {"Echtzeitquote %": ui.quote_column("Echtzeitquote %")}
    tab_op, tab_line, tab_stop, tab_days, tab_runs, tab_alerts = st.tabs(
        ["Betreiber", "Linien", "Abfahrtsorte", "Verlauf", "Messungen 24 h", "Alarme 7 Tage"]
    )
    with tab_days:
        _history(history)
    for tab, dim, title in (
        (tab_op, "operator", "Betreiber"),
        (tab_line, "line", "Linie"),
        (tab_stop, "stop", "Abfahrtsort"),
    ):
        with tab:
            shown, hidden = table_rows(metrics.quote_by(states, dim), title, int(min_trips))
            st.caption(
                "Sortiert nach Fahrten ohne Echtzeit (meiste zuerst)."
                + (
                    f" {hidden} Zeilen mit weniger als {int(min_trips)} Fahrten ausgeblendet."
                    if hidden
                    else ""
                )
            )
            ui.table(shown, quote_col)
    with tab_alerts:
        st.caption("Aktive und in den letzten 7 Tagen behobene Alarme (je Alarm die letzte Störung).")
        ui.table(alarm_history(history_rows, tz, now))
    with tab_runs:
        failed = [r for r in runs if not r.ok]
        st.caption(f"{len(runs)} Messungen, davon {len(failed)} fehlgeschlagen.")
        ui.table(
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
