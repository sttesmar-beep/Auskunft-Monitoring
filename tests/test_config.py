from datetime import time
from pathlib import Path

import pytest

from rmv_monitor.config import ConfigError, load_config, mail_config, parse_config


def test_example_config_loads() -> None:
    cfg = load_config()
    assert [(s.id, s.name) for s in cfg.stops] == [("3011016", "Gießen Bahnhof")]
    assert cfg.schedule.interval_min == 10 and cfg.schedule.start == time(5, 0)
    assert cfg.metrics.horizon_min == 30


def test_multiple_stops() -> None:
    cfg = parse_config({"stops": [{"id": "1000", "name": "A"}, {"id": "2000"}]})
    assert [(s.id, s.name) for s in cfg.stops] == [("1000", "A"), ("2000", "2000")]
    assert cfg.stop_name("2000") == "2000" and cfg.stop_name("9") == "9"


@pytest.mark.parametrize(
    "raw",
    [
        {"stops": [{"id": "12a"}]},
        {"stops": [{"id": "1' OR 1=1"}]},
        {"stops": [{"id": "1000"}, {"id": "1000"}]},
        {"stops": [{"id": "1000"}], "schedule": {"start": "25:00"}},
        {"stops": [{"id": "1000"}], "schedule": {"interval_min": 0}},
        {"stops": [{"id": "1000"}], "schedule": {"weekdays": [0]}},
        {"stops": [{"id": "1000"}], "schedule": {"tippfehler": 1}},
        {"stops": [{"id": "1000"}], "alerts": {"low_quote_threshold": 85}},
        {"stops": [{"id": "1000"}], "collector": {"board_url": "http://www.rmv.de/{stop_id}"}},
        {"stops": [{"id": "1000"}], "timezone": "Mond/Krater"},
    ],
)
def test_invalid_config(raw: dict[str, object]) -> None:
    with pytest.raises(ConfigError):
        parse_config(raw)


def test_missing_and_broken_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="fehlt"):
        load_config(tmp_path / "gibtsnicht.toml")
    bad = tmp_path / "kaputt.toml"
    bad.write_text("stops = [", encoding="utf-8")
    with pytest.raises(ConfigError, match="TOML"):
        load_config(bad)


def test_mail_config() -> None:
    assert not mail_config({}).configured
    m = mail_config(
        {"SMTP_HOST": "smtp.example", "MAIL_FROM": "a@x", "MAIL_TO": "b@x, c@x,", "SMTP_PORT": "465"}
    )
    assert m.configured and m.recipients == ("b@x", "c@x") and m.port == 465 and m.starttls


def test_stops_in_file_optional() -> None:
    """Haltestellen dürfen auch nur im Dashboard (Datenbank) stehen."""
    assert parse_config({}).stops == ()
    assert parse_config({"stops": []}).stops == ()
