"""Teams als zweiter Meldeweg: Karte (Adaptive Card, Workflows-Webhook) und Alarmversand über beide Kanäle."""

import json
import sqlite3
import urllib.request
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

import pytest

from rmv_monitor import alerts, cli, config, db, teams
from rmv_monitor.config import Config
from tests.helpers import TZ

T0 = datetime(2026, 12, 16, 10, 0, tzinfo=TZ)
URL = "https://example.webhook.office.com/workflows/abc?sig=geheim"


class FakeOpener:
    def __init__(self, status: int = 202, fail: Exception | None = None) -> None:
        self.requests: list[urllib.request.Request] = []
        self.status = status
        self.fail = fail

    def __call__(self, req: urllib.request.Request, timeout: float) -> Any:
        self.requests.append(req)
        if self.fail:
            raise self.fail
        status = self.status

        class Resp:
            def __enter__(self) -> "Resp":
                return self

            def __exit__(self, *_a: object) -> None:
                pass

            def getcode(self) -> int:
                return status

        return Resp()

    def payload(self, i: int = -1) -> Any:
        data = self.requests[i].data
        assert isinstance(data, bytes)
        return json.loads(data.decode("utf-8"))


def texts(payload: Any) -> list[str]:
    card = payload["attachments"][0]["content"]
    return [b["text"] for b in card["body"]]


def test_card_format() -> None:
    opener = FakeOpener()
    teams.send_teams(
        URL, "[RMV-Monitor] ALARM: Ö 50%_;", "Zeile 1\n\n  - 'zwei' \"drei\"\nEnde", opener=opener
    )
    req = opener.requests[0]
    assert req.full_url == URL and req.get_method() == "POST"
    assert req.get_header("Content-type") == "application/json"
    p = opener.payload()
    assert p["type"] == "message"
    att = p["attachments"][0]
    assert att["contentType"] == "application/vnd.microsoft.card.adaptive"
    assert att["content"]["type"] == "AdaptiveCard"
    body = att["content"]["body"]
    assert body[0]["weight"] == "Bolder" and body[0]["text"] == "[RMV-Monitor] ALARM: Ö 50%_;"
    assert texts(p) == ["[RMV-Monitor] ALARM: Ö 50%_;", "Zeile 1", "  - 'zwei' \"drei\"", "Ende"]
    assert all(b["wrap"] for b in body)


def test_long_text_is_cut() -> None:
    opener = FakeOpener()
    teams.send_teams(URL, "T", "\n".join(f"Zeile {i}" for i in range(500)), opener=opener)
    t = texts(opener.payload())
    assert len(t) <= teams.MAX_LINES + 2
    assert "gekürzt" in t[-1]


def test_only_https() -> None:
    with pytest.raises(ValueError, match="https"):
        teams.send_teams("http://example.org/hook", "T", "x", opener=FakeOpener())


def test_http_error_is_raised() -> None:
    with pytest.raises(OSError):
        teams.send_teams(URL, "T", "x", opener=FakeOpener(fail=OSError("400 Bad Request")))
    with pytest.raises(OSError, match="500"):
        teams.send_teams(URL, "T", "x", opener=FakeOpener(status=500))


def test_url_from_env(caplog: pytest.LogCaptureFixture) -> None:
    assert config.teams_url({"TEAMS_WEBHOOK_URL": f"  {URL} "}) == URL
    assert config.teams_url({}) == ""
    assert config.teams_url({"TEAMS_WEBHOOK_URL": "http://unsicher.example/x"}) == ""
    assert "https" in caplog.text
    assert "sig=geheim" not in caplog.text  # Adresse ist ein Geheimnis: nie ins Protokoll


class Box:
    def __init__(self) -> None:
        self.items: list[tuple[str, str]] = []
        self.fail = False

    def __call__(self, subject: str, body: str) -> None:
        if self.fail:
            raise OSError("Kanal gestört")
        self.items.append((subject, body))

    def subjects(self) -> list[str]:
        return [s for s, _b in self.items]


def run(conn: sqlite3.Connection, cfg: Config, minutes: int, mail: Box | None, team: Box | None) -> None:
    alerts.run_alerts(conn, cfg, T0 + timedelta(minutes=minutes), mail, teams=team)


@pytest.fixture
def found(monkeypatch: pytest.MonkeyPatch) -> list[alerts.Finding]:
    items = [alerts.Finding("collector:1", "collector", "Halt 'Ä'", "Timeout")]
    monkeypatch.setattr(alerts, "evaluate", lambda *_a: items)
    return items


def test_alarm_and_ok_on_both_channels(
    conn: sqlite3.Connection, cfg: Config, found: list[alerts.Finding]
) -> None:
    mail, team = Box(), Box()
    run(conn, cfg, 0, mail, team)
    run(conn, cfg, 10, mail, team)
    assert mail.subjects() == team.subjects() == ["[RMV-Monitor] ALARM: Erfassung gestört – Halt 'Ä'"]
    found.clear()
    run(conn, cfg, 20, mail, team)
    assert mail.subjects()[-1] == team.subjects()[-1] == "[RMV-Monitor] OK: Erfassung läuft wieder – Halt 'Ä'"


def test_teams_kinds_separate(conn: sqlite3.Connection, cfg: Config, found: list[alerts.Finding]) -> None:
    """Nur nach Teams: OK-Meldung auch nur dort (nicht per Mail, die den Alarm nie hatte)."""
    found[:] = [alerts.Finding("outage:operator:X", "outage", "Betreiber X", "d")]
    cfg = replace(cfg, alerts=replace(cfg.alerts, teams_kinds=("outage",)))
    mail, team = Box(), Box()
    run(conn, cfg, 0, mail, team)
    assert mail.items == [] and team.subjects() == [
        "[RMV-Monitor] ALARM: Ausfall Echtzeit Betreiber – Betreiber X"
    ]
    found.clear()
    run(conn, cfg, 10, mail, team)
    assert mail.items == []
    assert team.subjects()[-1] == "[RMV-Monitor] OK: Echtzeit wieder da – Betreiber X"


def test_one_channel_down_other_still_gets_it(
    conn: sqlite3.Connection, cfg: Config, found: list[alerts.Finding], caplog: pytest.LogCaptureFixture
) -> None:
    mail, team = Box(), Box()
    team.fail = True
    run(conn, cfg, 0, mail, team)
    assert len(mail.items) == 1
    assert "Teams" in caplog.text
    team.fail = False
    run(conn, cfg, 10, mail, team)
    assert len(mail.items) == 1 and team.items == []  # keine Mailflut, weil Teams gestört war
    found.clear()
    run(conn, cfg, 20, mail, team)
    assert mail.subjects()[-1].startswith("[RMV-Monitor] OK:")
    assert team.items == []  # Alarm kam dort nie an -> auch kein OK


def test_both_channels_down_retry(conn: sqlite3.Connection, cfg: Config, found: list[alerts.Finding]) -> None:
    mail, team = Box(), Box()
    mail.fail = team.fail = True
    run(conn, cfg, 0, mail, team)
    mail.fail = team.fail = False
    run(conn, cfg, 10, mail, team)
    assert len(mail.items) == len(team.items) == 1


def test_teams_only_without_mail(conn: sqlite3.Connection, cfg: Config, found: list[alerts.Finding]) -> None:
    team = Box()
    run(conn, cfg, 0, None, team)
    run(conn, cfg, 10, None, team)
    assert len(team.items) == 1


def test_old_alarm_without_channel_info_gets_ok_by_mail(
    conn: sqlite3.Connection, cfg: Config, found: list[alerts.Finding]
) -> None:
    """Vor dem Update gemeldete Alarme (ohne Kanal-Angabe) wurden gemailt: OK per Mail."""
    ts = db.to_db_ts(T0)
    with conn:
        conn.execute(
            "INSERT INTO alerts (key, kind, subject, detail, first_ts, last_seen_ts, last_sent_ts) "
            "VALUES ('collector:1', 'collector', 'Halt', 'd', ?, ?, ?)",
            (ts, ts, ts),
        )
    found.clear()
    mail, team = Box(), Box()
    run(conn, cfg, 10, mail, team)
    assert len(mail.items) == 1 and team.items == []


def test_reminder_goes_where_kinds_say(
    conn: sqlite3.Connection, cfg: Config, found: list[alerts.Finding]
) -> None:
    mail, team = Box(), Box()
    run(conn, cfg, 0, mail, None)  # Teams noch nicht eingerichtet
    run(conn, cfg, 60 * 24, mail, team)  # Erinnerung, Teams inzwischen eingerichtet
    assert mail.subjects()[-1].startswith("[RMV-Monitor] ALARM (weiterhin)")
    assert team.subjects() == ["[RMV-Monitor] ALARM (weiterhin): Erfassung gestört – Halt 'Ä'"]
    found.clear()
    run(conn, cfg, 60 * 25, mail, team)
    assert team.subjects()[-1].startswith("[RMV-Monitor] OK:")


def test_cli_notify_also_to_teams(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[str, str, str]] = []
    monkeypatch.setenv("TEAMS_WEBHOOK_URL", URL)
    monkeypatch.setattr(teams, "send_teams", lambda url, s, b, **_k: sent.append((url, s, b)))
    assert cli.main(["notify", "Sicherung fehlgeschlagen", "Text 50%"]) == 0
    assert sent == [(URL, "[RMV-Monitor] Sicherung fehlgeschlagen", "Text 50%")]


def test_cli_test_teams(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[str] = []
    assert cli.main(["test-teams"]) == 1  # nicht eingerichtet
    monkeypatch.setenv("TEAMS_WEBHOOK_URL", URL)
    monkeypatch.setattr(teams, "send_teams", lambda url, s, b, **_k: sent.append(s))
    assert cli.main(["test-teams"]) == 0
    assert sent == ["[RMV-Monitor] Testnachricht"]


def test_error_text_hides_url() -> None:
    with pytest.raises(OSError) as info:
        teams.send_teams(URL, "T", "x", opener=FakeOpener(fail=ValueError(f"kaputt: {URL}")))
    assert "sig=geheim" not in str(info.value) and "(Webhook-Adresse)" in str(info.value)
    assert info.value.__cause__ is None and info.value.__suppress_context__


def _http_error(body: bytes, code: int = 400) -> Exception:
    import io
    import urllib.error

    return urllib.error.HTTPError(URL, code, "Bad Request", {}, io.BytesIO(body))  # type: ignore[arg-type]


def test_error_shows_microsoft_reason() -> None:
    """Workflows begründet Ablehnungen im Antworttext (z. B. Workflow gelöscht) – das muss in die Meldung."""
    body = json.dumps(
        {
            "error": {
                "code": "WorkflowTriggerIsNotEnabled",
                "message": f"Workflow 'x' trigger 'manual' with state 'Deleted' ({URL}) sig=abc123",
            }
        }
    ).encode()
    with pytest.raises(OSError) as info:
        teams.send_teams(URL, "T", "x", opener=FakeOpener(fail=_http_error(body)))
    text = str(info.value)
    assert "400" in text and "WorkflowTriggerIsNotEnabled" in text and "Deleted" in text
    assert "sig=geheim" not in text and "abc123" not in text and "\n" not in text


def test_error_reason_odd_bodies() -> None:
    """Gegenproben: kein JSON, leer, riesig, kaputtes UTF-8 – Meldung bleibt kurz und einzeilig."""
    for body in (b"", b"<html>\n Fehler \xff</html>", b"x" * 100_000, b'{"error": "nur Text"}'):
        with pytest.raises(OSError) as info:
            teams.send_teams(URL, "T", "x", opener=FakeOpener(fail=_http_error(body)))
        text = str(info.value)
        assert "400" in text and "\n" not in text and len(text) < 400
