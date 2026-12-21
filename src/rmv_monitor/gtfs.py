"""Soll-Fahrplan (GTFS, DELFI über gtfs.de) als Grundgesamtheit für die Abdeckungsquote.

Eingelesen wird nur, was die Quote braucht: Abfahrten je Fahrplan-Betreiber (agency), Linie und Kreis an einem
Stichtag (Mittwoch), im RMV-Gebiet. Den Kreis liefert die Haltestellen-ID (DHID „de:06411:…“, Kreisschlüssel
an zweiter Stelle); ohne DHID (gtfs.de: eigene Kurz-IDs) die Koordinaten über die Kreisgrenzen
(`districts.py`). Ergebnis in der Datenbank (Tabellen gtfs_volume, gtfs_meta); die Zip-Datei wird danach
gelöscht. Befehl: `rmv-monitor fahrplan` (monatlich, siehe docs/betrieb.md). Nur Standardbibliothek.

Gezählt wird, was ein Kunde auf einer Abfahrtstafel sieht: jeder Halt einer Fahrt außer dem letzten (Ankunft)
und außer Halten ohne Einstieg (pickup_type 1). stop_times.txt muss dafür nach Fahrt sortiert sein (bei
DELFI so); sonst zählt höchstens ein Endhalt mehr. frequencies.txt (Takt statt Einzelfahrten) wird nicht
ausgewertet und als Warnung gemeldet.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import re
import sqlite3
import urllib.request
import zipfile
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

from rmv_monitor.db import from_db_ts, has_table, to_db_ts
from rmv_monitor.districts import DistrictLocator, default_locator, parse_coord

log = logging.getLogger(__name__)

DEFAULT_URL = "https://download.gtfs.de/germany/free/latest.zip"
MAX_DOWNLOAD_BYTES = 3 * 1024**3
MIN_LOCATED_SHARE = 0.5  # weniger Haltestellen mit Kreisschlüssel/Koordinaten -> Format passt nicht
STICHTAG_WEEKDAY = 2  # Mittwoch: gewöhnlicher Werktag
STICHTAG_CANDIDATES = 8  # so viele Mittwoche ab heute vergleichen, der mit den meisten Fahrten gilt (Ferien)
LOG_MAPPING = "fahrplan.zuordnung"
IGNORE = ""  # Zuordnung „nicht zählen“ (z. B. Fernverkehr, Schiffe)

# RMV-Verbundgebiet: kreisfreie Städte und Landkreise in Hessen (amtlicher Gemeindeschlüssel, 5 Stellen).
# Bei Änderung auch die Grenzen neu erzeugen (tools/kreisgrenzen.py); Test prüft, dass beide passen.
DISTRICTS: dict[str, str] = {
    "06411": "Darmstadt",
    "06412": "Frankfurt am Main",
    "06413": "Offenbach am Main",
    "06414": "Wiesbaden",
    "06415": "Hanau",  # kreisfrei seit 2026 (vorher Main-Kinzig-Kreis); DHID bleiben oft de:06435:…
    "06431": "Kreis Bergstraße",
    "06432": "Landkreis Darmstadt-Dieburg",
    "06433": "Kreis Groß-Gerau",
    "06434": "Hochtaunuskreis",
    "06435": "Main-Kinzig-Kreis",
    "06436": "Main-Taunus-Kreis",
    "06437": "Odenwaldkreis",
    "06438": "Kreis Offenbach",
    "06439": "Rheingau-Taunus-Kreis",
    "06440": "Wetteraukreis",
    "06531": "Landkreis Gießen",
    "06532": "Lahn-Dill-Kreis",
    "06533": "Landkreis Limburg-Weilburg",
    "06534": "Landkreis Marburg-Biedenkopf",
    "06535": "Vogelsbergkreis",
    "06631": "Landkreis Fulda",
}

_DHID = re.compile(r"de:(\d{5})(?::|$)")


class FeedError(Exception):
    """Fahrplandatei fehlt, ist kaputt oder hat ein unerwartetes Format."""


@dataclass(frozen=True)
class Volume:
    agency: str
    line: str
    district: str  # Kreisschlüssel
    departures: int


@dataclass(frozen=True, order=True)
class StopLine:
    """Fahrplan-Linie hält an einer Fahrplan-Haltestelle (Lage WGS84) im Gebiet – zum Wiederfinden gemessener
    Linien (metrics.line_operators)."""

    lon: float
    lat: float
    agency: str
    line: str
    departures: int = 0  # Abfahrten der Linie an dieser Lage am Stichtag (für Vorschläge neuer Haltestellen)


@dataclass(frozen=True, order=True)
class StopName:
    """Name und Kreis einer Fahrplan-Haltestelle (Lage wie in StopLine), für Vorschläge neuer Haltestellen."""

    lon: float
    lat: float
    name: str
    district: str


@dataclass(frozen=True)
class FeedInfo:
    day: date  # Stichtag
    valid_from: date | None
    valid_to: date | None
    stops_total: int
    stops_dhid: int  # Haltestellen mit Kreisschlüssel in der ID
    stops_area: int  # davon im RMV-Gebiet (per Kreisschlüssel oder Koordinaten)
    departures: int
    warnings: tuple[str, ...] = ()
    stops_coord: int = 0  # Haltestellen ohne Kreisschlüssel, aber mit Koordinaten
    stops_area_coord: int = 0  # davon im RMV-Gebiet (Kreis über die Grenzen bestimmt)
    stop_lines: tuple[StopLine, ...] = ()  # welche Linie an welcher Haltestelle abfährt (sortiert)
    stop_names: tuple[StopName, ...] = ()  # Name und Kreis der Haltestellen aus stop_lines (sortiert)


def district_of(stop_id: str) -> str | None:
    m = _DHID.match(stop_id.strip())
    return m[1] if m else None


def pick_day(valid_from: date | None, valid_to: date | None, today: date) -> date:
    """Stichtag: nächster Mittwoch ab heute in der Gültigkeit, sonst der erste Mittwoch der Gültigkeit."""
    start = max(today, valid_from) if valid_from else today
    if valid_to and start > valid_to:
        start = valid_from or today
    day = start + timedelta(days=(STICHTAG_WEEKDAY - start.weekday()) % 7)
    if valid_to and day > valid_to:
        return start
    return day


def candidate_days(valid_from: date | None, valid_to: date | None, today: date) -> list[date]:
    """Mögliche Stichtage: ab pick_day bis zu STICHTAG_CANDIDATES Mittwoche in der Gültigkeit."""
    first = pick_day(valid_from, valid_to, today)
    if first.weekday() != STICHTAG_WEEKDAY:
        return [first]
    days = [first + timedelta(weeks=i) for i in range(STICHTAG_CANDIDATES)]
    return [d for d in days if not valid_to or d <= valid_to]


def _rows(zf: zipfile.ZipFile, name: str, required: bool = True) -> Iterator[dict[str, str]]:
    """Zeilen einer Datei im Zip als dict (Spaltennamen ohne BOM/Leerzeichen)."""
    try:
        raw = zf.open(name)
    except KeyError:
        if required:
            raise FeedError(f"{name} fehlt in der Fahrplandatei") from None
        return
    with raw, io.TextIOWrapper(raw, encoding="utf-8-sig", newline="") as text:
        reader = csv.reader(text)
        header = [h.strip() for h in next(reader, [])]
        for values in reader:
            if values:
                yield dict(zip(header, values, strict=False))


def _count_departures(
    zf: zipfile.ZipFile, trip_route: dict[str, int], stop_district: dict[str, str]
) -> tuple[Counter[tuple[int, str]], Counter[tuple[str, int]]]:
    """Abfahrten je (Linie, Kreis) aus stop_times.txt (groß: ohne dict je Zeile gelesen); dazu Abfahrten je
    (Haltestelle, Linie)."""
    counts: Counter[tuple[int, str]] = Counter()
    served: Counter[tuple[str, int]] = Counter()
    try:
        raw = zf.open("stop_times.txt")
    except KeyError:
        raise FeedError("stop_times.txt fehlt in der Fahrplandatei") from None
    with raw, io.TextIOWrapper(raw, encoding="utf-8-sig", newline="") as text:
        reader = csv.reader(text)
        header = [h.strip() for h in next(reader, [])]
        try:
            i_trip, i_stop = header.index("trip_id"), header.index("stop_id")
        except ValueError:
            raise FeedError("stop_times.txt ohne Spalte trip_id oder stop_id") from None
        i_pick = header.index("pickup_type") if "pickup_type" in header else None
        width = max(i_trip, i_stop, i_pick or 0)
        pending: tuple[int, str, str] | None = None  # Halt der laufenden Fahrt; zählt erst mit einem weiteren
        current = ""
        for values in reader:
            if len(values) <= width:
                continue
            tid = values[i_trip].strip()
            if tid != current:
                current, pending = tid, None  # pending war der letzte Halt der vorigen Fahrt (Ankunft)
            elif pending is not None:
                counts[pending[:2]] += 1
                served[(pending[2], pending[0])] += 1
                pending = None
            idx = trip_route.get(tid)
            if idx is None:
                continue
            sid = values[i_stop].strip()
            code = stop_district.get(sid)
            if code is not None and (i_pick is None or values[i_pick].strip() != "1"):
                pending = (idx, code, sid)
    return counts, served


def _date(value: str) -> date:
    v = value.strip()
    if len(v) != 8 or not v.isdigit():
        raise FeedError(f"Datum im Fahrplan nicht lesbar: {v[:20]!r}")
    try:
        return date(int(v[:4]), int(v[4:6]), int(v[6:]))
    except ValueError as exc:
        raise FeedError(f"Datum im Fahrplan nicht lesbar: {v!r}") from exc


_Weekly = list[tuple[str, date, date, str]]
_Exceptions = list[tuple[str, date, str]]


def _active(weekly: _Weekly, exceptions: _Exceptions, day: date) -> set[str]:
    active = {sid for sid, start, end, days in weekly if start <= day <= end and days[day.weekday()] == "1"}
    for sid, when, kind in exceptions:
        if when == day:
            if kind == "1":
                active.add(sid)
            elif kind == "2":
                active.discard(sid)
    return active


def _services(
    zf: zipfile.ZipFile, today: date, day: date | None
) -> tuple[set[str], date, date | None, date | None]:
    """Am Stichtag verkehrende service_id; dazu Stichtag und Gültigkeitszeitraum. Ohne vorgegebenen Tag: der
    Mittwoch mit den meisten Fahrten unter candidate_days (Ferien meiden), Gleichstand -> der frühere."""
    weekly: _Weekly = []
    for r in _rows(zf, "calendar.txt", required=False):
        days = "".join(
            r.get(k, "0").strip() or "0"
            for k in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
        )
        weekly.append((r["service_id"], _date(r["start_date"]), _date(r["end_date"]), days))
    exceptions: _Exceptions = [
        (r["service_id"], _date(r["date"]), r.get("exception_type", "").strip())
        for r in _rows(zf, "calendar_dates.txt", required=False)
    ]
    if not weekly and not exceptions:
        raise FeedError("calendar.txt und calendar_dates.txt fehlen oder sind leer")
    starts = [w[1] for w in weekly] + [e[1] for e in exceptions]
    ends = [w[2] for w in weekly] + [e[1] for e in exceptions]
    valid_from, valid_to = min(starts), max(ends)
    if day is None:
        candidates = candidate_days(valid_from, valid_to, today)
        day = candidates[0]
        if len(candidates) > 1:
            per_service = Counter(r.get("service_id", "").strip() for r in _rows(zf, "trips.txt"))

            def trips_on(d: date) -> tuple[int, int]:
                return sum(per_service[sid] for sid in _active(weekly, exceptions, d)), -d.toordinal()

            day = max(candidates, key=trips_on)
    return _active(weekly, exceptions, day), day, valid_from, valid_to


def read_feed(
    path: Path,
    today: date,
    day: date | None = None,
    districts: dict[str, str] | None = None,
    locator: DistrictLocator | None = None,
) -> tuple[list[Volume], FeedInfo]:
    """Abfahrten im Gebiet am Stichtag je (Betreiber, Linie, Kreis), sortiert; sonst FeedError.

    Kreis je Haltestelle: aus der DHID, sonst aus den Koordinaten (locator, Standard: mitgelieferte Grenzen).
    """
    area = DISTRICTS if districts is None else districts
    try:
        zf = zipfile.ZipFile(path)
    except (OSError, zipfile.BadZipFile) as exc:
        raise FeedError(f"Fahrplandatei nicht lesbar: {exc}") from exc
    with zf:
        agencies = {
            r.get("agency_id", "").strip(): r.get("agency_name", "").strip() for r in _rows(zf, "agency.txt")
        }
        single = next(iter(agencies.values())) if len(agencies) == 1 else ""

        stop_district: dict[str, str] = {}
        stop_coord: dict[str, tuple[float, float]] = {}
        stop_name: dict[str, str] = {}
        total = with_dhid = with_coord = area_coord = 0
        samples: list[str] = []
        for r in _rows(zf, "stops.txt"):
            sid = r.get("stop_id", "").strip()
            total += 1
            code = district_of(sid)
            coord = parse_coord(r.get("stop_lat", ""), r.get("stop_lon", ""))
            if code is not None:
                with_dhid += 1
            else:
                if coord is None:
                    if len(samples) < 5:
                        samples.append(sid)
                    continue
                with_coord += 1
                if locator is None:
                    locator = default_locator()
                code = locator.locate(*coord)
                if code is None:
                    continue
                if code in area:
                    area_coord += 1
            if code in area:
                stop_district[sid] = code
                if coord is not None:
                    stop_coord[sid] = coord
                    stop_name[sid] = r.get("stop_name", "").strip()
        if not total or (with_dhid + with_coord) / total < MIN_LOCATED_SHARE:
            raise FeedError(
                f"Nur {with_dhid + with_coord} von {total} Haltestellen mit Kreisschlüssel (de:XXXXX:…) "
                f"oder Koordinaten – Format unbekannt, nichts übernommen. "
                f"Beispiele: {', '.join(samples) or '–'}"
            )

        active, day, valid_from, valid_to = _services(zf, today, day)

        route_keys: dict[str, int] = {}
        keys: list[tuple[str, str]] = []
        for r in _rows(zf, "routes.txt"):
            agency = agencies.get(r.get("agency_id", "").strip(), single) or "(ohne Betreiber)"
            line = (r.get("route_short_name") or "").strip() or (r.get("route_long_name") or "").strip()
            key = (agency, line or r["route_id"].strip())
            route_keys[r["route_id"].strip()] = len(keys)
            keys.append(key)

        trip_route: dict[str, int] = {}
        for r in _rows(zf, "trips.txt"):
            if r.get("service_id", "").strip() in active:
                idx = route_keys.get(r.get("route_id", "").strip())
                if idx is not None:
                    trip_route[r["trip_id"].strip()] = idx

        counts, served = _count_departures(zf, trip_route, stop_district)

        warnings = []
        if any(True for _ in _rows(zf, "frequencies.txt", required=False)):
            warnings.append("frequencies.txt wird nicht ausgewertet (Fahrten im Takt fehlen in der Zählung)")

    merged: Counter[tuple[str, str, str]] = Counter()
    for (idx, code), n in counts.items():
        agency, line = keys[idx]
        merged[(agency, line, code)] += n
    at_place: Counter[tuple[float, float, str, str]] = Counter()  # Steige an gleicher Lage zusammen
    for (sid, idx), n in served.items():
        if sid in stop_coord:
            at_place[(*stop_coord[sid], *keys[idx])] += n
    stop_lines = sorted(StopLine(*k, n) for k, n in at_place.items())
    named = {sid for sid, _idx in served if stop_name.get(sid)}
    first_name: dict[tuple[float, float], StopName] = {}
    for sid in sorted(named):  # gleiche Lage, verschiedene Namen: der erste nach ID (eindeutig)
        first_name.setdefault(stop_coord[sid], StopName(*stop_coord[sid], stop_name[sid], stop_district[sid]))
    stop_names = sorted(first_name.values())
    out = [Volume(a, ln, c, n) for (a, ln, c), n in merged.items()]
    out.sort(key=lambda v: (v.agency.casefold(), v.line.casefold(), v.district, v.agency, v.line))
    info = FeedInfo(
        day=day,
        valid_from=valid_from,
        valid_to=valid_to,
        stops_total=total,
        stops_dhid=with_dhid,
        stops_area=len(stop_district),
        departures=sum(v.departures for v in out),
        warnings=tuple(warnings),
        stops_coord=with_coord,
        stops_area_coord=area_coord,
        stop_lines=tuple(stop_lines),
        stop_names=tuple(stop_names),
    )
    return out, info


def download(url: str, target: Path, limit: int = MAX_DOWNLOAD_BYTES) -> int:
    """Datei per https herunterladen (erst .part, dann umbenennen); Größe in Bytes."""
    if not url.startswith("https://"):
        raise FeedError("Nur https-Adressen erlaubt")
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(target.name + ".part")
    size = 0
    try:
        with urllib.request.urlopen(url, timeout=120) as resp, part.open("wb") as out:  # noqa: S310 (nur https)
            while chunk := resp.read(1024 * 1024):
                size += len(chunk)
                if size > limit:
                    raise FeedError(f"Download größer als {limit // 1024**2} MB – abgebrochen")
                out.write(chunk)
        part.replace(target)
    except OSError as exc:
        raise FeedError(f"Download fehlgeschlagen: {exc}") from exc
    finally:
        part.unlink(missing_ok=True)
    return size


# --- Datenbank ---


def store(conn: sqlite3.Connection, rows: list[Volume], info: FeedInfo, source: str, now: datetime) -> None:
    """Fahrplanzahlen ersetzen (alles oder nichts)."""
    meta = {
        "day": info.day.isoformat(),
        "valid_from": info.valid_from.isoformat() if info.valid_from else "",
        "valid_to": info.valid_to.isoformat() if info.valid_to else "",
        "imported_ts": to_db_ts(now),
        "source": source,
        "stops_area": str(info.stops_area),
        "departures": str(info.departures),
        "warnings": json.dumps(list(info.warnings), ensure_ascii=False),
    }
    with conn:
        conn.execute("DELETE FROM gtfs_volume")
        conn.executemany(
            "INSERT INTO gtfs_volume (agency, line, district, departures) VALUES (?, ?, ?, ?)",
            [(v.agency, v.line, v.district, v.departures) for v in rows],
        )
        conn.execute("DELETE FROM gtfs_stop_lines")
        conn.executemany(
            "INSERT OR IGNORE INTO gtfs_stop_lines (lon, lat, agency, line, departures) "
            "VALUES (?, ?, ?, ?, ?)",
            [(s.lon, s.lat, s.agency, s.line, s.departures) for s in info.stop_lines],
        )
        conn.execute("DELETE FROM gtfs_stop_names")
        conn.executemany(
            "INSERT OR IGNORE INTO gtfs_stop_names (lon, lat, name, district) VALUES (?, ?, ?, ?)",
            [(n.lon, n.lat, n.name, n.district) for n in info.stop_names],
        )
        conn.execute("DELETE FROM gtfs_meta")
        conn.executemany("INSERT INTO gtfs_meta (key, value) VALUES (?, ?)", sorted(meta.items()))


@dataclass(frozen=True)
class Stored:
    rows: list[Volume]
    day: date
    imported: datetime
    source: str
    warnings: tuple[str, ...]
    stop_lines: list[StopLine]  # leer, wenn vor Schema 9 eingelesen (dann neu einlesen)
    stop_names: list[StopName] = field(default_factory=list)  # leer, wenn vor Schema 11 eingelesen


def _load_stop_lines(conn: sqlite3.Connection) -> list[StopLine]:
    """Linien je Fahrplan-Haltestelle; Abfahrten erst ab Schema 11 (vorher 0)."""
    if not has_table(conn, "gtfs_stop_lines"):
        return []
    cols = {r[1] for r in conn.execute("PRAGMA table_info(gtfs_stop_lines)")}
    query = (
        "SELECT lon, lat, agency, line, departures FROM gtfs_stop_lines ORDER BY lon, lat, agency, line"
        if "departures" in cols
        else "SELECT lon, lat, agency, line, 0 FROM gtfs_stop_lines ORDER BY lon, lat, agency, line"
    )
    return [StopLine(float(r[0]), float(r[1]), r[2], r[3], int(r[4])) for r in conn.execute(query)]


def load(conn: sqlite3.Connection) -> Stored | None:
    """Eingelesener Fahrplan; None, wenn noch keiner eingelesen wurde (oder Datenbank vor Schema 8)."""
    if not has_table(conn, "gtfs_meta"):
        return None
    meta = {r[0]: r[1] for r in conn.execute("SELECT key, value FROM gtfs_meta ORDER BY key")}
    if "day" not in meta:
        return None
    rows = [
        Volume(r[0], r[1], r[2], int(r[3]))
        for r in conn.execute(
            "SELECT agency, line, district, departures FROM gtfs_volume ORDER BY agency, line, district"
        )
    ]
    return Stored(
        rows=rows,
        day=date.fromisoformat(meta["day"]),
        imported=from_db_ts(meta["imported_ts"]),
        source=meta.get("source", ""),
        warnings=tuple(json.loads(meta.get("warnings") or "[]")),
        stop_lines=_load_stop_lines(conn),
        stop_names=[
            StopName(float(r[0]), float(r[1]), r[2], r[3])
            for r in conn.execute("SELECT lon, lat, name, district FROM gtfs_stop_names ORDER BY lon, lat")
        ]
        if has_table(conn, "gtfs_stop_names")
        else [],
    )


def mapping(conn: sqlite3.Connection) -> dict[str, str]:
    """Von Hand gepflegte Zuordnung Fahrplan-Betreiber -> Betreiber der Auskunft (IGNORE = nicht zählen)."""
    if not has_table(conn, "gtfs_agency_map"):
        return {}
    return dict(conn.execute("SELECT agency, operator FROM gtfs_agency_map ORDER BY agency").fetchall())


def save_mapping(conn: sqlite3.Connection, new: dict[str, str], now: datetime) -> int:
    """Zuordnung ersetzen (alles oder nichts, mit Protokoll); Anzahl geänderter Einträge."""
    old = mapping(conn)
    changed = {k for k in set(old) | set(new) if old.get(k) != new.get(k)}
    if not changed:
        return 0
    with conn:
        conn.execute("DELETE FROM gtfs_agency_map")
        conn.executemany("INSERT INTO gtfs_agency_map (agency, operator) VALUES (?, ?)", sorted(new.items()))
        conn.execute(
            "INSERT INTO settings_log (ts, key, old_value, new_value) VALUES (?, ?, ?, ?)",
            (
                to_db_ts(now),
                LOG_MAPPING,
                json.dumps({k: old.get(k) for k in sorted(changed)}, ensure_ascii=False),
                json.dumps({k: new.get(k) for k in sorted(changed)}, ensure_ascii=False),
            ),
        )
    log.info("Zuordnung Fahrplan-Betreiber geändert: %d Einträge", len(changed))
    return len(changed)
