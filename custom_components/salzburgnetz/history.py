"""The imported hours of one metering point and the questions about them.

No Home Assistant in here. The methods walk over years of hours, so the coordinator
runs them in a thread, on a copy.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from .const import CONSUMPTION, FEED_IN, GAP_TRIES, KINDS, LOCAL_TZ

Hours = dict[int, float]  # start of the hour (UTC timestamp) -> kWh


def _day_length(day: date) -> int:
    """Hours of a local day: 24, or 23 / 25 when the clock changes."""
    start = datetime.combine(day, datetime.min.time(), LOCAL_TZ)
    end = datetime.combine(day + timedelta(days=1), datetime.min.time(), LOCAL_TZ)
    return round((end.timestamp() - start.timestamp()) / 3600)


def _by_day(hours: Hours) -> dict[date, list[float]]:
    days: dict[date, list[float]] = {}
    for hour, value in hours.items():
        days.setdefault(datetime.fromtimestamp(hour, LOCAL_TZ).date(), []).append(value)
    return days


class History:
    """Hourly energy per kind (consumption, feed-in)."""

    def __init__(self, hours: dict[str, Hours] | None = None) -> None:
        self.hours: dict[str, Hours] = {kind: {} for kind in KINDS} | (hours or {})

    @classmethod
    def from_storage(cls, stored: dict[str, dict[str, float]]) -> History:
        return cls(
            {kind: {int(h): v for h, v in stored.get(kind, {}).items()} for kind in KINDS}
        )

    def as_storage(self) -> dict[str, dict[str, float]]:
        return {kind: {str(h): v for h, v in hours.items()} for kind, hours in self.hours.items()}

    def copy(self) -> History:
        """A copy for a thread, while the original may go on changing."""
        return History({kind: dict(hours) for kind, hours in self.hours.items()})

    @property
    def consumption(self) -> Hours:
        return self.hours[CONSUMPTION]

    @property
    def main(self) -> Hours:
        """Consumption, or feed-in for a metering point that only feeds in."""
        return self.hours[CONSUMPTION] or self.hours[FEED_IN]

    def merge(self, received: dict[str, Hours]) -> tuple[int, dict[str, int]]:
        """Take over new values. Returns (hours received, first changed hour per kind)."""
        changed: dict[str, int] = {}
        for kind, hours in received.items():
            own = self.hours[kind]
            different = [h for h, v in hours.items() if own.get(h) != v]
            if different:
                own.update(hours)
                changed[kind] = min(different)
        return sum(len(hours) for hours in received.values()), changed

    def running_totals(self, kind: str) -> list[tuple[int, float, float]]:
        """(hour, kWh, sum since the first hour), oldest first."""
        total = 0.0
        rows = []
        for hour, value in sorted(self.hours[kind].items()):
            total += value
            rows.append((hour, value, round(total, 6)))
        return rows

    def data_until(self) -> datetime | None:
        """End of the newest hour."""
        if not self.main:
            return None
        return datetime.fromtimestamp(max(self.main) + 3600, timezone.utc)

    def history_from(self) -> date | None:
        """Local day of the oldest hour."""
        if not self.main:
            return None
        return datetime.fromtimestamp(min(self.main), LOCAL_TZ).date()

    def last_full_day(self) -> tuple[date, float] | None:
        """Most recent local day with all its hours of consumption."""
        days = _by_day(self.consumption)
        for day in sorted(days, reverse=True):
            if len(days[day]) >= _day_length(day):
                return day, round(sum(days[day]), 3)
        return None

    def missing_days(self, first: date, last: date, tries: dict[str, int]) -> list[date]:
        """Incomplete days since the history starts that are still worth requesting."""
        if (oldest := self.history_from()) is None:
            return []
        days = _by_day(self.main)
        day = max(first, oldest)
        missing = []
        while day <= last:
            if (
                len(days.get(day, ())) < _day_length(day)
                and tries.get(day.isoformat(), 0) < GAP_TRIES
            ):
                missing.append(day)
            day += timedelta(days=1)
        return missing
