"""Daily sync of Salzburg Netz load profiles into long-term statistics."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import logging
import math
from typing import Any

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
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntry
from homeassistant.const import UnitOfEnergy
from homeassistant.core import CALLBACK_TYPE, Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_track_point_in_utc_time,
    async_track_state_change_event,
    async_track_time_change,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .api import (
    LOCAL_TZ,
    SalzburgNetzApi,
    SalzburgNetzAuthError,
    SalzburgNetzError,
    SalzburgNetzHttpError,
    SalzburgNetzRateLimited,
    parse_profile,
)
from .cost import (
    Caps,
    Timeline,
    add_price,
    cap_usage,
    capped_price,
    caps_as_dict,
    cost_rows,
    entry_at,
    hour_price,
    parse_caps,
    price_factor,
    valid_from_timestamp,
)
from .const import (
    ATTR_BASE_PRICE,
    ATTR_NIGHT_PRICE,
    BACKFILL_CHUNKS_PER_DAY,
    CHUNK_DAYS,
    CONF_API_KEY,
    CONF_CAPS,
    CONF_GPNR,
    CONF_PRICE,
    CONF_PRICE_ENTITY,
    CONF_PRICE_FROM,
    CONF_PRICE_NIGHT,
    CONF_PRICE_RESET,
    CONF_ZP,
    DOMAIN,
    GAP_TRIES,
    HISTORY_DAYS,
    MAX_BLOCK_HOURS,
    RECENT_DAYS,
    RETRIES_PER_DAY,
    RETRY_MINUTES,
    SIGNAL_UPDATED,
    STALE_DAYS,
    SYNC_HOUR,
    SYNC_MINUTE,
)

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
KINDS = {"consumption": "Consumption", "feed_in": "Feed-in"}


def statistic_id(zp: str, kind: str) -> str:
    """e.g. salzburgnetz:consumption_2197186."""
    return f"{DOMAIN}:{kind}_{zp[-7:].lower()}"


COST = "cost"
# Highest believable price per kWh; more means a wrong unit.
MAX_PRICE = 5


def _metadata(stat_id: str, name: str, unit: str = UnitOfEnergy.KILO_WATT_HOUR) -> StatisticMetaData:
    return StatisticMetaData(
        has_sum=True,
        mean_type=StatisticMeanType.NONE,
        name=name,
        source=DOMAIN,
        statistic_id=stat_id,
        unit_class="energy" if unit == UnitOfEnergy.KILO_WATT_HOUR else None,
        unit_of_measurement=unit,
    )


class SalzburgNetzSync:
    """Fetches the profile once a day and writes hourly statistics."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.zp: str = entry.data[CONF_ZP]
        self.api = SalzburgNetzApi(
            async_get_clientsession(hass),
            entry.data[CONF_API_KEY],
            entry.data[CONF_GPNR],
            self.zp,
        )
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}"
        )
        self.hours: dict[str, dict[int, float]] = {k: {} for k in KINDS}
        self.state: dict[str, Any] = {}
        self.status = "waiting for first sync"
        self._running = False
        self._pending: dict[str, int] = {}
        self._unsubs: list = []
        self._unsub_catch_up: CALLBACK_TYPE | None = None
        self._stopped = False
        self._request_refused = False
        self.price_entity: str | None = entry.options.get(CONF_PRICE_ENTITY) or None
        self.prices: Timeline = []
        self.price_problem: str | None = None
        # Caps typed in by the user; those of the price sensor win for the same year.
        self._own_caps: Caps = parse_caps(entry.options.get(CONF_CAPS))
        self._sensor_caps: Caps = {}

    # --- lifecycle -------------------------------------------------------

    async def async_start(self) -> None:
        stored = await self._store.async_load() or {}
        for kind in KINDS:
            self.hours[kind] = {
                int(k): v for k, v in stored.get("hours", {}).get(kind, {}).items()
            }
        self.state = stored.get("state", {})
        # Older versions could store a NaN price, which comes back as None.
        self.prices = [p for p in stored.get("prices", []) if p[1] is not None]
        if self.price_entity:
            self._sensor_caps = parse_caps(stored.get("caps"))
        self._update_status()

        self._unsubs.append(
            async_track_time_change(
                self.hass, self._start_sync, hour=SYNC_HOUR, minute=SYNC_MINUTE, second=0
            )
        )
        self._apply_price_reset()
        if self.price_entity:
            self._forget_typed_price()
            self._unsubs.append(
                async_track_state_change_event(
                    self.hass, [self.price_entity], self._price_event
                )
            )
            if (current := self.hass.states.get(self.price_entity)) is not None:
                await self._price_changed(current)
        else:
            self._apply_typed_price()
        await self._save()
        self.entry.async_create_background_task(
            self.hass, self._repair_statistics(), f"{DOMAIN} check statistics"
        )

        if (blocked := self._blocked_until()) is not None:
            self._schedule_catch_up(blocked + timedelta(minutes=1))
        elif self._due_now():
            # Catch up shortly after start-up (first install, or HA was off at sync time).
            self._schedule_catch_up(dt_util.utcnow() + timedelta(seconds=30))

    @callback
    def async_stop(self) -> None:
        """Stop the timers. Home Assistant cancels a running sync when the entry unloads."""
        self._stopped = True
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self._unsub_catch_up:
            self._unsub_catch_up()
            self._unsub_catch_up = None

    async def async_remove(self) -> None:
        await self._store.async_remove()
        get_instance(self.hass).async_clear_statistics(
            [statistic_id(self.zp, kind) for kind in [*KINDS, COST]]
        )

    def _due_now(self) -> bool:
        now = dt_util.now(LOCAL_TZ)
        today = now.date().isoformat()
        if self.state.get("auth_failed"):
            return True  # a new key was just pasted after the old one was rejected
        if self.state.get("gpnr", self.entry.data[CONF_GPNR]) != self.entry.data[CONF_GPNR]:
            return True  # the customer number was corrected
        if today in (self.state.get("last_sync"), self.state.get("last_attempt")):
            return False
        if not self.state.get("last_sync"):
            return True  # first install
        return (now.hour, now.minute) >= (SYNC_HOUR, SYNC_MINUTE)

    def _blocked_until(self) -> datetime | None:
        """End of the daily limit, or None if requests are allowed."""
        if not (blocked := self.state.get("blocked_until")):
            return None
        until = datetime.fromisoformat(blocked)
        now = dt_util.utcnow()
        if now < until <= now + timedelta(hours=MAX_BLOCK_HOURS):
            return until
        return None

    @callback
    def _schedule_catch_up(self, when: datetime) -> None:
        """Plan one extra run, in place of an earlier planned one."""
        if self._stopped:
            return
        if self._unsub_catch_up:
            self._unsub_catch_up()
        self._unsub_catch_up = async_track_point_in_utc_time(self.hass, self._catch_up, when)

    @callback
    def _catch_up(self, now: datetime) -> None:
        self._unsub_catch_up = None
        if self._due_now() or self._extra_pending():
            self._start_sync(now)

    def _extra_pending(self) -> bool:
        """Today's recent days arrived, but the limit stopped the second request."""
        today = dt_util.now(LOCAL_TZ).date().isoformat()
        return self.state.get("extra_pending") == today == self.state.get("last_sync")

    @callback
    def _start_sync(self, _now: datetime) -> None:
        # Bound to the entry: unloading cancels it and waits for its last save.
        self.entry.async_create_background_task(
            self.hass, self.async_sync(), f"{DOMAIN} sync"
        )

    # --- sync ------------------------------------------------------------

    async def async_sync(self) -> None:
        """Run the daily requests: recent days, plus older history while backfilling."""
        if self._running:
            return
        if (blocked := self._blocked_until()) is not None:
            _LOGGER.info("Salzburg Netz daily limit reached, waiting until %s", blocked)
            return
        self._running = True
        try:
            await self._sync()
        except Exception as err:  # noqa: BLE001 - must show up in the status sensor
            _LOGGER.exception("Salzburg Netz sync failed")
            self._set_error(f"unexpected error: {type(err).__name__}")
        finally:
            self._running = False
            # One write per run, from the oldest hour that changed.
            pending, self._pending = self._pending, {}
            for kind, from_hour in pending.items():
                self._push(kind, from_hour)
            if "consumption" in pending:
                self._push_cost(pending["consumption"])
            self._update_status()
            await self._save()
            async_dispatcher_send(self.hass, SIGNAL_UPDATED.format(self.entry.entry_id))

    async def _sync(self) -> None:
        today = dt_util.now(LOCAL_TZ).date()
        first_run = not self.state.get("last_sync")
        oldest_allowed = today - timedelta(days=HISTORY_DAYS - 1)

        if self._extra_pending():
            await self._sync_extra(oldest_allowed, today)
            return

        # Recent window. On the very first run take a whole chunk, so history starts right away.
        start = today - timedelta(days=(CHUNK_DAYS if first_run else RECENT_DAYS) - 1)
        received = await self._fetch(start, today)
        if received is None:
            self._plan_retry(today)
            return
        self.state.pop("retries", None)
        self.state["last_attempt"] = today.isoformat()
        self.state["gpnr"] = self.entry.data[CONF_GPNR]
        if first_run and not received:
            return  # still a first run tomorrow
        self.state["last_sync"] = today.isoformat()
        if first_run:
            self.state["backfill_before"] = start.isoformat()
            return

        await self._sync_extra(oldest_allowed, today)

    @callback
    def _plan_retry(self, today: date) -> None:
        """Try again a little later, unless the limit or the key was the reason."""
        if self._blocked_until() is not None or self.state.get("auth_failed"):
            return
        day, count = self.state.get("retries", ["", 0])
        count = count if day == today.isoformat() else 0
        if count < RETRIES_PER_DAY:
            self.state["retries"] = [today.isoformat(), count + 1]
            self._schedule_catch_up(dt_util.utcnow() + timedelta(minutes=RETRY_MINUTES))

    async def _sync_extra(self, oldest_allowed: date, today: date) -> None:
        """Holes left by an outage and older history, in turns while both are open."""
        self.state["extra_pending"] = today.isoformat()
        recent = today - timedelta(days=RECENT_DAYS - 1)
        for _ in range(BACKFILL_CHUNKS_PER_DAY):
            missing = self._missing_days(oldest_allowed, recent - timedelta(days=1))
            history_open = self._backfill_before(today) > oldest_allowed
            if missing and not (history_open and self.state.get("last_extra") == "gap"):
                self.state["last_extra"] = "gap"
                done = await self._fetch_gap(missing)
            else:
                self.state["last_extra"] = "history"
                done = await self._fetch_older(oldest_allowed, today)
            if not done:
                break
        if self._blocked_until() is None:
            self.state.pop("extra_pending", None)

    async def _fetch_gap(self, missing: list[date]) -> bool:
        """Request the oldest missing days again. False if the request failed."""
        last = missing[0] + timedelta(days=CHUNK_DAYS - 1)
        wanted = [day for day in missing if day <= last]
        failed = await self._fetch(wanted[0], wanted[-1]) is None
        if failed and not self._request_refused:
            return False
        tries = self.state.setdefault("gap_tries", {})
        still_missing = set(self._missing_days(wanted[0], wanted[-1]))
        # Days after the newest data aren't missing, they just haven't been delivered yet.
        until = self.data_until()
        delivered = until.astimezone(LOCAL_TZ).date() if until else wanted[0]
        for day in wanted:
            if day >= delivered:
                continue
            if day in still_missing:
                tries[day.isoformat()] = tries.get(day.isoformat(), 0) + 1
            else:
                tries.pop(day.isoformat(), None)
        return not failed

    def _backfill_before(self, today: date) -> date:
        return date.fromisoformat(self.state.get("backfill_before", today.isoformat()))

    async def _fetch_older(self, oldest_allowed: date, today: date) -> bool:
        """Request the next older piece of history. False if done or failed."""
        end = self._backfill_before(today) - timedelta(days=1)
        if end < oldest_allowed:
            self.state["backfill_done"] = True
            return False
        self.state.pop("backfill_done", None)
        start = max(end - timedelta(days=CHUNK_DAYS - 1), oldest_allowed)
        # An empty answer doesn't end the history: there may be older data behind it.
        if await self._fetch(start, end) is None:
            return False
        self.state["backfill_before"] = start.isoformat()
        if start <= oldest_allowed:
            self.state["backfill_done"] = True
        return True

    async def _fetch(self, start: date, end: date) -> int | None:
        """Fetch one range and store it. Returns hours received, or None on error."""
        self._request_refused = False
        _LOGGER.debug("Fetching Salzburg Netz profile %s..%s", start, end)
        try:
            payload = await self.api.async_get_profile(start, end)
        except SalzburgNetzRateLimited as err:
            until = dt_util.utcnow() + err.retry_after
            self.state["blocked_until"] = until.isoformat()
            self._schedule_catch_up(until + timedelta(minutes=1))
            self._set_error(f"daily request limit reached, next try after {dt_util.as_local(until):%d.%m. %H:%M}")
            return None
        except SalzburgNetzAuthError:
            self._set_error("API key rejected (expired or deleted?)")
            self.state["auth_failed"] = True
            self.entry.async_start_reauth(self.hass)
            return None
        except SalzburgNetzError as err:
            self._request_refused = isinstance(err, SalzburgNetzHttpError)
            self._set_error(f"request failed: {err}")
            return None

        parsed = parse_profile(payload)
        count = 0
        for kind, hours in parsed.items():
            if not hours:
                continue
            count += len(hours)
            changed = [h for h, v in hours.items() if self.hours[kind].get(h) != v]
            if changed:
                self.hours[kind].update(hours)
                self._pending[kind] = min(changed + [self._pending.get(kind, changed[0])])
        self.state.pop("blocked_until", None)
        self.state.pop("last_error", None)
        self.state.pop("auth_failed", None)
        # The key works (again): a request for a new one is settled.
        for flow in list(self.entry.async_get_active_flows(self.hass, {SOURCE_REAUTH})):
            self.hass.config_entries.flow.async_abort(flow["flow_id"])
        return count

    @callback
    def _push(self, kind: str, from_hour: int) -> None:
        """Write hourly rows from from_hour on, with the running total from the start."""
        stat_id = statistic_id(self.zp, kind)
        name = f"{self.entry.title} {KINDS[kind].lower()}"
        total = 0.0
        rows: list[StatisticData] = []
        for hour in sorted(self.hours[kind]):
            value = self.hours[kind][hour]
            total += value
            if hour >= from_hour:
                rows.append(
                    StatisticData(
                        start=datetime.fromtimestamp(hour, timezone.utc),
                        state=value,
                        sum=round(total, 6),
                    )
                )
        if rows:
            async_add_external_statistics(self.hass, _metadata(stat_id, name), rows)

    # --- cost --------------------------------------------------------------

    @property
    def caps(self) -> Caps:
        return {**self._own_caps, **self._sensor_caps}

    @staticmethod
    def _now_hour() -> float:
        return dt_util.utcnow().replace(minute=0, second=0, microsecond=0).timestamp()

    @property
    def _has_price_source(self) -> bool:
        return bool(self.price_entity) or self.entry.options.get(CONF_PRICE) is not None

    @callback
    def _apply_price_reset(self) -> None:
        """Forget all earlier prices and their costs, once per request in the dialog."""
        reset = self.entry.options.get(CONF_PRICE_RESET)
        if not reset or reset == self.state.get("price_reset"):
            return
        self.state["price_reset"] = reset
        self._forget_typed_price()
        self.prices = []
        self._clear_cost()

    @callback
    def _apply_typed_price(self) -> None:
        """Bring the price typed into the dialog into the timeline."""
        if (cents := self.entry.options.get(CONF_PRICE)) is None:
            self._forget_typed_price()
            return
        night = self.entry.options.get(CONF_PRICE_NIGHT)
        tariff = [round(c / 100, 8) for c in (cents, night) if c is not None]
        start = valid_from_timestamp(
            self.entry.options.get(CONF_PRICE_FROM), self._now_hour(), LOCAL_TZ
        )
        old = self.state.get("typed_price")
        new = [start, *tariff]
        if old == new:
            return
        if old and old[1:] == tariff:
            # Same price, other date: the date was corrected, it isn't a new price. Go
            # back to the prices before it, because a date too early replaced some.
            self.prices = self.state.get("prices_before_typed", [])
        self.state["prices_before_typed"] = [p for p in self.prices if p != new]
        self.prices, _ = add_price(self.prices, start, *tariff)
        self.state["typed_price"] = new

    @callback
    def _forget_typed_price(self) -> None:
        """The prices so far are final; the next typed price is a new one."""
        self.state.pop("typed_price", None)
        self.state.pop("prices_before_typed", None)

    @callback
    def _clear_cost(self) -> None:
        get_instance(self.hass).async_clear_statistics([statistic_id(self.zp, COST)])

    async def _repair_statistics(self) -> None:
        """Compare the recorder with our own data and write what is missing or differs.

        Restores the statistics after the database was lost, and applies a changed
        price or cap, without rewriting years of unchanged rows at every start.
        """
        ids = {statistic_id(self.zp, kind) for kind in [*KINDS, COST]}
        try:
            # Queued writes and deletions must be finished, or we compare with old rows.
            await get_instance(self.hass).async_block_till_done()
            stored = await get_instance(self.hass).async_add_executor_job(
                statistics_during_period,
                self.hass,
                dt_util.utc_from_timestamp(0),
                None,
                ids,
                "hour",
                None,
                {"sum"},
            )
        except Exception:  # noqa: BLE001 - only a check, the daily sync still works
            _LOGGER.exception("Could not read the imported statistics")
            self._push_cost(0)
            return
        if self._stopped:
            return
        in_db = {
            stat_id: {int(row["start"]): row["sum"] for row in rows}
            for stat_id, rows in stored.items()
        }

        def first_difference(stat_id: str, expected: dict[int, float]) -> int | None:
            have = in_db.get(stat_id, {})
            return next(
                (
                    hour
                    for hour, total in expected.items()
                    if have.get(hour) is None or abs(have[hour] - total) > 1e-5
                ),
                None,
            )

        for kind in KINDS:
            total = 0.0
            expected: dict[int, float] = {}
            for hour in sorted(self.hours[kind]):
                total += self.hours[kind][hour]
                expected[hour] = total
            hour = first_difference(statistic_id(self.zp, kind), expected)
            if hour is not None:
                self._push(kind, hour)

        if not self._has_price_source:
            return
        cost_id = statistic_id(self.zp, COST)
        expected = {
            hour: total
            for hour, _, total in cost_rows(
                self.hours["consumption"], self.prices, 0, self.caps, LOCAL_TZ
            )
        }
        if any(h in self.hours["consumption"] and h not in expected for h in in_db.get(cost_id, {})):
            # Costs of hours that no longer have a price: rows can't be deleted one by one.
            self._clear_cost()
            self._push_cost(0)
        elif (hour := first_difference(cost_id, expected)) is not None:
            self._push_cost(hour)

    async def _price_event(self, event: Event[EventStateChangedData]) -> None:
        if not self._stopped and (new := event.data["new_state"]) is not None:
            await self._price_changed(new)

    async def _price_changed(self, state: State) -> None:
        """Record a price and rewrite the cost from the hour it applies."""
        try:
            # Our own price sensor of another metering point: take the price without the
            # discount, because the cap is counted separately here.
            value = float(state.attributes.get(ATTR_BASE_PRICE, state.state))
        except ValueError:
            return  # unavailable / unknown: keep the prices we have
        unit = state.attributes.get("unit_of_measurement")
        factor = price_factor(unit, self.hass.config.currency)
        price = round(value * factor, 8) if factor is not None else math.nan
        # Hourly tariffs can be negative. "not <=" also catches NaN.
        if not abs(price) <= MAX_PRICE:
            self.price_problem = f"{value:g} {unit or ''}".strip()
            _LOGGER.warning(
                "Ignoring implausible electricity price %s from %s",
                self.price_problem,
                self.price_entity,
            )
            self._update_status()
            async_dispatcher_send(self.hass, SIGNAL_UPDATED.format(self.entry.entry_id))
            return
        if self.price_problem:
            self.price_problem = None
            self._update_status()
            async_dispatcher_send(self.hass, SIGNAL_UPDATED.format(self.entry.entry_id))
        start = valid_from_timestamp(
            state.attributes.get("valid_from"), self._now_hour(), LOCAL_TZ
        )
        night = state.attributes.get(ATTR_NIGHT_PRICE) if ATTR_BASE_PRICE in state.attributes else None
        self.prices, changed = add_price(self.prices, start, price, night)
        caps = parse_caps(state.attributes.get("deckel"))
        if caps != self._sensor_caps:
            self._sensor_caps = caps
            changed = 0  # the cap can affect every hour
        if changed is None:
            return
        _LOGGER.info("Electricity price %s from %s", price, dt_util.utc_from_timestamp(changed))
        self._push_cost(changed)
        await self._save()
        async_dispatcher_send(self.hass, SIGNAL_UPDATED.format(self.entry.entry_id))

    @callback
    def _push_cost(self, from_hour: float) -> None:
        if not self.prices or not self._has_price_source:
            return
        rows = [
            StatisticData(start=datetime.fromtimestamp(hour, timezone.utc), state=cost, sum=total)
            for hour, cost, total in cost_rows(
                self.hours["consumption"], self.prices, from_hour, self.caps, LOCAL_TZ
            )
        ]
        if rows:
            async_add_external_statistics(
                self.hass,
                _metadata(
                    statistic_id(self.zp, COST),
                    f"{self.entry.title} cost",
                    self.hass.config.currency,
                ),
                rows,
            )

    def _set_error(self, message: str) -> None:
        _LOGGER.warning("Salzburg Netz: %s", message)
        self.state["last_error"] = message
        self._update_status()

    @callback
    def _update_status(self) -> None:
        until = self.data_until()
        if error := self.state.get("last_error"):
            self.status = error
        elif until is None:
            self.status = (
                "no data received yet"
                if self.state.get("last_attempt")
                else "waiting for first sync"
            )
        elif dt_util.utcnow() - until > timedelta(days=STALE_DAYS):
            self.status = f"no new data since {until.astimezone(LOCAL_TZ):%d.%m.%Y}"
        elif self.price_problem:
            self.status = f"price ignored, check the sensor's unit: {self.price_problem}"
        else:
            self.status = "ok"

    async def _save(self) -> None:
        await self._store.async_save(
            {
                "hours": {
                    kind: {str(h): v for h, v in hours.items()}
                    for kind, hours in self.hours.items()
                },
                "state": self.state,
                "prices": self.prices,
                "caps": caps_as_dict(self._sensor_caps),
            }
        )

    # --- values for the sensors ------------------------------------------

    @property
    def _main_hours(self) -> dict[int, float]:
        """Consumption, or feed-in for a metering point that only feeds in."""
        return self.hours["consumption"] or self.hours["feed_in"]

    @staticmethod
    def _hours_per_day(hours: dict[int, float]) -> dict[date, list[float]]:
        days: dict[date, list[float]] = {}
        for hour, value in hours.items():
            day = datetime.fromtimestamp(hour, LOCAL_TZ).date()
            days.setdefault(day, []).append(value)
        return days

    @staticmethod
    def _day_length(day: date) -> int:
        """Hours of a local day: 24, or 23 / 25 when the clock changes."""
        start = datetime.combine(day, datetime.min.time(), LOCAL_TZ)
        end = datetime.combine(day + timedelta(days=1), datetime.min.time(), LOCAL_TZ)
        return round((end.timestamp() - start.timestamp()) / 3600)

    def _missing_days(self, first: date, last: date) -> list[date]:
        """Incomplete days within our history that are still worth requesting."""
        if (history := self.history_from()) is None:
            return []
        days = self._hours_per_day(self._main_hours)
        tries = self.state.get("gap_tries", {})
        missing = []
        day = max(first, history)
        while day <= last:
            if (
                len(days.get(day, [])) < self._day_length(day)
                and tries.get(day.isoformat(), 0) < GAP_TRIES
            ):
                missing.append(day)
            day += timedelta(days=1)
        return missing

    def last_full_day(self) -> tuple[date, float] | None:
        """Most recent local day with all its hours present."""
        days = self._hours_per_day(self.hours["consumption"])
        for day in sorted(days, reverse=True):
            if len(days[day]) >= self._day_length(day):
                return day, round(sum(days[day]), 3)
        return None

    def current_price(self) -> dict[str, Any] | None:
        """Price per kWh right now, or None without one."""
        now = dt_util.utcnow().timestamp()
        if not self._has_price_source or (entry := entry_at(self.prices, now)) is None:
            return None
        cap = self.cap_status()
        discount = self.caps[dt_util.now(LOCAL_TZ).year][1] if cap and cap["rest"] > 0 else 0.0
        price = hour_price(entry, now, LOCAL_TZ)
        if discount:
            price = capped_price(entry, now, discount, LOCAL_TZ)
        return {
            "price": round(price, 5),
            ATTR_BASE_PRICE: entry[1],
            ATTR_NIGHT_PRICE: entry[2] if len(entry) > 2 else None,
            "im_deckel": bool(discount),
            "valid_from": datetime.fromtimestamp(entry[0], LOCAL_TZ).isoformat(),
            "deckel": caps_as_dict(self.caps),
        }

    def cap_status(self) -> dict[str, Any] | None:
        """How much of this year's price cap is used, or None without a cap."""
        year = dt_util.now(LOCAL_TZ).year
        if year not in self.caps:
            return None
        limit = self.caps[year][0]
        used, reached = cap_usage(self.hours["consumption"], limit, year, LOCAL_TZ)
        return {
            "rest": round(max(0.0, limit - used), 3),
            "verbraucht": used,
            "kontingent": limit,
            "erreicht_am": (
                datetime.fromtimestamp(reached, LOCAL_TZ).isoformat() if reached else None
            ),
        }

    def data_until(self) -> datetime | None:
        if not self._main_hours:
            return None
        return datetime.fromtimestamp(max(self._main_hours) + 3600, timezone.utc)

    def history_from(self) -> date | None:
        if not self._main_hours:
            return None
        return datetime.fromtimestamp(min(self._main_hours), LOCAL_TZ).date()
