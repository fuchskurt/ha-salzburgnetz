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
