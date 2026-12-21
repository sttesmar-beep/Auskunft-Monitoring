"""Test-Helfer: Snapshot-Vergleich und Testdaten-Generator mit Sonderfällen (deterministisch)."""

from __future__ import annotations

import json
import os
import random
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from rmv_monitor.models import Departure

TZ = ZoneInfo("Europe/Berlin")
SNAPSHOT_DIR = Path(__file__).parent / "snapshots"
DATA_DIR = Path(__file__).parent / "daten"

# Absichtlich gemeine Namen: Anführungszeichen, Prozent, Unterstrich, Semikolon, Umlaute, leer
NASTY_NAMES = ["Gießen Bahnhof", "O'Brien-Straße", 'Platz "Am Ü"', "50% _Rabatt_; DROP", "", "Ärzte­haus"]


def assert_snapshot(name: str, data: Any) -> None:
    """Vergleicht mit tests/snapshots/<name>.json. Bewusst aktualisieren: SNAPSHOT_UPDATE=1 pytest …"""
    path = SNAPSHOT_DIR / f"{name}.json"
    text = json.dumps(data, ensure_ascii=False, indent=1, sort_keys=True, default=str) + "\n"
    if os.environ.get("SNAPSHOT_UPDATE") == "1" or not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        if os.environ.get("SNAPSHOT_UPDATE") != "1":
            raise AssertionError(f"Snapshot {path.name} neu angelegt – prüfen und Test erneut starten")
        return
    assert path.read_text(encoding="utf-8") == text, f"Snapshot {path.name} weicht ab"


def departure_dict(d: Departure) -> dict[str, Any]:
    return {
        "stop_id": d.stop_id,
        "from_stop": d.from_stop,
        "line": d.line,
        "direction": d.direction,
        "operator": d.operator,
        "planned": d.planned.isoformat(),
        "realtime": d.realtime.isoformat() if d.realtime else None,
        "cancelled": d.cancelled,
        "delay_min": d.delay_min,
        "source": d.source,
        "trip_id": d.trip_id,
    }


def dep(
    planned: datetime,
    line: str = "Bus 1",
    operator: str = "SWG",
    rt_delay: int | None = 0,
    cancelled: bool = False,
    trip: str | None = None,
    from_stop: str = "Gießen Bahnhof",
    stop_id: str = "936433",
    direction: str = "Klinikum",
) -> Departure:
    return Departure(
        stop_id=stop_id,
        from_stop=from_stop,
        line=line,
        direction=direction,
        operator=operator,
        planned=planned,
        realtime=None if rt_delay is None else planned + timedelta(minutes=rt_delay),
        cancelled=cancelled,
        source="net",
        trip_id=trip or f"{line}|{planned.isoformat()}",
    )


@dataclass
class Generator:
    """Zufällige, aber reproduzierbare Abfahrten inkl. Sonderfällen."""

    seed: int = 4711

    def departures(self, run_ts: datetime, n: int = 40) -> list[Departure]:
        rnd = random.Random(self.seed)
        out = []
        for i in range(n):
            planned = run_ts + timedelta(minutes=rnd.randint(-5, 60))
            name = NASTY_NAMES[i % len(NASTY_NAMES)]
            out.append(
                dep(
                    planned.replace(second=0, microsecond=0),
                    line=rnd.choice(["Bus 1", "Bus X34", "RB 41", "Tram 'Ö'"]),
                    operator=rnd.choice(["SWG", "DB Regio", name]),
                    rt_delay=rnd.choice([None, 0, 2, -1, 15]),
                    cancelled=rnd.random() < 0.05,
                    trip=f"trip-{i}",
                    from_stop=name,
                )
            )
        return out


NAV_KEYS = ("nav_auswerten", "nav_einstellen")  # Seitenwahl in zwei Gruppen (dashboard.NAV_GROUPS)


def go(at: Any, label: str) -> Any:
    """Seite in der Seitenleiste wählen (in der Gruppe, die sie enthält) und neu ausführen."""
    for key in NAV_KEYS:
        radio = at.sidebar.radio(key=key)
        if label in radio.options:
            return radio.set_value(label).run()
    raise KeyError(label)


def current_page(at: Any) -> str | None:
    """Gewählte Seite; in genau einer Gruppe ist etwas gewählt."""
    picked = [at.sidebar.radio(key=k).value for k in NAV_KEYS if at.sidebar.radio(key=k).value]
    assert len(picked) <= 1, picked
    return picked[0] if picked else None
