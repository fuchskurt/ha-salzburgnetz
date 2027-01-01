"""Download for error reports, without key, customer number and metering point."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .const import CONF_API_KEY, CONF_GPNR, CONF_ZP
from .coordinator import SalzburgNetzConfigEntry

TO_REDACT = {CONF_API_KEY, CONF_GPNR, CONF_ZP}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: SalzburgNetzConfigEntry
) -> dict[str, Any]:
    coordinator = entry.runtime_data
    return async_redact_data(
        {
            "data": dict(entry.data),
            "options": dict(entry.options),
            "state": coordinator.state,
            "prices": coordinator.pricing.as_storage(),
            "hours": {kind: len(hours) for kind, hours in coordinator.history.hours.items()},
            "snapshot": asdict(coordinator.data),
        },
        TO_REDACT,
    )
