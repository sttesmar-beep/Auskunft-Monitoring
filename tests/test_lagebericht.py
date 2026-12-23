"""Täglicher Lagebericht: Inhalt, Betreff und Befehl `rmv-monitor lagebericht`."""

import json
import os
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from rmv_monitor import alerts, cli, db, report
from rmv_monitor.config import Config, Stop
from rmv_monitor.db import RunResult
from tests.helpers import TZ, dep

NOW = datetime(2026, 12, 16, 6, 30, tzinfo=TZ)


def save(conn: sqlite3.Connection, stop_id: str, ts: datetime, rt: bool, ok: bool = True) -> None:
    deps = [
        dep(
            ts + timedelta(minutes=5 + i),
            stop_id=stop_id,
            trip=f"{stop_id}-{ts:%d%H%M}-{i}",
            rt_delay=0 if rt else None,
        )
        for i in range(2)
    ]
    db.save_run(
        conn, RunResult(stop_id, ts, ok, "net" if ok else None, deps if ok else [], None if ok else "Timeout")
    )


def two(cfg: Config) -> Config:
    return replace(cfg, stops=(Stop("1", "Gießen 'Bf' 50%_;"), Stop("2", "Wetzlar")))


def test_all_fine(conn: sqlite3.Connection, cfg: Config) -> None:
    cfg = two(cfg)
    for i in range(6):
        save(conn, "1", NOW - timedelta(minutes=10 * i), rt=True)
        save(conn, "2", NOW - timedelta(minutes=10 * i), rt=True)
    subject, body = report.build_report(conn, cfg, 2, NOW, problems=[], notes=["Sicherung: 16.12. 02:40"])
    assert subject == "[RMV-Monitor] Lagebericht 16.12.: alles in Ordnung"
    assert "Messungen (24 h): 12, davon 0 fehlgeschlagen" in body
    assert "Letzte Messung: 16.12. 06:30" in body
    assert "Echtzeitquote (24 h): 100 %" in body
    assert "🟢 Echtzeit – Gießen 'Bf' 50%_;: 6 Messungen, 0 fehlgeschlagen, 6 mit Prognose" in body
    assert "Aktive Alarme: keine" in body
    assert "Sicherung: 16.12. 02:40" in body
    assert "Zu prüfen" not in body


def test_problems_are_listed_first(conn: sqlite3.Connection, cfg: Config) -> None:
    cfg = two(cfg)
    save(conn, "1", NOW - timedelta(minutes=10), rt=False)
    save(conn, "2", NOW - timedelta(minutes=10), rt=True, ok=False)
    alerts.update_state(
        conn, [alerts.Finding("no_rt_stop:1", "no_rt_stop", "Gießen (1)", "keine Prognose")], NOW, 24
    )
    subject, body = report.build_report(conn, cfg, 2, NOW, problems=["Speicher: nur 5 % frei"], notes=[])
    assert subject == "[RMV-Monitor] Lagebericht 16.12.: 3 Punkte prüfen"
    head = body.split("\n\n")[1]
    assert head.startswith("Zu prüfen:")
    assert "Speicher: nur 5 % frei" in head
    assert "Alarm [Keine Echtzeit an Haltestelle] Gießen (1)" in head
    assert "1 von 2 Messungen fehlgeschlagen" in head
    assert "🔴 keine Echtzeit – Gießen 'Bf' 50%_;" in body
    assert "⚪ Messung gestört – Wetzlar" in body


def test_no_measurement_is_a_problem(conn: sqlite3.Connection, cfg: Config) -> None:
    subject, body = report.build_report(conn, cfg, 1, NOW, problems=[], notes=[])
    assert "prüfen" in subject
    assert "keine Messung in den letzten 24 Stunden" in body
    assert "Letzte Messung: –" in body


def test_no_measurement_outside_operating_days_is_fine(conn: sqlite3.Connection, cfg: Config) -> None:
    cfg = two(cfg)
    cfg = replace(cfg, schedule=replace(cfg.schedule, weekdays=(5,)))  # nur freitags, NOW ist Mittwoch
    _subject, body = report.build_report(conn, cfg, 2, NOW, problems=[], notes=[])
    assert "keine Messung in den letzten 24 Stunden" not in body


def test_coverage_warning() -> None:
    assert report.coverage_warning(2) is None
    one = report.coverage_warning(1)
    assert one is not None and "mindestens 2" in one
    none = report.coverage_warning(0)
    assert none is not None and "Keine aktive Haltestelle" in none


def test_single_stop_is_a_problem(conn: sqlite3.Connection, cfg: Config) -> None:
    save(conn, cfg.stops[0].id, NOW, rt=True)
    _subject, body = report.build_report(conn, cfg, 1, NOW, problems=[], notes=[])
    assert "mindestens 2" in body.split("\n\n")[1]


def test_dom_source_counted(conn: sqlite3.Connection, cfg: Config) -> None:
    db.save_run(conn, RunResult(cfg.stops[0].id, NOW, True, "dom", [dep(NOW + timedelta(minutes=3))]))
    _subject, body = report.build_report(conn, cfg, 2, NOW, problems=[], notes=[])
    assert "Datenquelle: 0 × Datenabruf im Browser, 0 × direkt, 1 × Ersatzweg (Seite)" in body
    db.save_run(conn, RunResult(cfg.stops[0].id, NOW, True, "direct", [dep(NOW + timedelta(minutes=4))]))
    _subject, body = report.build_report(conn, cfg, 2, NOW, problems=[], notes=[])
    assert "Datenquelle: 0 × Datenabruf im Browser, 1 × direkt, 1 × Ersatzweg (Seite)" in body


def test_cli_lagebericht_json(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    path = Path(os.environ["RMV_MONITOR_DB"])
    with db.opened(path) as conn:
        save(conn, "3011016", datetime.now(TZ) - timedelta(minutes=5), rt=True)
    before = path.read_bytes()
    assert (
        cli.main(["lagebericht", "--json", "--problem", "Platte 'voll' 95%", "--hinweis", "Sicherung ok"])
        == 0
    )
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["subject"].startswith("[RMV-Monitor] Lagebericht ")
    assert "Platte 'voll' 95%" in out["body"] and "Sicherung ok" in out["body"]
    assert path.read_bytes() == before  # nur lesend


def test_cli_lagebericht_without_database(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["lagebericht", "--json"]) == 0
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert "Datenbank fehlt" in out["body"]
    assert not Path(os.environ["RMV_MONITOR_DB"]).exists()


def test_cli_lagebericht_text(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["lagebericht"]) == 0
    assert capsys.readouterr().out.startswith("[RMV-Monitor] Lagebericht ")
