"""Electricity cost from the hourly consumption and a price that changes over time.

Kept free of Home Assistant imports so the arithmetic can be tested on its own.
"""

from __future__ import annotations

from bisect import bisect_right
from datetime import date, datetime, tzinfo

# A price timeline is a list of [valid_from_timestamp, price_per_kwh], sorted by time.
Timeline = list[list[float]]

# Yearly price caps: {year: (kWh per calendar year, discount per kWh)}.
Caps = dict[int, tuple[float, float]]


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


def price_factor(unit: object) -> float | None:
    """Factor from a sensor's unit to currency per kWh, or None if it isn't a price.

    'EUR/kWh' -> 1, 'ct/kWh' -> 0.01, 'EUR/MWh' -> 0.001; no unit counts as EUR/kWh.
    """
    if unit in (None, ""):
        return 1.0
    money, _, energy = str(unit).lower().replace(" ", "").partition("/")
    per_kwh = {"kwh": 1.0, "mwh": 0.001, "wh": 1000.0}.get(energy)
    if not money or per_kwh is None:
        return None
    return per_kwh * (0.01 if money in ("ct", "c", "cent", "cents", "¢") else 1.0)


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


def add_price(timeline: Timeline, start: float, price: float) -> tuple[Timeline, float | None]:
    """Insert or replace a price. Returns the new timeline and the first changed time.

    A price that starts earlier than prices already known replaces those later ones
    (the supplier corrected or back-dated it). Returns None as changed time when the
    timeline already says exactly this.
    """
    kept = [p for p in timeline if p[0] < start]
    if len(kept) == len(timeline) and kept and kept[-1][1] == price:
        return timeline, None  # same price simply continues
    new = kept + [[start, price]]
    if new == timeline:
        return timeline, None
    return new, start


def price_at(timeline: Timeline, hour: float) -> float | None:
    """Price valid at a given hour start, or None before the first known price."""
    starts = [p[0] for p in timeline]
    i = bisect_right(starts, hour) - 1
    return timeline[i][1] if i >= 0 else None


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
    """
    used: dict[int, float] = {}
    total = 0.0
    rows: list[tuple[int, float, float]] = []
    for hour in sorted(hours):
        discount = 0.0
        if caps:
            year = datetime.fromtimestamp(hour, tz).year
            if year in caps:
                limit, per_kwh = caps[year]
                before = used.get(year, 0.0)
                used[year] = before + hours[hour]
                discount = min(hours[hour], max(0.0, limit - before)) * per_kwh
        price = price_at(timeline, hour)
        if price is None:
            continue
        cost = hours[hour] * price - discount
        total += cost
        if hour >= from_hour:
            rows.append((hour, round(cost, 6), round(total, 6)))
    return rows
