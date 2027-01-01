"""Salzburg Netz smart meter: 15-minute load profile into the Energy dashboard."""

from __future__ import annotations

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

from .coordinator import (
    SalzburgNetzConfigEntry,
    SalzburgNetzCoordinator,
    async_remove_data,
)

PLATFORMS = [Platform.SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: SalzburgNetzConfigEntry) -> bool:
    entry.runtime_data = SalzburgNetzCoordinator(hass, entry)
    await entry.runtime_data.async_start()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: SalzburgNetzConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: SalzburgNetzConfigEntry) -> None:
    await async_remove_data(hass, entry)
