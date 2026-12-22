"""Seite „Haltestellen“: je Haltestelle Quote, Fahrten, Linien und eigener Beitrag (letzte 7 Tage), Karte.

Zahlen aus metrics.stop_coverage; Lage aus den Abfahrtsorten der Auskunft (db.load_places). Diese Datei ordnet
und beschriftet nur.
"""

from collections import defaultdict
from datetime import datetime, timedelta, tzinfo
from typing import Any

import streamlit as st

from rmv_monitor import cache, config, db, metrics, stops, ui

DAYS = 7
# Farben wie die Waben: grün ab der Vergleichsquote der Alarme, gelb ab der Hälfte, sonst rot; grau = nichts
COLORS = {"ok": (31, 157, 72), "mid": (251, 179, 21), "low": (198, 40, 40), "none": (107, 114, 128)}
MID_QUOTE = 0.5


def contribution(c: metrics.StopCoverage | None) -> str:
    """Eigener Beitrag zur Abdeckung in Worten (für die Entscheidung: behalten oder tauschen)."""
    if c is None or not c.quote.trips:
        return "keine Fahrten"
    parts = []
    if c.only_here:
        parts.append(f"{len(c.only_here)} Betreiber")
    if c.lines_only_here:
        parts.append(f"{c.lines_only_here} Linie{'n' if c.lines_only_here != 1 else ''}")
    if parts:
        return "einzige Haltestelle für " + " und ".join(parts)
    return "nichts Eigenes (alles auch anderswo gemessen)"


def stop_rows(
    entries: list[stops.StopEntry],
    coverage: dict[str, metrics.StopCoverage],
    last: dict[str, datetime],
    tz: tzinfo,
) -> list[dict[str, Any]]:
    """Eine Zeile je Haltestelle: aktive zuerst, dann nach Name."""
    rows = []
    for e in sorted(entries, key=lambda e: (not e.active, *ui.name_key(e.name))):
        c = coverage.get(e.hafas_id or "")
        q = c.quote.quote if c else None
        seen = last.get(e.hafas_id or "")
        rows.append(
            {
                "Haltestelle": e.name,
                "aktiv": e.active,
                "Echtzeitquote %": None if q is None else round(q * 100, 1),
                "Fahrten/Tag": round(c.per_day) if c else 0,
                "Linien": c.lines if c else 0,
                "Linien nur hier": c.lines_only_here if c else 0,
                "Betreiber nur hier": ", ".join(c.only_here) if c else "",
                "Beitrag": contribution(c),
                "Letzte Messung": seen.astimezone(tz).strftime("%d.%m. %H:%M") if seen else "",
                "HAFAS-ID": e.hafas_id or "(wird ermittelt)",
            }
        )
    return rows


def positions(places: dict[tuple[str, str], tuple[float, float]]) -> dict[str, tuple[float, float]]:
    """Lage je abgefragter Haltestelle: Mittel ihrer Abfahrtsorte (Länge, Breite)."""
    acc: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for (stop_id, _name), coord in places.items():
        acc[stop_id].append(coord)
    return {
        sid: (sum(x for x, _ in pts) / len(pts), sum(y for _, y in pts) / len(pts))
        for sid, pts in sorted(acc.items())
    }


def level(quote: float | None, good: float) -> str:
    if quote is None:
        return "none"
    if quote >= good:
        return "ok"
    return "mid" if quote >= MID_QUOTE else "low"


def map_points(
    entries: list[stops.StopEntry],
    coverage: dict[str, metrics.StopCoverage],
    where: dict[str, tuple[float, float]],
    good: float,
) -> list[dict[str, Any]]:
    """Punkte für die Karte (nur aktive Haltestellen mit bekannter Lage); Text nur als Hinweis (kein HTML)."""
    out = []
    for e in sorted(entries, key=lambda e: ui.name_key(e.name)):
        if not e.active or not e.hafas_id or e.hafas_id not in where:
            continue
        c = coverage.get(e.hafas_id)
        q = c.quote.quote if c else None
        lon, lat = where[e.hafas_id]
        quote = "keine Fahrten" if q is None else f"{q * 100:.1f} %".replace(".", ",")
        out.append(
            {
                "name": e.name,
                "lon": lon,
                "lat": lat,
                "color": list(COLORS[level(q, good)]),
                "info": f"Echtzeitquote {quote} · {contribution(c)}",
            }
        )
    return out


def deck(points: list[dict[str, Any]]) -> Any:
    """Karte als pydeck-Objekt. Keine Text-Optionen außer Spaltennamen: pydeck macht aus jedem Text einen
    Ausdruck (aus radius_units="pixels" wurde „@@=pixels“, die Punkte überdeckten die ganze Karte)."""
    import pydeck  # type: ignore[import-untyped]  # gehört zu Streamlit, kein eigenes Paket

    lon = sum(p["lon"] for p in points) / len(points)
    lat = sum(p["lat"] for p in points) / len(points)
    layer = pydeck.Layer(
        "ScatterplotLayer",
        data=points,
        get_position="[lon, lat]",
        get_fill_color="color",
        get_radius=400,  # Meter, auf 6–12 Pixel begrenzt
        radius_min_pixels=6,
        radius_max_pixels=12,
        stroked=True,
        get_line_color=[255, 255, 255],
        line_width_min_pixels=1.5,
        pickable=True,
    )
    return pydeck.Deck(
        layers=[layer],
        initial_view_state=pydeck.ViewState(longitude=lon, latitude=lat, zoom=8),
        tooltip={"text": "{name}\n{info}"},
        map_style=None,
    )


def render(
    conn: Any,
    cfg: config.Config,
    entries: list[stops.StopEntry],
    now: datetime,
) -> tuple[Any, Any]:
    """Reiter „Je Haltestelle“ und „Karte“; gibt die Reiter für „Letzte Messung“ und „Verwalten“ zurück."""
    st.header("Haltestellen")
    since, until = metrics.window(now, DAYS)
    tok = cache.token(conn, now)
    active = [e.hafas_id for e in entries if e.active and e.hafas_id]

    def evaluate() -> tuple[dict[str, metrics.StopCoverage], dict[str, datetime]]:
        h, ops = cfg.metrics.horizon_min, metrics.default_filter(conn)
        states = cache.trip_states(conn, tok, since, until, h, ops)
        return (
            {c.stop_id: c for c in metrics.stop_coverage(states, DAYS, active)},
            metrics.last_run_times(conn, now - timedelta(days=DAYS)),
        )

    # einmal je Datenstand (Haltestellen und ausgeblendete Betreiber gehören zum Datenstand)
    found = cache.memo(tok, ("stops_page", since, until, cfg.metrics.horizon_min), evaluate)
    coverage, last = dict(found[0]), dict(found[1])
    t_table, t_map, t_last, t_manage = st.tabs(["Je Haltestelle", "Karte", "Letzte Messung", "Verwalten"])
    with t_table:
        st.caption(
            f"Letzte {DAYS} Tage, ohne ausgeblendete Betreiber. **Beitrag**: Betreiber oder Linien, die nur "
            "an dieser Haltestelle gemessen werden – ohne sie fehlen sie ganz. „Nichts Eigenes“ = Kandidat "
            "zum Tauschen gegen eine Haltestelle mit neuen Linien (siehe Abdeckung → Optimieren)."
        )
        ui.table(
            stop_rows(entries, coverage, last, cfg.tz),
            column_config={"Echtzeitquote %": ui.quote_column("Echtzeitquote %")},
        )
    with t_map:
        points = map_points(
            entries, coverage, positions(db.load_places(conn)), cfg.alerts.outage_baseline_quote
        )
        if points:
            st.pydeck_chart(deck(points), height=520)
            st.caption(
                f"Farbe = Echtzeitquote der letzten {DAYS} Tage: grün ab "
                f"{cfg.alerts.outage_baseline_quote * 100:.0f} %, gelb ab {MID_QUOTE * 100:.0f} %, "
                "sonst rot; "
                "grau = keine Fahrten. Maus auf den Punkt zeigt Name und Beitrag. Lage = Abfahrtsorte laut "
                "Auskunft; Kartenbilder lädt der Browser von CARTO/OpenStreetMap."
            )
        else:
            st.info("Noch keine Lage bekannt – der Collector speichert sie ab der nächsten Messung.")
    return t_last, t_manage
