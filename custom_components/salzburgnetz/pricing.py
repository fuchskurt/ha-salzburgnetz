"""Where the price comes from: typed into the dialog, or a sensor.

Keeps the price timeline and the caps. Small and quick, so it runs in the event loop;
the calculations over all hours are in tariff.py.
"""

from collections.abc import Mapping
import math
from typing import Any

from homeassistant.core import State
from homeassistant.util import dt as dt_util

from .const import (
    ATTR_BASE_PRICE,
    ATTR_NIGHT_PRICE,
    ATTR_SUMMER_DISCOUNT,
    CONF_CAPS,
    CONF_FIXED_COSTS,
    CONF_PAST_PRICES,
    CONF_PRICE,
    CONF_PRICE_ENTITY,
    CONF_PRICE_FROM,
    CONF_PRICE_NIGHT,
    CONF_PRICE_RESET,
    CONF_SUMMER_DISCOUNT,
    LOCAL_TZ,
    MAX_PRICE,
)
from .tariff import (
    Caps,
    Tariff,
    Timeline,
    add_price,
    caps_as_dict,
    insert_price,
    make_entry,
    parse_caps,
    price_factor,
    valid_from_timestamp,
)


def _now_hour() -> float:
    return dt_util.utcnow().replace(minute=0, second=0, microsecond=0).timestamp()


def _euros(fields: Mapping[str, Any], key: str) -> float | None:
    cents = fields.get(key)
    return None if cents is None else round(cents / 100, 8)


class Pricing:
    """Price timeline and caps of one metering point."""

    def __init__(
        self,
        options: Mapping[str, Any],
        stored: dict[str, Any],
        state: dict[str, Any],
        currency: str,
    ) -> None:
        self._options = options
        self._state = state
        self._currency = currency
        self.entity_id: str | None = options.get(CONF_PRICE_ENTITY) or None
        self.problem: str | None = None
        # Older versions could store a NaN price, which comes back as None.
        self.timeline: Timeline = [p for p in stored.get("prices", []) if p[1] is not None]
        # Caps typed in by the user; those of the price sensor win for the same year.
        self._own_caps = parse_caps(options.get(CONF_CAPS))
        self._sensor_caps = parse_caps(stored.get("caps")) if self.entity_id else {}

    @property
    def active(self) -> bool:
        """Without a price source, costs already imported stay as they are."""
        return self.entity_id is not None or self._options.get(CONF_PRICE) is not None

    @property
    def caps(self) -> Caps:
        return {**self._own_caps, **self._sensor_caps}

    def tariff(self) -> Tariff:
        """What to calculate with. Timelines are replaced, never changed in place."""
        return Tariff(LOCAL_TZ, self.timeline if self.active else [], self.caps)

    def as_storage(self) -> dict[str, Any]:
        return {"prices": self.timeline, "caps": caps_as_dict(self._sensor_caps)}

    def apply_options(self) -> bool:
        """Bring the dialog's settings in. True if all earlier costs must go."""
        reset = self._options.get(CONF_PRICE_RESET)
        forget = bool(reset) and reset != self._state.get("price_reset")
        if forget:
            self._state["price_reset"] = reset
            self._forget_typed_price()
            self.timeline = []
        if self.entity_id or self._options.get(CONF_PRICE) is None:
            # The prices so far are final; the next typed price is a new one.
            self._forget_typed_price()
        else:
            self._apply_typed_price()
        for past in self._options.get(CONF_PAST_PRICES, []):
            self.timeline = insert_price(self.timeline, self._entry_from(past))
        return forget

    @staticmethod
    def _entry_from(fields: Mapping[str, Any]) -> list[Any]:
        """Timeline entry from the price fields of the dialog."""
        return make_entry(
            valid_from_timestamp(fields.get(CONF_PRICE_FROM), _now_hour(), LOCAL_TZ),
            _euros(fields, CONF_PRICE),
            _euros(fields, CONF_PRICE_NIGHT),
            _euros(fields, CONF_SUMMER_DISCOUNT),
            fields.get(CONF_FIXED_COSTS) or 0,
        )

    def _apply_typed_price(self) -> None:
        new = self._entry_from(self._options)
        old = self._state.get("typed_price")
        if old == new:
            return
        if old and old[1:] == new[1:]:
            # Same price, other date: the date was corrected, it isn't a new price. Go
            # back to the prices before it, because a date too early replaced some.
            self.timeline = self._state.get("prices_before_typed", [])
        if not old or (*old, None)[:3] != (*new, None)[:3]:
            # Otherwise only fixed costs or the summer discount were edited.
            self._state["prices_before_typed"] = [p for p in self.timeline if p != new]
        self.timeline, _ = add_price(self.timeline, *new)
        self._state["typed_price"] = new

    def _forget_typed_price(self) -> None:
        self._state.pop("typed_price", None)
        self._state.pop("prices_before_typed", None)

    def update_from(self, sensor: State) -> float | None:
        """Take over the sensor's price. Returns the first hour whose cost changes."""
        attributes = sensor.attributes
        try:
            # Our own price sensor of another metering point: take the price without the
            # discount, because the cap is counted separately here.
            value = float(attributes.get(ATTR_BASE_PRICE, sensor.state))
        except ValueError:
            return None  # unavailable / unknown: keep the prices we have
        unit = attributes.get("unit_of_measurement")
        factor = price_factor(unit, self._currency)
        price = round(value * factor, 8) if factor is not None else math.nan
        # Hourly tariffs can be negative. "not <=" also catches NaN.
        if not abs(price) <= MAX_PRICE:
            self.problem = f"{value:g} {unit or ''}".strip()
            return None
        self.problem = None
        start = valid_from_timestamp(attributes.get("valid_from"), _now_hour(), LOCAL_TZ)
        night, summer = None, _euros(self._options, CONF_SUMMER_DISCOUNT)
        if ATTR_BASE_PRICE in attributes:
            night = attributes.get(ATTR_NIGHT_PRICE)
            summer = summer or attributes.get(ATTR_SUMMER_DISCOUNT)
        fixed_costs = self._options.get(CONF_FIXED_COSTS) or 0
        self.timeline, changed = add_price(
            self.timeline, start, price, night, summer or 0, fixed_costs
        )
        caps = parse_caps(attributes.get("deckel"))
        if caps != self._sensor_caps:
            self._sensor_caps = caps
            return 0  # the cap can affect every hour
        return changed
