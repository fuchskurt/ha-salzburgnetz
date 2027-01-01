"""Price timeline and cost arithmetic."""

from zoneinfo import ZoneInfo

import pytest

from custom_components.salzburgnetz.tariff import (
    add_price,
    cost_rows,
    make_entry,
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


def _costs(day, timeline, caps=None, kwh=1.0):
    start = valid_from_timestamp(day, 0, TZ)
    return [r[1] for r in cost_rows({int(start + i * H): kwh for i in range(24)}, timeline, 0, caps, TZ)]


def test_summer_discount():
    """April to September, 10:00 to 16:00, also within the cap."""
    timeline = [make_entry(0, 0.3, None, 0.02)]
    summer = [0.3] * 10 + [0.28] * 6 + [0.3] * 8
    for day, expected in (
        ("2026-03-31", [0.3] * 24),
        ("2026-04-01", summer),
        ("2026-09-30", summer),
        ("2026-10-01", [0.3] * 24),
    ):
        assert _costs(day, timeline) == pytest.approx(expected)
    capped = _costs("2026-07-01", timeline, {2026: (100, 0.1)})
    assert capped == pytest.approx([0.2] * 10 + [0.18] * 6 + [0.2] * 8)
    both = _costs("2026-07-01", [make_entry(0, 0.3, 0.25, 0.02)])
    assert both == pytest.approx([0.25] * 6 + [0.3] * 4 + [0.28] * 6 + [0.3] * 6 + [0.25] * 2)


@pytest.mark.parametrize(("year", "days"), [(2027, 365), (2028, 366)])
def test_fixed_costs_add_up_over_the_year(year, days):
    start = int(valid_from_timestamp(f"{year}-01-01", 0, TZ))
    hours = {start + i * H: 0.0 for i in range(days * 24)}
    rows = cost_rows(hours, [make_entry(0, 0.3, fixed_costs=128.18)], 0, None, TZ)
    assert rows[-1][2] == pytest.approx(128.18)


def test_entries_keep_their_old_form():
    """Files of earlier versions compare equal, so nothing is rewritten after an update."""
    assert make_entry(1, 0.3) == [1, 0.3]
    assert make_entry(1, 0.3, 0.2, 0, 0) == [1, 0.3, 0.2]
    assert make_entry(1, 0.3, None, 0, 5) == [1, 0.3, None, None, 5]
