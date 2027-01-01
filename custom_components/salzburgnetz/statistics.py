"""Writes the hours and their costs into Home Assistant's long-term statistics.

Everything that walks over all hours runs in a thread. Only one job at a time may
calculate and write, and it takes the data and prices of that moment. So a later result
can't be overwritten by an earlier one.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from datetime import datetime, timezone
import logging
import math

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    statistics_during_period,
)
from homeassistant.components.recorder.tasks import SynchronizeTask
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util

from .const import CONF_ZP, CONSUMPTION, COST, DOMAIN, KINDS
from .history import History
from .pricing import Pricing
from .tariff import Tariff

_LOGGER = logging.getLogger(__name__)

Row = tuple[int, float, float]  # hour, value, running sum
# Home Assistant checks every row in the event loop; hand them over in portions.
ROWS_PER_WRITE = 2000


def statistic_id(zp: str, kind: str) -> str:
    """e.g. salzburgnetz:consumption_2197186."""
    return f"{DOMAIN}:{kind}_{zp[-7:].lower()}"


def _as_data(rows: Iterable[Row]) -> list[StatisticData]:
    return [
        StatisticData(start=datetime.fromtimestamp(hour, timezone.utc), state=value, sum=total)
        for hour, value, total in rows
    ]


def _changed_rows(
    history: History, tariff: Tariff, changed: dict[str, float]
) -> dict[str, list[StatisticData]]:
    """Rows to write, from the first changed hour of each kind on."""
    result = {
        kind: _as_data(row for row in history.running_totals(kind) if row[0] >= changed[kind])
        for kind in KINDS
        if kind in changed
    }
    if COST in changed:
        result[COST] = _as_data(tariff.cost_rows(history.consumption, changed[COST]))
    return result


def _differences(
    stored: dict[str, dict[int, float | None]], history: History, tariff: Tariff
) -> tuple[bool, dict[str, list[StatisticData]]]:
    """Compare the recorder with our data: (delete costs first, rows to write)."""

    def from_first_difference(kind: str, rows: list[Row]) -> list[StatisticData]:
        have = stored.get(kind, {})
        for index, (hour, _, total) in enumerate(rows):
            if (known := have.get(hour)) is None or abs(known - total) > 1e-5:
                return _as_data(rows[index:])
        return []

    result = {kind: from_first_difference(kind, history.running_totals(kind)) for kind in KINDS}
    if not tariff.timeline:
        return False, result
    costs = tariff.cost_rows(history.consumption)
    priced = {row[0] for row in costs}
    if any(h in history.consumption and h not in priced for h in stored.get(COST, {})):
        # Costs of hours that no longer have a price: rows can't be deleted one by one.
        return True, {**result, COST: _as_data(costs)}
    return False, {**result, COST: from_first_difference(COST, costs)}


class StatisticsWriter:
    """The statistics of one metering point."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self._hass = hass
        self._entry = entry
        zp = entry.data[CONF_ZP]
        self._ids = {kind: statistic_id(zp, kind) for kind in [*KINDS, COST]}
        self._lock = asyncio.Lock()

    def ids(self, kinds: Iterable[str]) -> list[str]:
        return [self._ids[kind] for kind in kinds]

    @callback
    def clear(self, kinds: Iterable[str]) -> None:
        get_instance(self._hass).async_clear_statistics(self.ids(kinds))

    async def async_write(
        self, history: History, pricing: Pricing, changed: dict[str, float]
    ) -> None:
        """Write what changed. New consumption also changes the costs from there on."""
        if CONSUMPTION in changed:
            changed = {**changed, COST: min(changed[CONSUMPTION], changed.get(COST, math.inf))}
        async with self._lock:
            rows = await self._hass.async_add_executor_job(
                _changed_rows, history.copy(), pricing.tariff(), changed
            )
            await self._async_add(rows)

    async def async_repair(self, history: History, pricing: Pricing) -> None:
        """Write what is missing or differs in the recorder.

        Restores the statistics after the database was lost, and applies a changed price
        or cap, without rewriting years of unchanged rows at every start.
        """
        async with self._lock:
            recorder = get_instance(self._hass)
            try:
                # Queued writes and deletions must be finished, or we compare with old rows.
                # async_block_till_done isn't enough: it doesn't wait for a task that has
                # left the queue but is still running.
                written = self._hass.loop.create_future()
                recorder.queue_task(SynchronizeTask(written))
                await written
                stored = await recorder.async_add_executor_job(self._read)
            except Exception:  # noqa: BLE001 - only a check, the daily sync still works
                _LOGGER.exception("Could not read the imported statistics")
                stored = {}
            clear_costs, rows = await self._hass.async_add_executor_job(
                _differences, stored, history.copy(), pricing.tariff()
            )
            if clear_costs:
                self.clear([COST])
            if pricing.active and not rows.get(COST) and (clear_costs or not stored.get(COST)):
                # A price, but no hours for it yet: create the empty statistic, so that it
                # can already be chosen in the Energy dashboard.
                async_add_external_statistics(self._hass, self._metadata(COST), [])
            await self._async_add(rows)

    def _read(self) -> dict[str, dict[int, float | None]]:
        found = statistics_during_period(
            self._hass,
            dt_util.utc_from_timestamp(0),
            None,
            set(self._ids.values()),
            "hour",
            None,
            {"sum"},
        )
        return {
            kind: {int(row["start"]): row["sum"] for row in found.get(stat_id, [])}
            for kind, stat_id in self._ids.items()
        }

    async def _async_add(self, rows: dict[str, list[StatisticData]]) -> None:
        for kind, data in rows.items():
            for start in range(0, len(data), ROWS_PER_WRITE):
                async_add_external_statistics(
                    self._hass, self._metadata(kind), data[start : start + ROWS_PER_WRITE]
                )
                await asyncio.sleep(0)

    def _metadata(self, kind: str) -> StatisticMetaData:
        is_cost = kind == COST
        return StatisticMetaData(
            has_sum=True,
            mean_type=StatisticMeanType.NONE,
            name=f"{self._entry.title} {KINDS.get(kind, kind)}",
            source=DOMAIN,
            statistic_id=self._ids[kind],
            unit_class=None if is_cost else "energy",
            unit_of_measurement=(
                self._hass.config.currency if is_cost else UnitOfEnergy.KILO_WATT_HOUR
            ),
        )
