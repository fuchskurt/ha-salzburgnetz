"""Sensors that describe the import, the price and the price cap.

The energy itself goes into long-term statistics, which the Energy dashboard reads
directly. None of these has a state_class: they would be duplicates, and the Energy
dashboard would offer the price as the statistic for the total costs.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
)
from homeassistant.const import EntityCategory, UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, LOCAL_TZ
from .coordinator import SalzburgNetzConfigEntry, SalzburgNetzCoordinator, Snapshot

PARALLEL_UPDATES = 0


def _without(data: dict[str, Any] | None, key: str) -> dict[str, Any] | None:
    return {k: v for k, v in data.items() if k != key} if data else None


def _status_attributes(coordinator: SalzburgNetzCoordinator) -> dict[str, Any]:
    data, state = coordinator.data, coordinator.state
    return {
        "history_from": data.history_from.isoformat() if data.history_from else None,
        "history_complete": bool(state.get("backfill_done")),
        "last_sync": state.get("last_sync"),
        "price_problem": coordinator.pricing.problem,
        "statistic_ids": coordinator.statistics.ids(data.kinds),
    }


def _day_attributes(coordinator: SalzburgNetzCoordinator) -> dict[str, Any] | None:
    day = coordinator.data.last_full_day
    return {"date": day[0].isoformat()} if day else None


def _cost_attributes(
    coordinator: SalzburgNetzCoordinator, previous: str
) -> dict[str, Any] | None:
    """The period before, and up to when the data reaches: it arrives a day late."""
    data = coordinator.data
    if not data.costs:
        return None
    until = data.data_until
    return {
        previous: data.costs[previous],
        "data_until": until.astimezone(LOCAL_TZ).isoformat() if until else None,
    }


@dataclass(frozen=True, kw_only=True)
class SalzburgNetzSensorDescription(SensorEntityDescription):
    """How a sensor gets its value from the snapshot."""

    value: Callable[[Snapshot], float | str | datetime | None]
    attributes: Callable[[SalzburgNetzCoordinator], dict[str, Any] | None] = lambda _: None


SENSORS = (
    SalzburgNetzSensorDescription(
        key="last_full_day",
        device_class=SensorDeviceClass.ENERGY,
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=2,
        value=lambda data: data.last_full_day[1] if data.last_full_day else None,
        attributes=_day_attributes,
    ),
    SalzburgNetzSensorDescription(
        key="data_until",
        device_class=SensorDeviceClass.TIMESTAMP,
        value=lambda data: data.data_until,
    ),
    SalzburgNetzSensorDescription(
        key="status",
        entity_category=EntityCategory.DIAGNOSTIC,
        value=lambda data: data.status[:255],
        attributes=_status_attributes,
    ),
    SalzburgNetzSensorDescription(
        key="cap_remaining",
        icon="mdi:cash-lock",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        suggested_display_precision=0,
        value=lambda data: data.cap["rest"] if data.cap else None,
        attributes=lambda c: _without(c.data.cap, "rest"),
    ),
    SalzburgNetzSensorDescription(
        key="current_price",
        icon="mdi:cash",
        suggested_display_precision=4,
        value=lambda data: data.price["price"] if data.price else None,
        attributes=lambda c: _without(c.data.price, "price"),
    ),
    SalzburgNetzSensorDescription(
        key="cost_last_full_day",
        device_class=SensorDeviceClass.MONETARY,
        suggested_display_precision=2,
        value=lambda data: data.costs.get("day"),
        attributes=_day_attributes,
    ),
    SalzburgNetzSensorDescription(
        key="cost_month",
        device_class=SensorDeviceClass.MONETARY,
        suggested_display_precision=2,
        value=lambda data: data.costs.get("month"),
        attributes=lambda c: _cost_attributes(c, "previous_month"),
    ),
    SalzburgNetzSensorDescription(
        key="cost_year",
        device_class=SensorDeviceClass.MONETARY,
        suggested_display_precision=2,
        value=lambda data: data.costs.get("year"),
        attributes=lambda c: _cost_attributes(c, "previous_year"),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: SalzburgNetzConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    async_add_entities(
        SalzburgNetzSensor(entry.runtime_data, description) for description in SENSORS
    )


class SalzburgNetzSensor(CoordinatorEntity[SalzburgNetzCoordinator], SensorEntity):
    """A value from the coordinator's snapshot."""

    _attr_has_entity_name = True
    entity_description: SalzburgNetzSensorDescription

    def __init__(
        self, coordinator: SalzburgNetzCoordinator, description: SalzburgNetzSensorDescription
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_translation_key = description.key
        self._attr_unique_id = f"{coordinator.zp}_{description.key}"
        currency = coordinator.hass.config.currency
        if description.key == "current_price":
            self._attr_native_unit_of_measurement = f"{currency}/kWh"
        elif description.device_class is SensorDeviceClass.MONETARY:
            self._attr_native_unit_of_measurement = currency
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, coordinator.zp)},
            name=coordinator.config_entry.title,
            manufacturer="Salzburg Netz",
            model="Smart meter (service portal API)",
            entry_type=DeviceEntryType.SERVICE,
        )

    async def async_update(self) -> None:
        """Nothing to fetch on request: the API allows only a few requests a day."""

    @property
    def native_value(self) -> float | str | datetime | None:
        return self.entity_description.value(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        return self.entity_description.attributes(self.coordinator)
