"""HAFAS-ID aus Ortsobjekten lesen (ohne Browser)."""

import pytest

from rmv_monitor.collector import _stop_id_from_loc


@pytest.mark.parametrize(
    ("loc", "expected"),
    [
        ({"extId": "936433", "lid": "A=1@L=111@"}, "936433"),  # extId hat Vorrang
        ({"lid": "A=1@O=Gießen Bahnhof@X=8663753@Y=50579206@U=80@L=3011008@B=1@"}, "3011008"),
        ({"lid": "L=3000010@O=Frankfurt (Main) Hbf@"}, "3000010"),  # L= ganz vorn
        ({"lid": "A=1@O=Straße mit L=99 im Namen'%_;@L=42@"}, "42"),  # „L=“ im Namen zählt nicht
        ({"lid": "A=1@O=ohne Kennung@"}, None),
        ({"lid": ""}, None),
        ({}, None),
        ({"extId": 936433}, "936433"),  # Zahl statt Text
    ],
)
def test_stop_id_from_loc(loc: dict[str, object], expected: str | None) -> None:
    assert _stop_id_from_loc(loc) == expected
