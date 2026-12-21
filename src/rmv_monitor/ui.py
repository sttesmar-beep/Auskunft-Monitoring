"""Gemeinsame Bausteine der Oberfläche: Tabellen mit deutschem Zahlenformat, Seitenkopf.

Zahlen in Tabellen zeigt der Browser im Format seiner Sprache („localized“: in deutschen Browsern 26.115 und
89,5). Spalten mit Kennungen (HAFAS-ID usw.) bleiben unformatiert, sonst stünde dort 936.433.
"""

from collections.abc import Mapping, Sequence
from typing import Any

import streamlit as st

from rmv_monitor import metrics

QUOTE_COLOR = "#338ced"
_ID_HINTS = ("id", "nr", "nummer", "kennung")


name_key = metrics.name_key  # Sortierung von Namen: eine Regel, in metrics.py


def _is_number(v: object) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool)


def _is_id(name: str) -> bool:
    words = name.casefold().replace("-", " ").replace("_", " ").split()
    return any(w in _ID_HINTS for w in words)


def number_columns(rows: Any) -> dict[str, Any]:
    """Spalten, deren Werte alle Zahlen sind (leere erlaubt), mit Zahlenformat des Browsers."""
    if not isinstance(rows, Sequence) or not rows or not all(isinstance(r, Mapping) for r in rows):
        return {}
    keys: dict[str, None] = {}
    for r in rows:
        keys.update(dict.fromkeys(r))
    out: dict[str, Any] = {}
    for k in keys:
        values = [r.get(k) for r in rows if r.get(k) is not None]
        if values and all(_is_number(v) for v in values) and not _is_id(str(k)):
            out[str(k)] = st.column_config.NumberColumn(str(k), format="localized")
    return out


def quote_column(label: str) -> Any:
    """Balken 0–100 mit Zahl im Format des Browsers (89,5 statt 89.5); „%“ steht im Spaltennamen."""
    return st.column_config.ProgressColumn(
        label, min_value=0, max_value=100, format="localized", color=QUOTE_COLOR
    )


def _text(v: object) -> object:
    if isinstance(v, float):
        return f"{v:g}".replace(".", ",")
    return str(v) if _is_number(v) else v


def mixed_as_text(rows: Any) -> Any:
    """Spalten mit Zahlen und Text (z. B. „–“ für fehlend) ganz als Text: Streamlit wandelt sie sonst selbst
    um und schreibt bei jedem Aufruf eine Warnung ins Log. Anzeige gleich, Kommazahlen deutsch."""
    if not isinstance(rows, Sequence) or not rows or not all(isinstance(r, Mapping) for r in rows):
        return rows
    mixed = set()
    for k in {k for r in rows for k in r}:
        values = [r.get(k) for r in rows if r.get(k) is not None]
        if any(_is_number(v) for v in values) and any(isinstance(v, str) for v in values):
            mixed.add(k)
    if not mixed:
        return rows
    return [{k: _text(v) if k in mixed else v for k, v in r.items()} for r in rows]


def table(rows: Any, column_config: Mapping[str, Any] | None = None, **kwargs: Any) -> Any:
    """st.dataframe ohne Index, volle Breite, Zahlen deutsch formatiert; eigene Spalten gehen vor."""
    config = {**number_columns(rows), **(column_config or {})}
    return st.dataframe(mixed_as_text(rows), hide_index=True, column_config=config or None, **kwargs)


_HEAD_CSS = (
    "<style>"
    ".app-head{font-size:.95rem;font-weight:600;opacity:.65;margin:-.5rem 0 .25rem 0;letter-spacing:.01em}"
    # Handy: Platz unter der Kopfleiste (Menüknöpfe), Zwischenüberschriften kleiner
    "@media (max-width:640px){[data-testid=stMainBlockContainer]{padding-top:3.5rem}"
    ".app-head{margin:0 0 .25rem 0}[data-testid=stMainBlockContainer] h3{font-size:1.3rem}}"
    # Kennzahlen-Zeile nur auf schmalen Bildschirmen (Handy): Quote ohne Scrollen sichtbar
    ".kpi-mobile{display:none}"
    "@media (max-width:640px){.kpi-mobile{display:flex;flex-wrap:wrap;gap:4px 14px;align-items:baseline;"
    "border-left:6px solid #338ced;background:rgba(51,140,237,.10);border-radius:6px;padding:6px 12px;"
    "margin:0 0 8px 0}.kpi-mobile b{font-size:1.35rem}}"
    "</style>"
)


def page_head() -> None:
    """Kleiner Anwendungsname über jeder Seite (statt großem Titel), dazu Stil für Handy-Kennzahlen."""
    st.markdown(_HEAD_CSS + '<div class="app-head">RMV Echtzeit-Monitoring</div>', unsafe_allow_html=True)
