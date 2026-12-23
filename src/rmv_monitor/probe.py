"""Machbarkeitsprobe „direkte Abfrage“ (`rmv-monitor direktprobe`).

Frage: Liefert dieselbe StationBoard-Anfrage, die die RMV-Web-App im Browser an …/auskunft/gate schickt, auch
ohne Browser dieselbe Tafel? Dann könnte der Collector die meisten Haltestellen direkt abfragen (wenig CPU)
und den Browser nur noch als Stichprobe der Endkundensicht nutzen.

Ablauf: eine Haltestelle wie gewohnt im Browser messen, dabei die StationBoard-Anfrage aufheben
(Collector(keep_request=True)), sie **genau einmal** per HTTPS wiederholen und beide Tafeln je Fahrt
vergleichen. Ausgegeben werden nur Namen von Feldern, Kopfzeilen und Cookies, nie ihre Werte (Kennungen der
Web-App, Sitzung).
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlsplit
from zoneinfo import ZoneInfo

from rmv_monitor.collector import BoardRequest
from rmv_monitor.hafas import find_station_boards, parse_payloads
from rmv_monitor.models import Departure, dedupe

TIMEOUT_S = 20
# Nicht mitschicken: ergibt urllib selbst (Host, Länge), Kompression (urllib entpackt nicht), Cookies
# (eigene Kopfzeile), HTTP/2-Pseudoköpfe (:method …)
SKIP_HEADERS = frozenset({"host", "content-length", "connection", "accept-encoding", "cookie"})

Sender = Callable[[str, bytes, dict[str, str], float], tuple[int, str]]


def https_post(url: str, body: bytes, headers: dict[str, str], timeout: float) -> tuple[int, str]:
    """POST nur an https://; liefert (HTTP-Status, Text), auch bei Fehlerstatus."""
    if urlsplit(url).scheme != "https":
        raise ValueError(f"nur https:// erlaubt: {urlsplit(url).scheme}://")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")  # noqa: S310 - nur https (oben)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (Schema oben geprüft)
            return int(resp.status), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read().decode("utf-8", "replace")


def replay_headers(req: BoardRequest, with_cookies: bool = True) -> dict[str, str]:
    headers = {
        k: v for k, v in req.headers.items() if k.lower() not in SKIP_HEADERS and not k.startswith(":")
    }
    if with_cookies and req.cookies:
        headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in sorted(req.cookies.items()))
    return headers


def describe_request(req: BoardRequest) -> list[str]:
    """Aufbau der Anfrage ohne Werte: Adresse, Parameter, Felder, Kopfzeilen, Cookies."""
    parts = urlsplit(req.url)
    params = [k for k, _v in parse_qsl(parts.query, keep_blank_values=True)]
    try:
        body: Any = json.loads(req.body)
    except ValueError:
        body = None
    lines = [f"Adresse: {parts.scheme}://{parts.netloc}{parts.path}"]
    lines.append(f"Parameter in der Adresse: {', '.join(params) or 'keine'}")
    if isinstance(body, dict):
        lines.append(f"Felder der Anfrage: {', '.join(sorted(body))}")
        auth = body.get("auth")
        if isinstance(auth, dict):
            lines.append(f"Kennung (auth): Felder {', '.join(sorted(auth))}, Typ {auth.get('type', '?')}")
        meths = [s.get("meth") for s in body.get("svcReqL") or [] if isinstance(s, dict)]
        lines.append(f"Abfragen: {', '.join(str(m) for m in meths) or 'keine'}")
    else:
        lines.append("Anfrage ist kein JSON")
    lines.append(f"Kopfzeilen: {', '.join(sorted(k for k in req.headers if not k.startswith(':')))}")
    lines.append(f"Cookies: {', '.join(sorted(req.cookies)) or 'keine'}")
    return lines


def hafas_errors(text: str | None) -> list[str]:
    """Fehlercodes der HAFAS-Antwort (alles außer OK), z. B. AUTH, CGI_READ_FAILED; leer = keine."""
    try:
        data = json.loads(text or "")
    except ValueError:
        return ["keine JSON-Antwort"]
    if not isinstance(data, dict):
        return ["keine JSON-Antwort"]
    errs = [str(data["err"])] if data.get("err") not in (None, "OK") else []
    for svc in data.get("svcResL") or []:
        if isinstance(svc, dict) and svc.get("err") not in (None, "OK"):
            errs.append(f"{svc.get('meth', '?')}: {svc.get('err')}")
    return errs


def departures(text: str | None, stop_id: str, tz: ZoneInfo) -> list[Departure]:
    try:
        data = json.loads(text or "")
    except ValueError:
        return []
    if not isinstance(data, dict) or not find_station_boards(data):
        return []
    return dedupe(parse_payloads([data], stop_id, tz))


def _key(d: Departure) -> tuple[str, str, str]:
    return (d.trip_id, d.from_stop, d.planned.isoformat())


@dataclass
class Comparison:
    browser: int = 0
    direct: int = 0
    common: int = 0
    rt_browser: int = 0  # gemeinsame Fahrten mit Echtzeit im Browser
    rt_direct: int = 0
    rt_differs: list[str] = field(default_factory=list)  # Echtzeit nur auf einer Seite
    delay_differs: int = 0  # beide mit Echtzeit, Prognose anders (darf sich zwischen zwei Abrufen ändern)
    cancelled_differs: int = 0

    @property
    def same(self) -> bool:
        return (
            self.browser > 0
            and self.browser == self.direct == self.common
            and not self.rt_differs
            and not self.cancelled_differs
        )

    def similar(self, tolerance: int) -> bool:
        """Wie `same`, aber bis zu `tolerance` Fahrten dürfen am Rand der Tafel fehlen (Sekunden zwischen
        zwei Abrufen: eine Fahrt fährt ab, eine neue rückt nach)."""
        return (
            self.browser > 0
            and self.common >= max(self.browser, self.direct) - tolerance
            and not self.rt_differs
            and not self.cancelled_differs
        )


def compare(browser: list[Departure], direct: list[Departure]) -> Comparison:
    a = {_key(d): d for d in browser}
    b = {_key(d): d for d in direct}
    c = Comparison(browser=len(a), direct=len(b))
    for k in sorted(a.keys() & b.keys()):
        x, y = a[k], b[k]
        c.common += 1
        c.rt_browser += x.realtime is not None
        c.rt_direct += y.realtime is not None
        if (x.realtime is None) != (y.realtime is None):
            c.rt_differs.append(f"{x.line} {x.planned:%H:%M} → {x.direction}")
        elif x.realtime != y.realtime:
            c.delay_differs += 1
        if x.cancelled != y.cancelled:
            c.cancelled_differs += 1
    return c


@dataclass
class ProbeResult:
    ok: bool
    verdict: str
    lines: list[str]


def run_probe(
    req: BoardRequest,
    stop_id: str,
    tz: ZoneInfo,
    send: Sender | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> ProbeResult:
    """Anfrage genau einmal direkt wiederholen und mit der Antwort im Browser vergleichen."""
    send = send or https_post  # erst hier nachschlagen (Tests ersetzen https_post)
    lines = describe_request(req)
    browser = departures(req.response, stop_id, tz)
    lines.append(
        f"Browser: {len(browser)} Abfahrten, HAFAS-Fehler: {', '.join(hafas_errors(req.response)) or 'keine'}"
    )
    started = clock()
    try:
        status, text = send(req.url, req.body.encode("utf-8"), replay_headers(req), TIMEOUT_S)
    except Exception as exc:
        first = (str(exc).strip().splitlines() or [type(exc).__name__])[0]
        lines.append(f"Direkt: keine Antwort ({type(exc).__name__}: {first[:200]})")
        return ProbeResult(False, "direkte Abfrage nicht möglich (keine Antwort)", lines)
    seconds = clock() - started
    errs = hafas_errors(text)
    direct = departures(text, stop_id, tz)
    lines.append(
        f"Direkt: HTTP {status} in {seconds:.2f} s, {len(text)} Zeichen, {len(direct)} Abfahrten, "
        f"HAFAS-Fehler: {', '.join(errs) or 'keine'}"
    )
    if status >= 400:
        return ProbeResult(False, f"direkte Abfrage abgelehnt (HTTP {status})", lines)
    if not direct:
        why = f" ({', '.join(errs)})" if errs else ""
        return ProbeResult(False, f"direkte Abfrage ohne Tafel{why}", lines)
    c = compare(browser, direct)
    lines.append(
        f"Vergleich je Fahrt: Browser {c.browser}, direkt {c.direct}, gemeinsam {c.common}; "
        f"mit Echtzeit Browser {c.rt_browser}, direkt {c.rt_direct}; Echtzeit nur auf einer Seite "
        f"{len(c.rt_differs)}; Prognose verschieden {c.delay_differs}; "
        f"Ausfall verschieden {c.cancelled_differs}"
    )
    lines += [f"  Echtzeit verschieden: {t}" for t in c.rt_differs[:10]]
    if c.same:
        return ProbeResult(True, "direkte Abfrage liefert dieselbe Tafel – Mischbetrieb machbar", lines)
    return ProbeResult(False, "direkte Abfrage liefert eine andere Tafel – Unterschiede ansehen", lines)
