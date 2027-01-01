"""Electricity cost from the hourly consumption and a price that changes over time.

Kept free of Home Assistant imports so the arithmetic can be tested on its own.
"""

from bisect import bisect_right
from calendar import isleap
from dataclasses import dataclass, field
from datetime import date, datetime, tzinfo
from typing import Any

# A price timeline is a list of entries, sorted by time. An entry is
# [valid_from_timestamp, price, night price, summer discount, fixed costs per year];
# values at the end that aren't used are left out. See make_entry.
Timeline = list[list[Any]]

# Yearly price caps: {year: (kWh per calendar year, discount per kWh)}.
Caps = dict[int, tuple[float, float]]


# Night hours in local time (Salzburg AG: 22:00 to 06:00).
NIGHT_FROM = 22
NIGHT_TO = 6

# Cheaper grid fee ("Sommer-Nieder-Arbeitspreis"): April to September, 10:00 to 16:00.
SUMMER_MONTHS = range(4, 10)
SUMMER_HOURS = range(10, 16)


def make_entry(
    start: float,
    price: float,
    night: float | None = None,
    summer_discount: float = 0,
    fixed_costs: float = 0,
) -> list[Any]:
    """Timeline entry without unused values at the end."""
    entry = [start, price, night, summer_discount or None, fixed_costs or None]
    while entry[-1] is None:
        entry.pop()
    return entry


def _value(entry: list[Any], index: int) -> float | None:
    return entry[index] if len(entry) > index else None


def price_per_kwh(entry: list[Any], local: datetime, cap_discount: float | None = None) -> float:
    """Price at a local time, outside the cap or (with its discount) within it.

    The cap fixes the energy price, so day and night then cost the same. The summer
    discount is part of the grid fee and applies in both cases.
    """
    price = entry[1]
    night = _value(entry, 2)
    if night is not None and (local.hour >= NIGHT_FROM or local.hour < NIGHT_TO):
        price = night
    if cap_discount is not None:
        price = min(price, entry[1] - cap_discount)
    if local.month in SUMMER_MONTHS and local.hour in SUMMER_HOURS:
        price -= _value(entry, 3) or 0
    return price


def _hours_of_year(year: int) -> int:
    return 8784 if isleap(year) else 8760


def parse_caps(value: object) -> Caps:
    """Read the `deckel` attribute: {"2027": {"kwh": 1500, "rabatt": 0.0828}}."""
    if not isinstance(value, dict):
        return {}
    caps: Caps = {}
    for year, cap in value.items():
        try:
            kwh, discount = float(cap["kwh"]), float(cap["rabatt"])
            if kwh > 0 and discount >= 0:
                caps[int(year)] = (kwh, discount)
        except (KeyError, TypeError, ValueError):
            continue
    return caps


def caps_as_dict(caps: Caps) -> dict[str, dict[str, float]]:
    """The reverse of parse_caps, for storage, options and attributes."""
    return {str(year): {"kwh": kwh, "rabatt": discount} for year, (kwh, discount) in caps.items()}


def cap_usage(
    hours: dict[int, float], limit: float, year: int, tz: tzinfo
) -> tuple[float, int | None]:
    """(kWh used in the local calendar year, hour in which the limit was reached)."""
    used = 0.0
    reached: int | None = None
    for hour in sorted(hours):
        if datetime.fromtimestamp(hour, tz).year != year:
            continue
        used += hours[hour]
        if reached is None and used >= limit:
            reached = hour
    return round(used, 3), reached


def price_factor(unit: object, currency: str = "EUR") -> float | None:
    """Factor from a sensor's unit to currency per kWh, or None if it isn't a price.

    'EUR/kWh' -> 1, 'ct/kWh' -> 0.01, 'EUR/MWh' -> 0.001; no unit, or only
    a currency ('EUR', '€', 'ct'), counts as per kWh.
    """
    if unit in (None, ""):
        return 1.0
    cents = ("ct", "c", "cent", "cents", "¢")
    money, slash, energy = str(unit).lower().replace(" ", "").partition("/")
    if not slash and money in (*cents, "eur", "€", currency.lower()):
        energy = "kwh"
    per_kwh = {"kwh": 1.0, "mwh": 0.001, "wh": 1000.0}.get(energy)
    if not money or per_kwh is None:
        return None
    return per_kwh * (0.01 if money in cents else 1.0)


def valid_from_timestamp(valid_from: object, fallback: float, tz: tzinfo) -> float:
    """Start of a price: its `valid_from` date (local midnight), else the fallback time."""
    if isinstance(valid_from, str) and valid_from:
        try:
            if len(valid_from) == 10:
                day = date.fromisoformat(valid_from)
                return datetime(day.year, day.month, day.day, tzinfo=tz).timestamp()
            parsed = datetime.fromisoformat(valid_from)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=tz)
            return parsed.timestamp()
        except ValueError:
            pass
    return fallback


def add_price(
    timeline: Timeline,
    start: float,
    price: float,
    night: float | None = None,
    summer_discount: float = 0,
    fixed_costs: float = 0,
) -> tuple[Timeline, float | None]:
    """Insert or replace a price. Returns the new timeline and the first changed time.

    A price that starts earlier than prices already known replaces those later ones
    (the supplier corrected or back-dated it). Returns None as changed time when the
    timeline already says exactly this.
    """
    entry = make_entry(start, price, night, summer_discount, fixed_costs)
    kept = [p for p in timeline if p[0] < start]
    if len(kept) == len(timeline) and kept and kept[-1][1:] == entry[1:]:
        return timeline, None  # same price simply continues
    new = kept + [entry]
    if new == timeline:
        return timeline, None
    return new, start


def insert_price(timeline: Timeline, entry: list[Any]) -> Timeline:
    """Add a price that only applies until the next one that is already known."""
    return sorted([p for p in timeline if p[0] != entry[0]] + [entry], key=lambda p: p[0])


def entry_at(timeline: Timeline, hour: float) -> list[float] | None:
    """Timeline entry valid at a given time, or None before the first known price."""
    starts = [p[0] for p in timeline]
    i = bisect_right(starts, hour) - 1
    return timeline[i] if i >= 0 else None


def cost_rows(
    hours: dict[int, float],
    timeline: Timeline,
    from_hour: float,
    caps: Caps | None = None,
    tz: tzinfo | None = None,
) -> list[tuple[int, float, float]]:
    """(hour, cost, running sum) for every hour from from_hour on that has a price.

    The running sum starts at the first priced hour, so it is the same whichever
    hour the write starts from.

    With caps, the first kWh of each local calendar year get the discount, in the
    order they were used. Hours without a price count towards the limit as well.
    Fixed costs are spread evenly over all hours of the year.
    """
    used: dict[int, float] = {}
    total = 0.0
    rows: list[tuple[int, float, float]] = []
    current = -1  # index of the price that applies, moves along with the hours
    for hour in sorted(hours):
        local = datetime.fromtimestamp(hour, tz)
        capped, discount = 0.0, None
        if caps and local.year in caps:
            limit, discount = caps[local.year]
            before = used.get(local.year, 0.0)
            used[local.year] = before + hours[hour]
            capped = min(hours[hour], max(0.0, limit - before))
        while current + 1 < len(timeline) and timeline[current + 1][0] <= hour:
            current += 1
        if current < 0:
            continue
        entry = timeline[current]
        cost = (hours[hour] - capped) * price_per_kwh(entry, local)
        if capped:
            cost += capped * price_per_kwh(entry, local, discount)
        if fixed := _value(entry, 4):
            cost += fixed / _hours_of_year(local.year)
        total += cost
        if hour >= from_hour:
            rows.append((hour, round(cost, 6), round(total, 6)))
    return rows


@dataclass(frozen=True, slots=True)
class Tariff:
    """Prices and caps at one moment. Never changes, so threads can use it safely."""

    tz: tzinfo
    timeline: Timeline = field(default_factory=list)
    caps: Caps = field(default_factory=dict)

    def cost_rows(self, hours: dict[int, float], from_hour: float = 0) -> list[tuple[int, float, float]]:
        return cost_rows(hours, self.timeline, from_hour, self.caps, self.tz)

    def cost_summary(
        self, hours: dict[int, float], now: float, last_day: date | None
    ) -> dict[str, float | None]:
        """Costs of the last full day, and of this and the previous month and year.

        None where no hour has a price; this month and year start at 0.
        """
        if not self.timeline or not hours:
            return {}
        sums: dict[date | tuple[int, ...], float] = {}
        for hour, cost, _ in self.cost_rows(hours):
            day = datetime.fromtimestamp(hour, self.tz).date()
            for key in (day, (day.year, day.month), (day.year,)):
                sums[key] = sums.get(key, 0.0) + cost
        today = datetime.fromtimestamp(now, self.tz).date()
        year, month = today.year, today.month
        before = (year, month - 1) if month > 1 else (year - 1, 12)
        found = {
            "day": sums.get(last_day) if last_day else None,
            "month": sums.get((year, month), 0.0),
            "previous_month": sums.get(before),
            "year": sums.get((year,), 0.0),
            "previous_year": sums.get((year - 1,)),
        }
        return {k: None if v is None else round(v, 2) for k, v in found.items()}

    def cap_status(self, hours: dict[int, float], now: float) -> dict[str, Any] | None:
        """How much of this year's price cap is used, or None without a cap."""
        year = datetime.fromtimestamp(now, self.tz).year
        if year not in self.caps:
            return None
        limit = self.caps[year][0]
        used, reached = cap_usage(hours, limit, year, self.tz)
        return {
            "rest": round(max(0.0, limit - used), 3),
            "verbraucht": used,
            "kontingent": limit,
            "erreicht_am": (
                datetime.fromtimestamp(reached, self.tz).isoformat()
                if reached is not None
                else None
            ),
        }

    def current_price(self, now: float, cap: dict[str, Any] | None) -> dict[str, Any] | None:
        """Price per kWh at this moment, or None without one."""
        if (entry := entry_at(self.timeline, now)) is None:
            return None
        in_cap = cap is not None and cap["rest"] > 0
        local = datetime.fromtimestamp(now, self.tz)
        price = price_per_kwh(entry, local, self.caps[local.year][1] if in_cap else None)
        return {
            "price": round(price, 5),
            "normalpreis": entry[1],
            "nachtpreis": _value(entry, 2),
            "sommerrabatt": _value(entry, 3),
            "im_deckel": in_cap,
            "valid_from": datetime.fromtimestamp(entry[0], self.tz).isoformat(),
            "deckel": caps_as_dict(self.caps),
        }
