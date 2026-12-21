"""Auswertung der HAFAS-Antworten (Methode StationBoard), wie sie die Web-App lädt.

Feldzuordnung, am 16.12.2026 mit einer echten Antwort geprüft (tests/daten/stationboard_echt.json):
stbStop.dTimeS = Soll, stbStop.dTimeR = Prognose (fehlt = keine Echtzeit; die App zeigt dann auch
keine, selbst wenn dProgType = PROGNOSED), stbStop.dCncl = Ausfall, prodL[].name = Linie (so von RMV
geliefert, z. B. „Bus 11“, „BusGI-21“, „RB41“), prodL[].oprX -> opL[].name = Betreiber,
jnyL[].jid = Fahrt-ID (Ringlinien: dieselbe jid mehrfach je Haltestelle), dirTxt = Ziel,
locL[stbStop.locX] = Abfahrtsort (die Tafel enthält auch Nachbarhaltestellen), dessen crd.x/crd.y =
Länge/Breite in Millionstel Grad, prodL[].prodCtx.lineId = DLID der Linie (z. B. „de:rmv:00004300:“).
"""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from rmv_monitor.models import Departure

log = logging.getLogger(__name__)


def find_station_boards(payload: Any) -> list[dict[str, Any]]:
    """Alle StationBoard-Ergebnisse (res) aus einer mgate-Antwort holen."""
    if not isinstance(payload, dict):
        return []
    boards: list[dict[str, Any]] = []
    for svc in payload.get("svcResL") or []:
        if not isinstance(svc, dict) or svc.get("meth") != "StationBoard":
            continue
        if svc.get("err", "OK") != "OK":
            log.warning("StationBoard meldet Fehler: %s %s", svc.get("err"), svc.get("errTxt", ""))
            continue
        res = svc.get("res")
        if isinstance(res, dict):
            boards.append(res)
    return boards


def parse_hafas_time(day: date, value: str | None, tz: ZoneInfo) -> datetime | None:
    """HAFAS-Zeit 'HHMMSS' oder 'DDHHMMSS' (Tagesversatz) zu datetime."""
    if not value or not value.isdigit() or len(value) not in (6, 8):
        return None
    offset_days = int(value[:-6]) if len(value) == 8 else 0
    hh, mm, ss = int(value[-6:-4]), int(value[-4:-2]), int(value[-2:])
    offset_days += hh // 24
    hh %= 24
    if mm > 59 or ss > 59:
        return None
    # Wanduhrzeit erst naiv rechnen, dann Zeitzone setzen (richtig auch an Tagen der Zeitumstellung)
    naive = datetime(day.year, day.month, day.day, hh, mm, ss) + timedelta(days=offset_days)  # noqa: DTZ001
    return naive.replace(tzinfo=tz)


def _get(lst: Any, idx: Any) -> dict[str, Any]:
    if isinstance(lst, list) and isinstance(idx, int) and 0 <= idx < len(lst) and isinstance(lst[idx], dict):
        item: dict[str, Any] = lst[idx]
        return item
    return {}


def _text(value: Any) -> str:
    return " ".join(str(value).split()) if value is not None else ""


def _coord(loc: dict[str, Any]) -> tuple[float | None, float | None]:
    """(Länge, Breite) aus loc.crd (Millionstel Grad); (None, None), wenn fehlt oder unplausibel."""
    crd = loc.get("crd")
    if not isinstance(crd, dict):
        return None, None
    x, y = crd.get("x"), crd.get("y")
    if not isinstance(x, int) or not isinstance(y, int) or isinstance(x, bool) or isinstance(y, bool):
        return None, None
    lon, lat = x / 1e6, y / 1e6
    if not (-180 <= lon <= 180 and -90 <= lat <= 90) or (x == 0 and y == 0):
        return None, None
    return lon, lat


def parse_station_board(res: dict[str, Any], stop_id: str, tz: ZoneInfo) -> list[Departure]:
    common = res.get("common") or {}
    prod_l = common.get("prodL") or []
    op_l = common.get("opL") or []
    loc_l = common.get("locL") or []
    out: list[Departure] = []
    for jny in res.get("jnyL") or []:
        if not isinstance(jny, dict):
            continue
        stb = jny.get("stbStop") or {}
        raw_date = str(jny.get("date") or res.get("sD") or "")
        try:
            day = datetime.strptime(raw_date, "%Y%m%d").date()  # noqa: DTZ007 (nur Datum)
        except ValueError:
            log.debug("Abfahrt ohne gültiges Datum übersprungen: %r", raw_date)
            continue
        planned = parse_hafas_time(day, stb.get("dTimeS"), tz)
        if planned is None:  # z. B. Ankunft/Endhalt ohne Abfahrtszeit
            continue
        realtime = parse_hafas_time(day, stb.get("dTimeR"), tz)
        prod_x = stb.get("dProdX", jny.get("prodX"))
        prod = _get(prod_l, prod_x)
        line = _text(prod.get("name") or prod.get("nameS") or (prod.get("prodCtx") or {}).get("name"))
        operator = _text(_get(op_l, prod.get("oprX")).get("name"))
        loc = _get(loc_l, stb.get("locX"))
        from_stop = _text(loc.get("name"))
        lon, lat = _coord(loc)
        cancelled = bool(stb.get("dCncl") or jny.get("isCncl"))
        trip_id = _text(jny.get("jid")) or f"net:{line}|{jny.get('dirTxt', '')}|{planned.isoformat()}"
        out.append(
            Departure(
                stop_id=stop_id,
                from_stop=from_stop,
                line=line or "?",
                direction=_text(jny.get("dirTxt")),
                operator=operator,
                planned=planned,
                realtime=None if cancelled else realtime,
                cancelled=cancelled,
                source="net",
                trip_id=trip_id,
                line_id=_text((prod.get("prodCtx") or {}).get("lineId")),
                lon=lon,
                lat=lat,
            )
        )
    return out


def parse_payloads(payloads: list[Any], stop_id: str, tz: ZoneInfo) -> list[Departure]:
    deps: list[Departure] = []
    for payload in payloads:
        for res in find_station_boards(payload):
            deps.extend(parse_station_board(res, stop_id, tz))
    return deps
