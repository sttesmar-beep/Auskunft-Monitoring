"""Mischbetrieb (direct.py, scheduler._mixed_round): Stichprobe im Browser, Vorlage prüfen, übrige
direkt, Rückfall in den Browser; Alarme „Direktabfrage gestört“ / „Web-App gestört“; Einstellungen;
Kennung der Web-App nie in Protokoll oder Datenbank.

Gegenproben: abgelehnte, fehlerhafte und abweichende Antworten, Ausfälle mitten in der Runde, keine
Vorlage, veraltete Vorlage, Direktabfrage aus, Sonderzeichen in Haltestellennamen.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar

import pytest

from rmv_monitor import alerts, config, dashboard, db, direct, metrics, scheduler, settings
from rmv_monitor.collector import BoardRequest
from rmv_monitor.config import Config, Stop
from rmv_monitor.db import RunResult
from tests.helpers import DATA_DIR, TZ

SECRET = "aid-Geheim-'%_;-Ä"
ECHT = (DATA_DIR / "stationboard_echt.json").read_text(encoding="utf-8")
NOW = datetime(2026, 12, 23, 10, 15, 30, tzinfo=TZ)
STOPS = tuple(Stop(str(3000 + n), f"Halt {n} ' \" % _ ; Ä") for n in range(8))


def web_body(stop_id: str, date: str = "20261223", tm: str = "101500") -> str:
    return json.dumps(
        {
            "ver": "1.59",
            "lang": "deu",
            "id": "abc123",
            "formatted": False,
            "auth": {"type": "AID", "aid": SECRET},
            "client": {"id": "RMV", "type": "WEB", "name": "webapp"},
            "svcReqL": [
                {
                    "meth": "StationBoard",
                    "req": {
                        "stbLoc": {"lid": f"A=1@O=Name@X=8663753@Y=50579000@L={stop_id}@", "type": "S"},
                        "type": "DEP",
                        "date": date,
                        "time": tm,
                        "maxJny": 40,
                    },
                }
            ],
        }
    )


def web_request(stop_id: str, url: str = "https://www.rmv.de/auskunft/gate?rnd=1766") -> BoardRequest:
    return BoardRequest(
        url=url,
        body=web_body(stop_id),
        headers={
            "content-type": "application/json",
            "user-agent": "Mozilla/5.0",
            "origin": "https://www.rmv.de",
            "x-correlation-id": "alt-123",
            "host": "www.rmv.de",
        },
        cookies={"sitzung": "geheim-cookie"},
        response=ECHT,
    )


def browser_deps(stop_id: str) -> list[Any]:
    return direct.board(ECHT, stop_id, TZ)  # dieselbe Tafel wie im Browser (Quelle wird unten gesetzt)


def lid_of(body: bytes) -> str:
    req = json.loads(body)["svcReqL"][0]["req"]
    m = re.search(r"L=(\d+)@", req["stbLoc"]["lid"])
    assert m
    return m[1]


class FakeBrowser:
    """Browser-Collector: misst jede Haltestelle mit der echten Tafel und hebt die Anfrage auf."""

    collected: ClassVar[list[str]] = []
    keep_flags: ClassVar[list[bool]] = []
    give_request: ClassVar[bool] = True
    fail: ClassVar[bool] = False

    def __init__(
        self, cfg: Config, debug_dir: Path | None = None, keep_request: bool = False, **_: Any
    ) -> None:
        self.keep = keep_request
        self.last_request: BoardRequest | None = None
        FakeBrowser.keep_flags.append(keep_request)

    def __enter__(self) -> FakeBrowser:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def collect(self, stop: Stop) -> RunResult:
        FakeBrowser.collected.append(stop.id)
        if FakeBrowser.fail:
            self.last_request = None
            return RunResult(stop.id, NOW, False, None, [], "HTTP 503 beim Laden der Seite")
        deps = [replace(d, source="net") for d in browser_deps(stop.id)]
        self.last_request = web_request(stop.id) if (self.keep and FakeBrowser.give_request) else None
        return RunResult(stop.id, NOW, True, "net", deps, board_stop_ids=(stop.id,))


class Server:
    """Nachgestellte Auskunft für direkte Abfragen."""

    def __init__(self, answer: Any = None) -> None:
        self.calls: list[tuple[str, bytes, dict[str, str]]] = []
        self.answer = answer or (lambda stop_id, n: (200, ECHT))

    def __call__(self, url: str, body: bytes, headers: dict[str, str], timeout: float) -> tuple[int, str]:
        self.calls.append((url, body, headers))
        result: tuple[int, str] = self.answer(lid_of(body), len(self.calls))
        return result

    @property
    def stops(self) -> list[str]:
        return [lid_of(b) for _u, b, _h in self.calls]


@pytest.fixture(autouse=True)
def reset() -> None:
    scheduler.TEMPLATES.clear()
    FakeBrowser.collected = []
    FakeBrowser.keep_flags = []
    FakeBrowser.give_request = True
    FakeBrowser.fail = False


def _cfg(cfg: Config, sample: int = 2, on: bool = True) -> Config:
    return replace(
        cfg,
        stops=STOPS,
        schedule=replace(
            cfg.schedule, direct_query=on, browser_sample=sample, pause_between_stops_s=0, parallel=1
        ),
    )


def _run(cfg: Config, server: Server, stops: tuple[Stop, ...] = STOPS) -> list[RunResult]:
    path = Path(os.environ["RMV_MONITOR_DB"])
    return scheduler.run_cycle(cfg, path, stops=stops, collector_factory=FakeBrowser, sender=server)


def _cycles() -> list[db.Cycle]:
    with db.opened(Path(os.environ["RMV_MONITOR_DB"]), readonly=True) as conn:
        return db.recent_cycles(conn, 100)


# --- Anfrage bauen ---


def test_build_replaces_stop_time_rnd_and_correlation_id() -> None:
    t = direct.template_from(web_request("3011016"), "3011016")
    assert t is not None
    before = json.dumps(t.body)
    url, body, headers = direct.build(t, "3006907", NOW)
    sent = json.loads(body)
    req = sent["svcReqL"][0]["req"]
    assert req["stbLoc"] == {"lid": "A=1@L=3006907@", "type": "S"}  # kein Name/Koordinate der alten
    assert (req["date"], req["time"]) == ("20261223", "101530")
    assert req["type"] == "DEP" and req["maxJny"] == 40
    assert sent["auth"] == {"type": "AID", "aid": SECRET}  # Kennung der Web-App unverändert
    assert {k: sent[k] for k in ("ver", "lang", "client", "id", "formatted")} == {
        k: t.body[k] for k in ("ver", "lang", "client", "id", "formatted")
    }
    assert url.startswith("https://www.rmv.de/auskunft/gate?rnd=") and "rnd=1766" not in url
    assert headers["x-correlation-id"] != "alt-123" and "host" not in headers
    assert "Cookie" not in headers and "cookie" not in {k.lower() for k in headers}
    assert json.dumps(t.body) == before  # Vorlage bleibt unverändert


def test_build_keeps_missing_date_and_time_missing() -> None:
    req = web_request("1")
    body = json.loads(req.body)
    del body["svcReqL"][0]["req"]["date"], body["svcReqL"][0]["req"]["time"]
    t = direct.template_from(replace(req, body=json.dumps(body)), "1")
    assert t is not None
    sent = json.loads(direct.build(t, "2", NOW)[1])["svcReqL"][0]["req"]
    assert "date" not in sent and "time" not in sent


@pytest.mark.parametrize(
    "change",
    [
        {"url": "http://www.rmv.de/auskunft/gate"},
        {"body": "kein JSON"},
        {"body": "[1, 2]"},
        {"body": json.dumps({"svcReqL": [{"meth": "StationBoard", "req": {}}]})},
        {"body": json.dumps({"svcReqL": [{"meth": "LocMatch", "req": {"stbLoc": {}}}]})},
        {
            "body": json.dumps(
                {
                    "svcReqL": [
                        {"meth": "StationBoard", "req": {"stbLoc": {"lid": "A=1@L=1@"}}},
                        {"meth": "StationBoard", "req": {"stbLoc": {"lid": "A=1@L=2@"}}},
                    ]
                }
            )
        },
    ],
)
def test_unusable_templates(change: dict[str, Any]) -> None:
    assert direct.template_from(replace(web_request("1"), **change), "1") is None


def test_template_repr_without_secret() -> None:
    t = direct.template_from(web_request("3011016"), "3011016")
    assert t is not None and SECRET not in repr(t) and SECRET not in str(t)


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        ((403, "<html>"), "HTTP 403"),
        ((200, "kein json"), "keine JSON-Antwort"),
        ((200, '{"err": "AUTH"}'), "keine Tafel (AUTH)"),
        ((200, '{"svcResL": [{"meth": "StationBoard", "err": "H890"}]}'), "StationBoard: H890"),
    ],
)
def test_client_errors(answer: tuple[int, str], message: str) -> None:
    t = direct.template_from(web_request("1"), "1")
    assert t is not None
    client = direct.DirectClient(t, TZ, send=lambda *_a: answer)
    with pytest.raises(direct.DirectError, match=re.escape(message)):
        client.collect(Stop("2", "B"))


def test_client_no_answer_and_empty_board() -> None:
    t = direct.template_from(web_request("1"), "1")
    assert t is not None

    def down(*_a: Any) -> tuple[int, str]:
        raise TimeoutError("timed out\nzweite Zeile")

    with pytest.raises(direct.DirectError, match=r"keine Antwort \(TimeoutError: timed out\)$"):
        direct.DirectClient(t, TZ, send=down).collect(Stop("2", "B"))
    empty = json.loads(ECHT)
    for svc in empty["svcResL"]:
        if svc.get("meth") == "StationBoard":
            svc["res"]["jnyL"] = []
    r = direct.DirectClient(t, TZ, send=lambda *_a: (200, json.dumps(empty))).collect(Stop("2", "B"))
    assert not r.ok and r.error == "keine Abfahrten erkannt" and r.departures == []  # nachts: Tafel leer


def test_client_result_is_direct() -> None:
    t = direct.template_from(web_request("1"), "1")
    assert t is not None
    r = direct.DirectClient(t, TZ, send=lambda *_a: (200, ECHT)).collect(Stop("2", "B"))
    assert r.ok and r.source == "direct" and r.departures and {d.source for d in r.departures} == {"direct"}
    assert {d.stop_id for d in r.departures} == {"2"} and r.board_stop_ids == ("2",)


def test_default_sender_never_reaches_network_in_tests() -> None:
    t = direct.template_from(web_request("1"), "1")
    assert t is not None
    with pytest.raises(direct.DirectError, match="Tests: keine Verbindung"):
        direct.DirectClient(t, TZ).collect(Stop("2", "B"))


# --- Stichprobe ---


def test_sample_rotates_over_all_stops() -> None:
    seen: set[str] = set()
    for k in range(4):
        s = scheduler.browser_sample(STOPS, 2, NOW + timedelta(minutes=20 * k), 20)
        assert len(s) == 2
        seen |= s
    assert seen == {s.id for s in STOPS}  # 8 Haltestellen, je 2: nach 4 Runden jede einmal
    assert scheduler.browser_sample(STOPS, 2, NOW, 20) == scheduler.browser_sample(STOPS, 2, NOW, 20)
    assert scheduler.browser_sample(STOPS[:3], 5, NOW, 20) == {s.id for s in STOPS[:3]}
    assert scheduler.browser_sample((Stop("", "neu"),), 5, NOW, 20) == set()


# --- Messrunde ---


def test_mixed_round(cfg: Config, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    server = Server()
    new = Stop("", "Neue Haltestelle")
    res = _run(_cfg(cfg), server, (*STOPS, new))
    assert len(res) == 9 and all(r.ok for r in res)
    browser = [i for i in FakeBrowser.collected if i]
    assert len(browser) == 2 and "" in FakeBrowser.collected  # Stichprobe + neue Haltestelle im Browser
    assert FakeBrowser.keep_flags == [True]  # eine Browserrunde, mit Vorlage
    direct_ids = [r.stop_id for r in res if r.source == "direct"]
    assert sorted(direct_ids) == sorted(s.id for s in STOPS if s.id not in browser)
    # Prüfung der Vorlage an der Stichprobe (2) + übrige direkt (6)
    assert server.stops == browser + [s.id for s in STOPS if s.id not in browser]
    assert [r.stop_id for r in res] == [s.id for s in STOPS] + [""]  # Reihenfolge wie Auftrag
    (c,) = _cycles()
    assert (c.mode, c.sample_n, c.sample_ok, c.direct_n, c.direct_ok, c.browser_n, c.note) == (
        "mixed",
        2,
        2,
        6,
        6,
        3,
        None,
    )
    assert "2 im Browser (Stichprobe), 6/6 direkt" in caplog.text
    assert SECRET not in caplog.text and "geheim-cookie" not in caplog.text
    with db.opened(Path(os.environ["RMV_MONITOR_DB"]), readonly=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM runs WHERE source = 'direct'").fetchone()[0] == 6
        assert conn.execute("SELECT COUNT(DISTINCT source) FROM departures").fetchone()[0] == 2
    raw = Path(os.environ["RMV_MONITOR_DB"]).read_bytes()
    for wal in Path(os.environ["RMV_MONITOR_DB"]).parent.glob("*.sqlite-wal"):
        raw += wal.read_bytes()
    assert SECRET.encode() not in raw  # Kennung nie gespeichert


def test_rejected_check_falls_back_to_browser(cfg: Config, caplog: pytest.LogCaptureFixture) -> None:
    server = Server(lambda _sid, _n: (403, "Forbidden"))
    res = _run(_cfg(cfg), server)
    assert all(r.ok and r.source == "net" for r in res)
    assert len(server.calls) == 1  # erste Prüfung scheitert -> keine weiteren direkten Abfragen
    assert sorted(FakeBrowser.collected) == sorted(s.id for s in STOPS)
    (c,) = _cycles()
    assert c.mode == "fallback" and c.direct_n == 0 and c.browser_n == 8
    assert c.note is not None and "Prüfung der Vorlage" in c.note and "HTTP 403" in c.note
    assert "Direktabfrage nicht möglich, 6 Haltestellen im Browser" in caplog.text
    assert scheduler.TEMPLATES.get(NOW) is None  # ungeprüft nicht gemerkt


def test_different_board_falls_back(cfg: Config) -> None:
    def without_rt(_sid: str, _n: int) -> tuple[int, str]:
        data = json.loads(ECHT)
        for svc in data["svcResL"]:
            for j in (svc.get("res") or {}).get("jnyL") or []:
                j["stbStop"].pop("dTimeR", None)
        return 200, json.dumps(data)

    _run(_cfg(cfg), Server(without_rt))
    (c,) = _cycles()
    assert c.mode == "fallback" and c.note is not None and "Tafel weicht ab" in c.note


def test_single_failure_is_measured_again_in_browser(cfg: Config) -> None:
    server = Server(lambda _sid, n: (500, "") if n == 4 else (200, ECHT))
    res = _run(_cfg(cfg), server)
    assert all(r.ok for r in res)
    (c,) = _cycles()
    assert c.mode == "mixed" and (c.direct_n, c.direct_ok, c.browser_n) == (6, 5, 3)
    assert sum(r.source == "direct" for r in res) == 5


def test_three_failures_in_a_row_stop_direct(cfg: Config) -> None:
    server = Server(lambda _sid, n: (200, ECHT) if n <= 3 else (200, '{"err": "AUTH"}'))
    res = _run(_cfg(cfg), server)
    assert all(r.ok for r in res)
    (c,) = _cycles()
    assert c.mode == "fallback" and (c.direct_n, c.direct_ok) == (4, 1)
    assert (
        c.note is not None
        and c.note.startswith("3 direkte Abfragen in Folge ohne Tafel")
        and "AUTH" in c.note
    )
    assert len(server.calls) == 2 + 4  # danach keine direkte Abfrage mehr in dieser Runde
    assert sum(r.source == "direct" for r in res) == 1 and c.browser_n == 2 + 5


def test_no_template_then_cached_template(cfg: Config, caplog: pytest.LogCaptureFixture) -> None:
    FakeBrowser.give_request = False
    server = Server()
    _run(_cfg(cfg), server)
    assert server.calls == []
    c = _cycles()[-1]
    assert c.mode == "fallback" and c.note == "keine Vorlage: Stichprobe im Browser ohne Datenabruf"
    # Runde mit Vorlage, danach zeigt die Web-App nichts mehr: geprüfte Vorlage von früher gilt weiter
    FakeBrowser.give_request = True
    _run(_cfg(cfg), server)
    assert _cycles()[-1].mode == "mixed"
    FakeBrowser.fail = True
    n = len(server.calls)
    res = _run(_cfg(cfg), server)
    c = _cycles()[-1]
    assert c.mode == "mixed" and c.sample_ok == 0 and c.direct_ok == 6
    assert len(server.calls) - n == 6 and sum(r.ok for r in res) == 6
    assert "nutze die geprüfte Vorlage von früher" in caplog.text


def test_cached_template_expires() -> None:
    t = direct.template_from(web_request("1"), "1")
    assert t is not None
    scheduler.TEMPLATES.put(t, NOW)
    assert scheduler.TEMPLATES.get(NOW + timedelta(hours=23)) is t
    assert scheduler.TEMPLATES.get(NOW + timedelta(hours=24, seconds=1)) is None


def test_direct_query_off_measures_everything_in_browser(cfg: Config) -> None:
    server = Server()
    res = _run(_cfg(cfg, on=False), server)
    assert server.calls == [] and all(r.source == "net" for r in res)
    assert FakeBrowser.keep_flags == [False]  # keine Anfrage aufgehoben
    (c,) = _cycles()
    assert c.mode == "browser" and c.browser_n == 8 and c.sample_n == 0


def test_all_stops_in_sample_needs_no_template(cfg: Config) -> None:
    FakeBrowser.give_request = False
    server = Server()
    _run(_cfg(cfg, sample=20), server)
    (c,) = _cycles()
    assert c.mode == "mixed" and c.note is None and server.calls == [] and c.sample_n == 8


# --- Alarme ---


def _save_cycles(conn: sqlite3.Connection, cycles: list[db.Cycle]) -> None:
    for c in cycles:
        db.save_cycle(conn, c)


def _kinds(conn: sqlite3.Connection, cfg: Config) -> dict[str, alerts.Finding]:
    return {f.kind: f for f in alerts.evaluate(conn, cfg, NOW) if f.kind in ("direct", "webapp")}


def test_alarm_direct_after_n_fallback_rounds(conn: sqlite3.Connection, cfg: Config) -> None:
    n = cfg.alerts.collector_failed_runs
    fb = [
        db.Cycle(NOW - timedelta(minutes=20 * k), "fallback", 2, 2, 1, 0, 8, note="HTTP 403")
        for k in range(n)
    ]
    _save_cycles(conn, fb[1:])
    assert "direct" not in _kinds(conn, cfg)  # eine Runde zu wenig
    _save_cycles(conn, fb[:1])
    f = _kinds(conn, cfg)["direct"]
    assert f.key == "direct" and "zuletzt: HTTP 403" in f.detail and f"{n} Messrunden" in f.detail
    db.save_cycle(conn, db.Cycle(NOW + timedelta(minutes=1), "mixed", 2, 2, 6, 6, 2))
    assert "direct" not in _kinds(conn, cfg)  # wieder direkt -> vorbei


def test_alarm_webapp(conn: sqlite3.Connection, cfg: Config) -> None:
    n = cfg.alerts.collector_failed_runs
    _save_cycles(
        conn, [db.Cycle(NOW - timedelta(minutes=20 * k), "mixed", 5, 0, 77, 77, 5) for k in range(n)]
    )
    f = _kinds(conn, cfg)["webapp"]
    assert "keine Tafel" in f.detail and f"direkt kamen {77 * n} Tafeln" in f.detail
    db.save_cycle(conn, db.Cycle(NOW + timedelta(minutes=1), "mixed", 5, 1, 77, 77, 5))
    assert "webapp" not in _kinds(conn, cfg)


def test_no_mixed_alarms_in_browser_mode(conn: sqlite3.Connection, cfg: Config) -> None:
    _save_cycles(conn, [db.Cycle(NOW - timedelta(minutes=20 * k), "browser", browser_n=8) for k in range(10)])
    assert _kinds(conn, cfg) == {}


def test_direct_runs_are_not_implausible(conn: sqlite3.Connection, cfg: Config) -> None:
    stop = cfg.stops[0]
    for k in range(cfg.alerts.implausible_runs + 2):
        ts = NOW - timedelta(minutes=10 * k)
        db.save_run(conn, RunResult(stop.id, ts, True, "direct", browser_deps(stop.id)))
    found = [f for f in alerts.evaluate(conn, cfg, NOW) if f.kind == "implausible"]
    assert not any("Ersatzweg" in f.detail for f in found)


def test_new_kinds_have_labels_and_cards() -> None:
    from rmv_monitor import alarm_page

    cards = {c.kind for g in alarm_page.GROUPS for c in g.cards}
    for kind in ("direct", "webapp"):
        assert kind in config.ALERT_KINDS and kind in config.DEFAULT_MAIL_KINDS
        assert kind in alerts.KIND_LABELS and kind in alerts.OK_TEXTS and kind in cards


# --- Datenbank, Einstellungen, Kennzahlen, Dashboard ---


def test_cycles_table_migration_and_cleanup(conn: sqlite3.Connection) -> None:
    assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION == 15
    db.save_cycle(conn, db.Cycle(NOW - timedelta(days=31), "mixed"))
    db.save_cycle(conn, db.Cycle(NOW, "fallback", note="Grund mit ' \" % _ ; Ä"))
    got = db.recent_cycles(conn, 10)
    assert [c.mode for c in got] == ["fallback"] and got[0].note == "Grund mit ' \" % _ ; Ä"
    with pytest.raises(ValueError, match="unbekannte Art"):
        db.save_cycle(conn, db.Cycle(NOW, "irgendwas"))


def test_recent_cycles_without_table(tmp_path: Path) -> None:
    c = sqlite3.connect(tmp_path / "alt.sqlite")
    c.row_factory = sqlite3.Row
    assert db.recent_cycles(c, 3) == []


@pytest.mark.parametrize(
    ("raw", "error"),
    [
        ({"direct_query": "ja"}, "direct_query muss true oder false"),
        ({"direct_query": 1}, "direct_query muss true oder false"),
        ({"browser_sample": 0}, "browser_sample"),
        ({"browser_sample": 21}, "browser_sample"),
        ({"browser_sample": True}, "browser_sample"),
    ],
)
def test_config_validation(raw: dict[str, Any], error: str) -> None:
    with pytest.raises(config.ConfigError, match=error):
        config.parse_config({"schedule": raw})


def test_config_defaults() -> None:
    s = config.parse_config({}).schedule
    assert s.direct_query is True and s.browser_sample == 5


def test_settings(conn: sqlite3.Connection, cfg: Config) -> None:
    assert settings.parse_value("schedule.direct_query", False) is False
    for bad in (0, "aus", None):
        with pytest.raises(settings.SettingError, match="an oder aus"):
            settings.parse_value("schedule.direct_query", bad)
    with pytest.raises(settings.SettingError):
        settings.parse_value("schedule.browser_sample", 21)
    assert settings.describe("schedule.direct_query", True) == "an"
    settings.set_value(conn, "schedule.direct_query", False, NOW)
    settings.set_value(conn, "schedule.browser_sample", 3, NOW)
    eff = settings.apply(conn, cfg)
    assert eff.schedule.direct_query is False and eff.schedule.browser_sample == 3
    assert settings.history(conn)[1].new == "aus"


def test_cycle_estimate_mixed(conn: sqlite3.Connection) -> None:
    ids = [s.id for s in STOPS]
    for k, sid in enumerate(ids):
        browser = k < 2
        db.save_run(
            conn,
            RunResult(
                sid, NOW, True, "net" if browser else "direct", [], duration_s=18.0 if browser else 0.25
            ),
        )
    est = metrics.cycle_estimate_s(conn, ids, 2.0, NOW - timedelta(hours=1), parallel=2)
    # Browser: (18 + 18 + 0 Pausen) / 2 Stränge = 18; direkt: 6 × (0,25 + 2) = 13,5
    assert est == pytest.approx(31.5)
    load = metrics.cycle_load(conn, ids, 2.0, 20, 0.8, NOW - timedelta(hours=1), parallel=2)
    assert load is not None and load.mixed and load.avg_stop_s == 0.25
    assert load.free_stops == int((0.8 * 1200 - 31.5) // 2.25)  # weitere kommen direkt dazu, nacheinander


def test_cycle_estimate_browser_unchanged(conn: sqlite3.Connection) -> None:
    ids = [s.id for s in STOPS[:4]]
    for sid in ids:
        db.save_run(conn, RunResult(sid, NOW, True, "net", [], duration_s=10.0))
    assert metrics.cycle_estimate_s(conn, ids, 2.0, NOW - timedelta(hours=1), parallel=2) == (40 + 4) / 2
    load = metrics.cycle_load(conn, ids, 2.0, 20, 0.8, NOW - timedelta(hours=1), parallel=2)
    assert load is not None and not load.mixed


def test_cycle_card_mode_text() -> None:
    assert dashboard.cycle_mode_text(None) == ""
    assert dashboard.cycle_mode_text(db.Cycle(NOW, "browser")) == ""
    assert (
        dashboard.cycle_mode_text(db.Cycle(NOW, "mixed", 5, 5, 77, 76, 5))
        == "Mischbetrieb: 5 im Browser, 76 direkt"
    )
    text = dashboard.cycle_mode_text(db.Cycle(NOW, "fallback", browser_n=82, note="<b>HTTP 403</b> & co"))
    assert "Rückfall: alle 82 im Browser" in text and "&lt;b&gt;HTTP 403&lt;/b&gt; &amp; co" in text


def test_mixed_round_with_real_browser(cfg: Config, caplog: pytest.LogCaptureFixture) -> None:
    """Echtes Chromium mit nachgestellter Auskunft: Anfrage der Seite wird Vorlage, übrige direkt."""
    import functools

    from rmv_monitor.collector import Collector
    from tests.test_collector_browser import SEARCH_HTML, _hook

    caplog.set_level(logging.INFO)
    body = (DATA_DIR / "stationboard.json").read_text(encoding="utf-8")
    fast = replace(
        cfg,
        collector=replace(cfg.collector, settle_s=0.2, page_timeout_s=8, consent_wait_s=3, direct_wait_s=1),
        schedule=replace(
            cfg.schedule, direct_query=True, browser_sample=1, pause_between_stops_s=0, parallel=1
        ),
    )
    stops = (
        Stop("936433", "Gießen Bahnhof"),
        Stop("936434", "Gießen Bahnhof"),
        Stop("936435", "Gießen Bahnhof"),
    )
    clock = lambda: datetime(2026, 12, 16, 10, 20, tzinfo=TZ)  # noqa: E731
    factory = functools.partial(Collector, context_hook=_hook(200, body, html=SEARCH_HTML), clock=clock)
    server = Server(lambda _sid, _n: (200, body))
    try:
        res = scheduler.run_cycle(
            fast, Path(os.environ["RMV_MONITOR_DB"]), stops=stops, collector_factory=factory, sender=server
        )
    except Exception as exc:  # pragma: no cover - nur ohne Browser
        if "Executable doesn't exist" in str(exc):
            pytest.skip("Chromium für Playwright nicht installiert")
        raise
    assert all(r.ok for r in res), [r.error for r in res]
    assert sorted(r.source or "" for r in res) == ["direct", "direct", "net"]
    (c,) = _cycles()
    assert (c.mode, c.sample_n, c.direct_ok) == ("mixed", 1, 2), c.note
    url, sent, headers = server.calls[-1]
    assert url.startswith("https://www.rmv.de/auskunft/gate?rnd=")
    assert json.loads(sent)["svcReqL"][0]["meth"] == "StationBoard"
    assert headers.get("content-type", "").startswith("text/plain")  # wie fetch() der Seite
