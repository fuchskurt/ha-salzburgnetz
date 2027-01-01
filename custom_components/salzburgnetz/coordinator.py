"""Plans the requests, and keeps history, prices, statistics and sensors in step.

One request a day for the recent days, one more for gaps or older history. All work on
years of hours happens in threads; the event loop only coordinates.
"""

import asyncio
from collections.abc import Coroutine
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import logging
from typing import Any

from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntry
from homeassistant.core import (
    CALLBACK_TYPE,
    Event,
    EventStateChangedData,
    HomeAssistant,
    callback,
)
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import (
    async_track_point_in_utc_time,
    async_track_state_change_event,
    async_track_time_change,
)
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

from .api import (
    SalzburgNetzApi,
    SalzburgNetzAuthError,
    SalzburgNetzError,
    SalzburgNetzHttpError,
    SalzburgNetzRateLimited,
)
from .const import (
    BACKFILL_CHUNKS_PER_DAY,
    CHUNK_DAYS,
    CONF_API_KEY,
    CONF_GPNR,
    CONF_ZP,
    COST,
    DOMAIN,
    HISTORY_DAYS,
    KINDS,
    LOCAL_TZ,
    MAX_BLOCK_HOURS,
    RECENT_DAYS,
    RETRY_MINUTES,
    STALE_DAYS,
    SYNC_HOUR,
    SYNC_MINUTE,
)
from .history import History
from .parser import parse_profile
from .pricing import Pricing
from .statistics import StatisticsWriter
from .tariff import Tariff

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1

# All metering points share the daily limit of the account: one request at a time.
REQUEST_LOCK: HassKey[asyncio.Lock] = HassKey(f"{DOMAIN}_request_lock")

type SalzburgNetzConfigEntry = ConfigEntry[SalzburgNetzCoordinator]


@dataclass(frozen=True, slots=True)
class Snapshot:
    """Everything the sensors show, calculated once per change."""

    status: str = "waiting for first sync"
    last_full_day: tuple[date, float] | None = None
    data_until: datetime | None = None
    history_from: date | None = None
    cap: dict[str, Any] | None = None
    price: dict[str, Any] | None = None
    costs: dict[str, float | None] = field(default_factory=dict)
    kinds: list[str] = field(default_factory=list)


def _build_snapshot(
    history: History,
    tariff: Tariff,
    now: datetime,
    error: str | None,
    attempted: bool,
    price_problem: str | None,
) -> Snapshot:
    until = history.data_until()
    if error:
        status = error
    elif until is None:
        status = "no data received yet" if attempted else "waiting for first sync"
    elif now - until > timedelta(days=STALE_DAYS):
        status = f"no new data since {until.astimezone(LOCAL_TZ):%d.%m.%Y}"
    elif price_problem:
        status = f"price ignored, check the sensor's unit: {price_problem}"
    else:
        status = "ok"
    cap = tariff.cap_status(history.consumption, now.timestamp())
    last_full_day = history.last_full_day()
    return Snapshot(
        status=status,
        last_full_day=last_full_day,
        data_until=until,
        history_from=history.history_from(),
        cap=cap,
        price=tariff.current_price(now.timestamp(), cap),
        costs=tariff.cost_summary(
            history.consumption, now.timestamp(), last_full_day[0] if last_full_day else None
        ),
        kinds=[kind for kind in KINDS if history.hours[kind]],
    )


def _store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    return Store(
        hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}", serialize_in_event_loop=False
    )


async def async_remove_data(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete everything that was imported for an entry."""
    await _store(hass, entry.entry_id).async_remove()
    StatisticsWriter(hass, entry).clear([*KINDS, COST])


class SalzburgNetzCoordinator(DataUpdateCoordinator[Snapshot]):
    """One metering point."""

    config_entry: SalzburgNetzConfigEntry

    def __init__(self, hass: HomeAssistant, entry: SalzburgNetzConfigEntry) -> None:
        # No update_interval: the API allows only a few requests, at a fixed time.
        super().__init__(hass, _LOGGER, config_entry=entry, name=f"{DOMAIN} {entry.title}")
        self.data = Snapshot()
        self.zp: str = entry.data[CONF_ZP]
        self.api = SalzburgNetzApi(
            async_get_clientsession(hass),
            entry.data[CONF_API_KEY],
            entry.data[CONF_GPNR],
            self.zp,
        )
        self.statistics = StatisticsWriter(hass, entry)
        self.history = History()
        self.state: dict[str, Any] = {}
        self.pricing = Pricing(entry.options, {}, self.state, hass.config.currency)
        self.syncing = False
        self._store = _store(hass, entry.entry_id)
        self._request_lock = hass.data.setdefault(REQUEST_LOCK, asyncio.Lock())
        self._changed: dict[str, float] = {}
        # Work in threads must not overtake: the newest result has to come last.
        self._save_lock = asyncio.Lock()
        self._snapshot_lock = asyncio.Lock()
        self._cancel_catch_up: CALLBACK_TYPE | None = None
        self._stopped = False
        self._request_refused = False

    # --- lifecycle -------------------------------------------------------

    async def async_start(self) -> None:
        """Load what we have and plan the next request."""
        stored = await self._store.async_load() or {}
        self.history = await self.hass.async_add_executor_job(
            History.from_storage, stored.get("hours", {})
        )
        self.state = stored.get("state", {})
        entry = self.config_entry
        self.pricing = Pricing(entry.options, stored, self.state, self.hass.config.currency)
        if self.pricing.apply_options():
            self.statistics.clear([COST])
        if (entity_id := self.pricing.entity_id) is not None:
            entry.async_on_unload(
                async_track_state_change_event(self.hass, [entity_id], self._price_event)
            )
            if (sensor := self.hass.states.get(entity_id)) is not None:
                self.pricing.update_from(sensor)
        await self._async_save()
        await self._async_refresh_snapshot()

        entry.async_on_unload(self._stop)
        entry.async_on_unload(
            async_track_time_change(
                self.hass, self._start_sync, hour=SYNC_HOUR, minute=SYNC_MINUTE, second=0
            )
        )
        # A new price, the night or a new year can start without new data.
        entry.async_on_unload(
            async_track_time_change(self.hass, self._new_hour, minute=0, second=0)
        )
        self._run(
            self.statistics.async_repair(self.history, self.pricing), "check statistics"
        )
        if (blocked := self._blocked_until()) is not None:
            self._schedule_catch_up(blocked + timedelta(minutes=1))
        elif self._due_now():
            # Catch up shortly after start-up (first install, or HA was off at sync time).
            self._schedule_catch_up(dt_util.utcnow() + timedelta(seconds=30))

    @callback
    def _stop(self) -> None:
        self._stopped = True
        if self._cancel_catch_up:
            self._cancel_catch_up()
            self._cancel_catch_up = None

    @callback
    def _run(self, work: Coroutine[Any, Any, None], name: str) -> None:
        """Run in the background. Unloading the entry cancels it and waits for its end."""
        self.config_entry.async_create_background_task(self.hass, work, f"{DOMAIN} {name}")

    async def _async_finish[T](self, work: Coroutine[Any, Any, T]) -> T:
        """Let short work end even if we are cancelled meanwhile, for example by a reload.

        Otherwise a received answer could get lost, or a file be written after removal.
        """
        task = self.hass.async_create_task(work)
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await asyncio.wait([task])
            raise

    async def _async_save(self) -> None:
        await self._async_finish(self._async_write_file())

    async def _async_write_file(self) -> None:
        async with self._save_lock:
            history, state = self.history.copy(), deepcopy(self.state)
            prices = self.pricing.as_storage()
            data = await self.hass.async_add_executor_job(
                lambda: {"hours": history.as_storage(), "state": state, **prices}
            )
            await self._store.async_save(data)

    async def _async_refresh_snapshot(self) -> None:
        async with self._snapshot_lock:
            self.async_set_updated_data(
                await self.hass.async_add_executor_job(
                    _build_snapshot,
                    self.history.copy(),
                    self.pricing.tariff(),
                    dt_util.utcnow(),
                    self.state.get("last_error"),
                    bool(self.state.get("last_attempt")),
                    self.pricing.problem,
                )
            )

    # --- prices ----------------------------------------------------------

    @callback
    def _price_event(self, event: Event[EventStateChangedData]) -> None:
        if (sensor := event.data["new_state"]) is None:
            return
        problem = self.pricing.problem
        changed = self.pricing.update_from(sensor)
        if self.pricing.problem and self.pricing.problem != problem:
            _LOGGER.warning(
                "Ignoring implausible electricity price %s from %s",
                self.pricing.problem,
                sensor.entity_id,
            )
        if changed is not None or self.pricing.problem != problem:
            self._run(self._async_price_changed(changed), "price")

    async def _async_price_changed(self, changed: float | None) -> None:
        if changed is not None:
            await self._async_save()
        # Sensors first: writing may have to wait for a busy recorder.
        await self._async_refresh_snapshot()
        if changed is not None:
            await self.statistics.async_write(self.history, self.pricing, {COST: changed})

    @callback
    def _new_hour(self, _now: datetime) -> None:
        self._run(self._async_refresh_snapshot(), "new hour")

    # --- planning --------------------------------------------------------

    def _due_now(self) -> bool:
        now = dt_util.now(LOCAL_TZ)
        today = now.date().isoformat()
        if self.state.get("auth_failed"):
            return True  # a new key was just pasted after the old one was rejected
        gpnr = self.config_entry.data[CONF_GPNR]
        if self.state.get("gpnr", gpnr) != gpnr:
            return True  # the customer number was corrected
        if today in (self.state.get("last_sync"), self.state.get("last_attempt")):
            return False
        if not self.state.get("last_sync"):
            return True  # first install
        return (now.hour, now.minute) >= (SYNC_HOUR, SYNC_MINUTE)

    def _extra_pending(self) -> bool:
        """Today's recent days arrived, but the second request is still open."""
        today = dt_util.now(LOCAL_TZ).date().isoformat()
        return self.state.get("extra_pending") == today == self.state.get("last_sync")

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
        if self._cancel_catch_up:
            self._cancel_catch_up()
        self._cancel_catch_up = async_track_point_in_utc_time(self.hass, self._catch_up, when)

    @callback
    def _catch_up(self, now: datetime) -> None:
        self._cancel_catch_up = None
        if self._due_now() or self._extra_pending():
            self._start_sync(now)

    @callback
    def _plan_retry(self, today: date) -> bool:
        """Try again a little later, unless the limit or the key was the reason."""
        if self._blocked_until() is not None or self.state.get("auth_failed"):
            return False
        if (count := self._retries(today)) >= len(RETRY_MINUTES):
            return False
        self.state["retries"] = [today.isoformat(), count + 1]
        self._schedule_catch_up(dt_util.utcnow() + timedelta(minutes=RETRY_MINUTES[count]))
        return True

    def _retries(self, today: date) -> int:
        day, count = self.state.get("retries", ["", 0])
        return count if day == today.isoformat() else 0

    # --- sync ------------------------------------------------------------

    @callback
    def _start_sync(self, _now: datetime) -> None:
        self._run(self.async_sync(), "sync")

    async def async_sync(self) -> None:
        """Run the daily requests, then write and show the result."""
        if self.syncing:
            return
        if (blocked := self._blocked_until()) is not None:
            _LOGGER.info("Salzburg Netz daily limit reached, waiting until %s", blocked)
            return
        self.syncing = True
        try:
            await self._async_request_all()
        except Exception as err:  # noqa: BLE001 - must show up in the status sensor
            _LOGGER.exception("Salzburg Netz sync failed")
            self._set_error(f"unexpected error: {type(err).__name__}")
        finally:
            self.syncing = False
            # Also when cancelled: what was received is kept, and the check at the next
            # start writes its statistics.
            await self._async_save()
        # Sensors first: writing may have to wait for a busy recorder.
        await self._async_refresh_snapshot()
        # One write per run, from the oldest hour that changed.
        changed, self._changed = self._changed, {}
        if changed:
            await self.statistics.async_write(self.history, self.pricing, changed)

    async def _async_request_all(self) -> None:
        today = dt_util.now(LOCAL_TZ).date()
        first_run = not self.state.get("last_sync")
        if self._extra_pending():
            await self._async_request_extra(today)
            return

        # Recent window. On the very first run take a whole chunk, so history starts right away.
        start = today - timedelta(days=(CHUNK_DAYS if first_run else RECENT_DAYS) - 1)
        received = await self._async_fetch(start, today)
        if received is None:
            self._plan_retry(today)
            return
        self.state.pop("retries", None)
        self.state["last_attempt"] = today.isoformat()
        self.state["gpnr"] = self.config_entry.data[CONF_GPNR]
        if first_run and not received:
            return  # still a first run tomorrow
        self.state["last_sync"] = today.isoformat()
        if first_run:
            self.state["backfill_before"] = start.isoformat()
            return
        await self._async_request_extra(today)

    async def _async_request_extra(self, today: date) -> None:
        """Holes left by an outage and older history, in turns while both are open."""
        self.state["extra_pending"] = today.isoformat()
        oldest_allowed = today - timedelta(days=HISTORY_DAYS - 1)
        for _ in range(BACKFILL_CHUNKS_PER_DAY):
            missing = await self._async_missing_days(
                oldest_allowed, today - timedelta(days=RECENT_DAYS)
            )
            previous = self.state.get("last_extra")
            history_open = self._backfill_before(today) > oldest_allowed
            if missing and not (history_open and previous == "gap"):
                self.state["last_extra"] = "gap"
                done = await self._async_fetch_gap(missing)
            else:
                self.state["last_extra"] = "history"
                done = await self._async_fetch_older(oldest_allowed, today)
            if not done:
                if self.state.get("last_error") and self._plan_retry(today):
                    self.state["last_extra"] = previous  # the same request again
                    return
                break
        if self._blocked_until() is None:
            self.state.pop("extra_pending", None)

    async def _async_missing_days(self, first: date, last: date) -> list[date]:
        return await self.hass.async_add_executor_job(
            self.history.copy().missing_days,
            first,
            last,
            dict(self.state.get("gap_tries", {})),
        )

    async def _async_fetch_gap(self, missing: list[date]) -> bool:
        """Request the oldest missing days again. False if the request failed."""
        last = missing[0] + timedelta(days=CHUNK_DAYS - 1)
        wanted = [day for day in missing if day <= last]
        failed = await self._async_fetch(wanted[0], wanted[-1]) is None
        today = dt_util.now(LOCAL_TZ).date()
        if failed and (not self._request_refused or self._retries(today) < len(RETRY_MINUTES)):
            return False  # only a refusal that lasts all day counts as a try
        still_missing = set(await self._async_missing_days(wanted[0], wanted[-1]))
        # Days after the newest data aren't missing, they just haven't been delivered yet.
        until = self.history.data_until()
        delivered = until.astimezone(LOCAL_TZ).date() if until else wanted[0]
        tries = self.state.setdefault("gap_tries", {})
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

    async def _async_fetch_older(self, oldest_allowed: date, today: date) -> bool:
        """Request the next older piece of history. False if done or failed."""
        end = self._backfill_before(today) - timedelta(days=1)
        if end < oldest_allowed:
            self.state["backfill_done"] = True
            return False
        self.state.pop("backfill_done", None)
        start = max(end - timedelta(days=CHUNK_DAYS - 1), oldest_allowed)
        # An empty answer doesn't end the history: there may be older data behind it.
        if await self._async_fetch(start, end) is None:
            return False
        self.state["backfill_before"] = start.isoformat()
        if start <= oldest_allowed:
            self.state["backfill_done"] = True
        return True

    async def _async_fetch(self, start: date, end: date) -> int | None:
        """Fetch one range and store it. Returns hours received, or None on error."""
        self._request_refused = False
        _LOGGER.debug("Fetching Salzburg Netz profile %s..%s", start, end)
        try:
            async with self._request_lock:
                payload = await self.api.async_get_profile(start, end)
        except SalzburgNetzRateLimited as err:
            until = dt_util.utcnow() + err.retry_after
            self.state["blocked_until"] = until.isoformat()
            self._schedule_catch_up(until + timedelta(minutes=1))
            self._set_error(
                "daily request limit reached, next try after "
                f"{dt_util.as_local(until):%d.%m. %H:%M}"
            )
            return None
        except SalzburgNetzAuthError:
            self._set_error("API key rejected (expired or deleted?)")
            self.state["auth_failed"] = True
            self.config_entry.async_start_reauth(self.hass)
            return None
        except SalzburgNetzError as err:
            self._request_refused = isinstance(err, SalzburgNetzHttpError)
            self._set_error(f"request failed: {err}")
            return None

        count = await self._async_finish(self._async_take_over(payload))
        for key in ("blocked_until", "last_error", "auth_failed"):
            self.state.pop(key, None)
        # The key works (again): a request for a new one is settled.
        for flow in list(self.config_entry.async_get_active_flows(self.hass, {SOURCE_REAUTH})):
            self.hass.config_entries.flow.async_abort(flow["flow_id"])
        return count

    async def _async_take_over(self, payload: Any) -> int:
        received = await self.hass.async_add_executor_job(parse_profile, payload)
        count, changed = self.history.merge(received)
        for kind, hour in changed.items():
            self._changed[kind] = min(hour, self._changed.get(kind, hour))
        return count

    @callback
    def _set_error(self, message: str) -> None:
        _LOGGER.warning("Salzburg Netz: %s", message)
        self.state["last_error"] = message
