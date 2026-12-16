from datetime import datetime

from rmv_monitor.dom import parse_board_text
from tests.helpers import DATA_DIR, TZ, assert_snapshot, departure_dict


def test_parse_text_snapshot() -> None:
    text = (DATA_DIR / "tafel.txt").read_text(encoding="utf-8")
    now = datetime(2026, 12, 16, 10, 20, tzinfo=TZ)
    deps = parse_board_text(text, "936433", now, TZ, default_from="Gießen Bahnhof")
    assert_snapshot("dom_tafel", [departure_dict(d) for d in deps])
    by_line = {(d.line, d.planned.hour): d for d in deps}
    assert by_line[("Bus X34", 10)].realtime is None  # keine zweite Zeit = keine Echtzeit
    assert by_line[("RB 41", 10)].delay_min == 2
    assert by_line[("Bus 1", 10)].from_stop == "Gießen Friedrichstraße"
    assert by_line[("Bus 10", 10)].cancelled
    assert by_line[("Bus 1", 0)].planned.day == 17  # nach Mitternacht
    assert len(deps) == 5  # Störungshinweis wird nicht als Abfahrt gewertet


def test_empty_text() -> None:
    assert parse_board_text("", "1", datetime(2026, 1, 1, tzinfo=TZ), TZ) == []
    assert parse_board_text("10:00\n\n", "1", datetime(2026, 1, 1, tzinfo=TZ), TZ) == []
