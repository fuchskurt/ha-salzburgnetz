"""Price timeline and cost arithmetic."""

from zoneinfo import ZoneInfo

import pytest

from custom_components.salzburgnetz.cost import (
    add_price,
    cost_rows,
    price_factor,
    valid_from_timestamp,
)

TZ = ZoneInfo("Europe/Vienna")
H = 3600
SEP1 = valid_from_timestamp("2026-09-01", 0, TZ)
OCT1 = valid_from_timestamp("2026-10-01", 0, TZ)


def test_valid_from_fallback():
    assert valid_from_timestamp(None, 123, TZ) == 123
    assert valid_from_timestamp("bad", 5, TZ) == 5


def test_timeline_and_cost_rows():
    first, changed = add_price([], SEP1, 0.4)
    assert changed == SEP1
    assert add_price(first, SEP1, 0.4) == (first, None)
    assert add_price(first, OCT1, 0.4) == (first, None)  # same price continues
    both, changed = add_price(first, OCT1, 0.5)
    assert changed == OCT1 and len(both) == 2

    hours = {int(SEP1 - H): 1.0, int(SEP1): 2.0, int(SEP1 + H): 1.0, int(OCT1): 3.0}
    rows = cost_rows(hours, both, 0)
    assert rows == [
        (int(SEP1), 0.8, 0.8),
        (int(SEP1 + H), 0.4, 1.2),
        (int(OCT1), 1.5, 2.7),
    ]
    assert cost_rows(hours, both, OCT1) == rows[2:]
    # A back-dated price replaces the later ones.
    assert add_price(both, SEP1, 0.3) == ([[SEP1, 0.3]], SEP1)


@pytest.mark.parametrize(
    ("unit", "factor"),
    [
        (None, 1), ("EUR/kWh", 1), ("€/kWh", 1), ("ct/kWh", 0.01), ("Cent / kWh", 0.01),
        ("EUR/MWh", 0.001), ("kWh", None), ("EUR", 1), ("ct", 0.01), ("°C", None),
    ],
)  # fmt: skip
def test_price_factor(unit, factor):
    assert price_factor(unit) == factor


def test_night_price_and_cap():
    """22:00 to 06:00 is cheaper; within the cap every hour costs the same."""
    start = valid_from_timestamp("2026-09-01", 0, TZ)
    hours = {int(start + i * H): 1.0 for i in range(24)}
    timeline, _ = add_price([], start, 0.3, 0.2)
    costs = [row[1] for row in cost_rows(hours, timeline, 0, tz=TZ)]
    assert costs == [0.2] * 6 + [0.3] * 16 + [0.2] * 2

    rows = cost_rows(hours, timeline, 0, {2026: (4.5, 0.15)}, TZ)
    assert [r[1] for r in rows[:7]] == pytest.approx([0.15] * 4 + [0.175, 0.2, 0.3])
    # A cap above the night price never makes the night dearer.
    rows = cost_rows(hours, timeline, 0, {2026: (100, 0.05)}, TZ)
    assert [r[1] for r in rows[:7]] == pytest.approx([0.2] * 6 + [0.25])


def test_night_hours_on_clock_change():
    """Night follows the clock: 9 night hours in autumn, 7 in spring."""
    for day, length in (("2026-10-25", 25), ("2026-03-29", 23)):
        start = valid_from_timestamp(day, 0, TZ)
        hours = {int(start + i * H): 1.0 for i in range(length)}
        costs = [r[1] for r in cost_rows(hours, [[start, 0.3, 0.2]], 0, tz=TZ)]
        assert costs.count(0.3) == 16 and costs[-3:] == [0.3, 0.2, 0.2]


def test_changed_night_price_is_a_new_price():
    timeline, _ = add_price([], SEP1, 0.3, 0.2)
    assert add_price(timeline, OCT1, 0.3, 0.2) == (timeline, None)
    assert add_price(timeline, OCT1, 0.3, 0.25) == ([*timeline, [OCT1, 0.3, 0.25]], OCT1)
    assert add_price(timeline, OCT1, 0.3)[1] == OCT1
