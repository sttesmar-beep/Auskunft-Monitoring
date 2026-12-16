from datetime import datetime, time

from rmv_monitor.config import Schedule
from rmv_monitor.scheduler import in_operating_hours, next_tick
from tests.helpers import TZ


def test_operating_hours() -> None:
    s = Schedule(start=time(5, 0), end=time(23, 0), weekdays=(1, 2, 3, 4, 5))
    assert in_operating_hours(s, datetime(2026, 12, 16, 5, 0, tzinfo=TZ))  # Mittwoch
    assert not in_operating_hours(s, datetime(2026, 12, 16, 4, 59, tzinfo=TZ))
    assert not in_operating_hours(s, datetime(2026, 12, 16, 23, 1, tzinfo=TZ))
    assert not in_operating_hours(s, datetime(2026, 12, 19, 12, 0, tzinfo=TZ))  # Samstag


def test_operating_hours_over_midnight() -> None:
    s = Schedule(start=time(4, 30), end=time(1, 0))
    assert in_operating_hours(s, datetime(2026, 12, 16, 0, 30, tzinfo=TZ))
    assert not in_operating_hours(s, datetime(2026, 12, 16, 2, 0, tzinfo=TZ))


def test_next_tick() -> None:
    assert next_tick(datetime(2026, 12, 16, 10, 3, 7, tzinfo=TZ), 10) == datetime(
        2026, 12, 16, 10, 10, tzinfo=TZ
    )
    assert next_tick(datetime(2026, 12, 16, 10, 10, tzinfo=TZ), 10) == datetime(
        2026, 12, 16, 10, 20, tzinfo=TZ
    )
    assert next_tick(datetime(2026, 12, 16, 23, 55, tzinfo=TZ), 10) == datetime(2026, 12, 17, 0, 0, tzinfo=TZ)
