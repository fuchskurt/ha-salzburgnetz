"""Config flow for Salzburg Netz."""

from collections.abc import Mapping
import math
import re
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlowWithReload,
)
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.selector import (
    BooleanSelector,
    DateSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
from homeassistant.util import dt as dt_util

from .const import (
    CONF_ADD_PAST,
    CONF_API_KEY,
    CONF_CAP_DISCOUNT,
    CONF_CAP_KWH,
    CONF_CAP_YEAR,
    CONF_CAPS,
    CONF_FIXED_COSTS,
    CONF_GPNR,
    CONF_PAST_PRICES,
    CONF_PRICE,
    CONF_PRICE_ENTITY,
    CONF_PRICE_FROM,
    CONF_PRICE_NIGHT,
    CONF_PRICE_RESET,
    CONF_SUMMER_DISCOUNT,
    CONF_ZP,
    DOMAIN,
    LOCAL_TZ,
)
from .tariff import caps_as_dict, valid_from_timestamp

CONF_NAME = "name"
DEFAULT_NAME = "Salzburg Netz"

# The fields that together describe a price.
PRICE_FIELDS = (
    CONF_PRICE,
    CONF_PRICE_NIGHT,
    CONF_SUMMER_DISCOUNT,
    CONF_FIXED_COSTS,
    CONF_PRICE_FROM,
)


def _check(data: dict[str, Any]) -> dict[str, str]:
    errors: dict[str, str] = {}
    if not re.fullmatch(r"1\d{7}", data[CONF_GPNR]):
        errors[CONF_GPNR] = "invalid_gpnr"
    if not re.fullmatch(r"AT00\w{29}|003\d{7}", data[CONF_ZP]):
        errors[CONF_ZP] = "invalid_zp"
    if len(data[CONF_API_KEY]) < 10:
        errors[CONF_API_KEY] = "invalid_key"
    return errors


def _clean(user_input: dict[str, Any]) -> dict[str, Any]:
    return {
        CONF_NAME: user_input.get(CONF_NAME, "").strip(),
        CONF_API_KEY: user_input[CONF_API_KEY].strip(),
        CONF_GPNR: re.sub(r"\s", "", user_input[CONF_GPNR]),
        CONF_ZP: re.sub(r"\s", "", user_input[CONF_ZP]).upper(),
    }


class SalzburgNetzConfigFlow(ConfigFlow, domain=DOMAIN):
    """Ask for API key, customer number and metering point.

    The key is not tested here on purpose: the API allows only a few requests a
    day, so the first daily sync is the test (its result shows on the Status sensor).
    """

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlowWithReload:
        return SalzburgNetzOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            data = _clean(user_input)
            if not (errors := _check(data)):
                await self.async_set_unique_id(data[CONF_ZP])
                self._abort_if_unique_id_configured()
                # Statistics are named after the last characters of the metering point.
                if any(
                    entry.data[CONF_ZP][-7:].lower() == data[CONF_ZP][-7:].lower()
                    for entry in self._async_current_entries()
                ):
                    return self.async_abort(reason="same_ending")
                title = data.pop(CONF_NAME) or DEFAULT_NAME
                return self.async_create_entry(title=title, data=data)
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_NAME, default=DEFAULT_NAME): str,
                    vol.Required(CONF_API_KEY): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                    vol.Required(CONF_GPNR): str,
                    vol.Required(CONF_ZP): str,
                }
            ),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Paste a new API key (valid for at most two years) or fix the customer number."""
        return await self._update_access("reconfigure", self._get_reconfigure_entry(), user_input)

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        """Salzburg Netz rejected the API key."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._update_access("reauth_confirm", self._get_reauth_entry(), user_input)

    async def _update_access(
        self, step_id: str, entry: ConfigEntry, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            data = _clean({**entry.data, **user_input})
            errors = {k: v for k, v in _check(data).items() if k in user_input}
            if not errors:
                return self.async_update_reload_and_abort(
                    entry, data_updates={k: data[k] for k in (CONF_API_KEY, CONF_GPNR)}
                )
        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_API_KEY): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                    vol.Required(
                        CONF_GPNR, default=(user_input or entry.data)[CONF_GPNR]
                    ): str,
                }
            ),
            errors=errors,
        )


def _number(maximum: float, step: float, unit: str | None = None) -> NumberSelector:
    config = NumberSelectorConfig(min=0, max=maximum, step=step, mode=NumberSelectorMode.BOX)
    if unit:
        config["unit_of_measurement"] = unit
    return NumberSelector(config)


class SalzburgNetzOptionsFlow(OptionsFlowWithReload):
    """Electricity price (typed in or from a sensor) and yearly price cap."""

    def _price_has_date(self, user_input: dict[str, Any]) -> bool:
        """Whether the price says from when it applies, so old costs can be recalculated."""
        if user_input.get(CONF_PRICE) is not None:
            return True
        state = self.hass.states.get(user_input.get(CONF_PRICE_ENTITY) or "")
        valid_from = state.attributes.get("valid_from") if state else None
        return valid_from_timestamp(valid_from, math.nan, LOCAL_TZ) > 0

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        options = self.config_entry.options
        active_caps = (
            caps_as_dict(self.config_entry.runtime_data.pricing.caps)
            if self.config_entry.state is ConfigEntryState.LOADED
            else dict(options.get(CONF_CAPS, {}))
        )
        # Its own sensors can't be the source of its price; those of another meter can.
        own_entities = [
            entity.entity_id
            for entity in er.async_entries_for_config_entry(
                er.async_get(self.hass), self.config_entry.entry_id
            )
        ]
        errors: dict[str, str] = {}
        if user_input is not None:
            price = user_input.get(CONF_PRICE)
            kwh = user_input.get(CONF_CAP_KWH)
            discount = user_input.get(CONF_CAP_DISCOUNT)
            add_past = user_input.get(CONF_ADD_PAST)
            if add_past and (price is None or not user_input.get(CONF_PRICE_FROM)):
                errors[CONF_PRICE if price is None else CONF_PRICE_FROM] = "past_incomplete"
            elif add_past and user_input.get(CONF_PRICE_RESET):
                errors["base"] = "past_and_reset"
            elif add_past and user_input[CONF_PRICE_FROM] >= (
                options.get(CONF_PRICE_FROM) or dt_util.now(LOCAL_TZ).date().isoformat()
            ):
                errors[CONF_PRICE_FROM] = "past_not_earlier"
            elif not add_past and user_input.get(CONF_PRICE_ENTITY) and price is not None:
                errors["base"] = "price_twice"
            elif price is None and user_input.get(CONF_PRICE_NIGHT) is not None:
                errors[CONF_PRICE_NIGHT] = "night_needs_price"
            elif (
                price is None
                and not user_input.get(CONF_PRICE_ENTITY)
                and (user_input.get(CONF_SUMMER_DISCOUNT) or user_input.get(CONF_FIXED_COSTS))
            ):
                errors[CONF_PRICE] = "price_missing"
            elif price is not None and not user_input.get(CONF_PRICE_FROM):
                errors[CONF_PRICE_FROM] = "price_from_missing"
            elif user_input.get(CONF_PRICE_RESET) and not self._price_has_date(user_input):
                errors[CONF_PRICE_RESET] = "reset_needs_date"
            elif bool(kwh) != bool(discount):
                errors["base"] = "cap_incomplete"
            elif discount and price is not None and discount > price:
                errors[CONF_CAP_DISCOUNT] = "discount_too_high"
            elif price is not None and (discount or 0) + (
                user_input.get(CONF_SUMMER_DISCOUNT) or 0
            ) > price:
                errors[CONF_SUMMER_DISCOUNT] = "discount_too_high"
            else:
                # Other years stay, so a new cap doesn't change costs already imported.
                caps = dict(options.get(CONF_CAPS, {}))
                old_sensor = options.get(CONF_PRICE_ENTITY)
                if not add_past and old_sensor and old_sensor != user_input.get(CONF_PRICE_ENTITY):
                    caps = active_caps  # keep the caps that came from that sensor
                year = str(int(user_input[CONF_CAP_YEAR]))
                caps.pop(year, None)
                if kwh and discount:
                    caps[year] = {"kwh": kwh, "rabatt": round(discount / 100, 6)}
                past = list(options.get(CONF_PAST_PRICES, []))
                if add_past:
                    # Everything about the current price stays as it is.
                    entry = {k: user_input[k] for k in PRICE_FIELDS if user_input.get(k)}
                    past = [p for p in past if p[CONF_PRICE_FROM] != entry[CONF_PRICE_FROM]]
                    past.append(entry)
                    return self.async_create_entry(
                        data={**options, CONF_CAPS: caps, CONF_PAST_PRICES: past}
                    )
                data: dict[str, Any] = {
                    CONF_PRICE_ENTITY: user_input.get(CONF_PRICE_ENTITY) or "",
                    CONF_CAPS: caps,
                }
                if not user_input.get(CONF_PRICE_RESET):
                    # A price also replaces everything that would start after it.
                    start = user_input[CONF_PRICE_FROM] if price is not None else "9999"
                    data[CONF_PAST_PRICES] = [p for p in past if p[CONF_PRICE_FROM] < start]
                if price is not None:
                    data[CONF_PRICE] = price
                    data[CONF_PRICE_FROM] = user_input[CONF_PRICE_FROM]
                    if (night := user_input.get(CONF_PRICE_NIGHT)) is not None:
                        data[CONF_PRICE_NIGHT] = night
                for key in (CONF_SUMMER_DISCOUNT, CONF_FIXED_COSTS):
                    if value := user_input.get(key):
                        data[key] = value
                if user_input.get(CONF_PRICE_RESET):
                    data[CONF_PRICE_RESET] = dt_util.utcnow().isoformat()
                elif reset := options.get(CONF_PRICE_RESET):
                    data[CONF_PRICE_RESET] = reset
                return self.async_create_entry(data=data)
            suggested = user_input
        else:
            year = dt_util.now(LOCAL_TZ).year
            suggested = {
                CONF_PRICE: options.get(CONF_PRICE),
                CONF_PRICE_NIGHT: options.get(CONF_PRICE_NIGHT),
                CONF_SUMMER_DISCOUNT: options.get(CONF_SUMMER_DISCOUNT),
                CONF_FIXED_COSTS: options.get(CONF_FIXED_COSTS),
                CONF_PRICE_FROM: options.get(CONF_PRICE_FROM) or f"{year}-01-01",
                CONF_PRICE_ENTITY: options.get(CONF_PRICE_ENTITY) or None,
                CONF_CAP_YEAR: year,
            }
            if cap := active_caps.get(str(year)):
                suggested[CONF_CAP_KWH] = cap["kwh"]
                suggested[CONF_CAP_DISCOUNT] = round(cap["rabatt"] * 100, 4)
        schema = vol.Schema(
            {
                vol.Optional(CONF_PRICE): _number(500, 0.001, "ct/kWh"),
                vol.Optional(CONF_PRICE_NIGHT): _number(500, 0.001, "ct/kWh"),
                vol.Optional(CONF_SUMMER_DISCOUNT): _number(500, 0.001, "ct/kWh"),
                vol.Optional(CONF_FIXED_COSTS): _number(
                    100000, 0.01, self.hass.config.currency
                ),
                vol.Optional(CONF_PRICE_FROM): DateSelector(),
                vol.Optional(CONF_PRICE_ENTITY): EntitySelector(
                    EntitySelectorConfig(domain="sensor", exclude_entities=own_entities)
                ),
                vol.Required(CONF_CAP_YEAR): _number(2100, 1),
                vol.Optional(CONF_CAP_KWH): _number(100000, 1, "kWh"),
                vol.Optional(CONF_CAP_DISCOUNT): _number(500, 0.001, "ct/kWh"),
                vol.Optional(CONF_ADD_PAST, default=False): BooleanSelector(),
                vol.Optional(CONF_PRICE_RESET, default=False): BooleanSelector(),
            }
        )
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(schema, suggested),
            errors=errors,
        )
