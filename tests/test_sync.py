"""The daily sync over many days, against a fake API and a real recorder."""

import asyncio
from datetime import date, datetime, timedelta
import json
import threading
import time
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.salzburgnetz.api import (
    SalzburgNetzApi,
    SalzburgNetzAuthError,
    SalzburgNetzError,
    SalzburgNetzHttpError,
    SalzburgNetzRateLimited,
)
from custom_components.salzburgnetz.const import LOCAL_TZ
from custom_components.salzburgnetz.diagnostics import (
    async_get_config_entry_diagnostics,
)
from custom_components.salzburgnetz.history import History
from custom_components.salzburgnetz.parser import parse_profile
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import (
    async_list_statistic_ids,
    clear_statistics,
    statistics_during_period,
)
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

ZP = "AT0040000000000000000000002197186"
STATUS = "sensor.zuhause_sync_status"
DAY1 = date(2026, 3, 1)
CONSUMPTION = "salzburgnetz:consumption_2197186"
COST = "salzburgnetz:cost_2197186"


class FakeApi:
    """One row per hour with 1 kWh, up to `until`; `fail` maps a date to an error."""

    def __init__(self, freezer):
        self.freezer = freezer
        self.requests = []
        self.fail = {}
        self.delay_days = 1
        self.first_day = date(2000, 1, 1)
        self.empty = None
        self.hold = None
        self.obis = "1-1:1.9.0"
        self.holes = lambda day: False
        self.refuse = None

    async def get(self, _api, start, end):
        now = dt_util.now(LOCAL_TZ)
        self.requests.append((now, start, end))
        self.freezer.tick(1)  # answers take a moment
        if self.hold:
            await self.hold.wait()
        if error := self.fail.get(now.date()):
            raise error
        if self.refuse and (error := self.refuse(start, end)):
            raise error
        if self.empty and self.empty(start, end):
            return []
        last = min(end, now.date() - timedelta(days=self.delay_days))
        rows = []
        day = max(start, self.first_day)
        while day <= last:
            t = datetime.combine(day, datetime.min.time(), LOCAL_TZ).timestamp()
            stop = datetime.combine(
                day + timedelta(days=1), datetime.min.time(), LOCAL_TZ
            ).timestamp()
            if self.holes(day):
                t += 3600
            while t < stop:
                local = datetime.fromtimestamp(t, LOCAL_TZ)
                offset = local.utcoffset() // timedelta(hours=1)
                rows.append(
                    {"Datum": f"{day:%d.%m.%Y}", "Uhrzeit": f"{local:%H:%M}", "UTC": f"+{offset}", "Wert": "1", "OBIS": self.obis}
                )
                t += 3600
            day += timedelta(days=1)
        return rows

    def on(self, day):
        return [r for r in self.requests if r[0].date() == day]


@pytest.fixture
def api(freezer):
    fake = FakeApi(freezer)

    async def get(self, start, end):
        return await fake.get(self, start, end)

    with patch.object(SalzburgNetzApi, "async_get_profile", get):
        yield fake


@pytest.fixture
def no_statistics():
    """Skip writing statistics, for tests that only look at the sync itself."""
    with patch("custom_components.salzburgnetz.statistics.async_add_external_statistics"):
        yield


@pytest.fixture
async def entry(recorder_mock, enable_custom_integrations, hass, freezer, api):
    await hass.config.async_set_time_zone("Europe/Vienna")
    await hass.config.async_update(currency="EUR")
    freezer.move_to(datetime(2026, 3, 1, 9, 0, tzinfo=LOCAL_TZ))
    entry = MockConfigEntry(
        domain="salzburgnetz",
        title="Zuhause",
        unique_id=ZP,
        data={"api_key": "x" * 20, "gpnr": "12345678", "zp": ZP},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    yield entry
    if hass.config_entries.async_get_entry(entry.entry_id):
        await hass.config_entries.async_unload(entry.entry_id)


async def go(hass, freezer, when):
    freezer.move_to(when)
    async_fire_time_changed(hass, when)
    await hass.async_block_till_done(wait_background_tasks=True)


async def start(hass, freezer):
    """The catch-up 30 seconds after the first start."""
    await go(hass, freezer, datetime(2026, 3, 1, 9, 1, tzinfo=LOCAL_TZ))


async def days(hass, freezer, first, last, failing=()):
    """Run the daily sync, and the minutes after it, for each day."""
    day = first
    while day <= last:
        noon = datetime.combine(day, datetime.min.time(), LOCAL_TZ)
        await go(hass, freezer, noon.replace(hour=11, minute=40, second=0, microsecond=600000))
        await go(hass, freezer, noon.replace(hour=11, minute=45))
        for hour in (12, 13, 14) if day in failing else ():
            await go(hass, freezer, noon.replace(hour=hour))
        day += timedelta(days=1)


def missing(entry, until):
    """Days without 24 (23, 25) hours, from the start of the history."""
    history = entry.runtime_data.history
    return history.missing_days(history.history_from(), until, {})


async def stored(hass, stat_id):
    await async_wait_recording_done(hass)
    rows = await get_instance(hass).async_add_executor_job(
        statistics_during_period, hass, dt_util.utc_from_timestamp(0), None,
        {stat_id}, "hour", None, {"sum"},
    )  # fmt: skip
    return [r["sum"] for r in rows.get(stat_id, [])]


@pytest.mark.usefixtures("no_statistics")
async def test_normal_days(recorder_mock, hass, freezer, entry, api):
    await start(hass, freezer)
    assert [(s, e) for _, s, e in api.requests] == [(date(2025, 12, 2), DAY1)]
    await days(hass, freezer, DAY1, date(2026, 3, 20))
    assert len(api.on(DAY1)) == 3  # first download, then the normal run at 11:40
    assert all(len(api.on(date(2026, 3, d))) <= 2 for d in range(2, 21))
    assert entry.runtime_data.state["backfill_done"]
    assert hass.states.get(STATUS).state == "ok"
    assert missing(entry, date(2026, 3, 19)) == []


async def test_sums_after_older_history_arrives(recorder_mock, hass, freezer, entry, api):
    """Older hours shift the running total of all later ones."""
    api.first_day = date(2025, 11, 20)
    await start(hass, freezer)
    await days(hass, freezer, date(2026, 3, 2), date(2026, 3, 2))
    sums = await stored(hass, CONSUMPTION)
    assert sums == [float(i + 1) for i in range(102 * 24)]


@pytest.mark.parametrize("error", [SalzburgNetzError("HTTP 502"), RuntimeError("boom")])
@pytest.mark.usefixtures("no_statistics")
async def test_long_outage_is_filled_in(recorder_mock, hass, freezer, entry, api, error):
    await start(hass, freezer)
    for i in range(1, 31):
        api.fail[DAY1 + timedelta(days=i)] = error
    await days(hass, freezer, date(2026, 3, 2), date(2026, 3, 31), api.fail)
    assert "HTTP 502" in hass.states.get(STATUS).state or "RuntimeError" in hass.states.get(STATUS).state
    await days(hass, freezer, date(2026, 4, 1), date(2026, 4, 1))
    assert missing(entry, date(2026, 3, 31)) == []
    assert len(api.on(date(2026, 4, 1))) == 2


@pytest.mark.usefixtures("no_statistics")
async def test_real_gap_is_not_requested_forever(recorder_mock, hass, freezer, entry, api):
    """A hole the API can't fill is tried three times, then the history continues."""
    hole = date(2025, 11, 1)
    api.empty = lambda s, e: s <= hole <= e
    await start(hass, freezer)
    await days(hass, freezer, date(2026, 3, 2), date(2026, 3, 25))
    assert sum(s <= hole <= e for _, s, e in api.requests) <= 4
    # One empty answer doesn't end the history.
    assert entry.runtime_data.history.history_from() < date(2023, 4, 1)
    assert entry.runtime_data.state["backfill_done"]


@pytest.mark.usefixtures("no_statistics")
async def test_one_empty_answer_is_repaired(recorder_mock, hass, freezer, entry, api):
    api.empty = lambda s, e: len(api.requests) == 3
    await start(hass, freezer)
    await days(hass, freezer, date(2026, 3, 2), date(2026, 3, 25))
    assert missing(entry, date(2026, 3, 24)) == []


@pytest.mark.usefixtures("no_statistics")
async def test_meter_younger_than_three_years(recorder_mock, hass, freezer, entry, api):
    api.first_day = date(2026, 1, 15)
    await start(hass, freezer)
    await days(hass, freezer, date(2026, 3, 2), date(2026, 3, 20))
    assert entry.runtime_data.history.history_from() == api.first_day
    assert entry.runtime_data.state["backfill_done"]
    assert len(api.on(date(2026, 3, 20))) == 1


@pytest.mark.usefixtures("no_statistics")
async def test_rate_limit_continues_right_after_the_block(recorder_mock, hass, freezer, entry, api):
    await start(hass, freezer)
    day = date(2026, 3, 2)
    api.fail[day] = SalzburgNetzRateLimited(timedelta(hours=24))
    await days(hass, freezer, day, day)
    assert len(api.on(day)) == 1
    assert "daily request limit" in hass.states.get(STATUS).state
    # A restart in between keeps the block and the planned run.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await days(hass, freezer, date(2026, 3, 3), date(2026, 3, 3))
    assert len(api.on(date(2026, 3, 3))) == 2
    assert hass.states.get(STATUS).state == "ok"


@pytest.mark.usefixtures("no_statistics")
async def test_endless_block_from_older_version_is_ignored(recorder_mock, hass, freezer, entry, api):
    await start(hass, freezer)
    entry.runtime_data.state["blocked_until"] = "2036-01-01T00:00:00+00:00"
    await days(hass, freezer, date(2026, 3, 2), date(2026, 3, 2))
    assert len(api.on(date(2026, 3, 2))) == 2


@pytest.mark.usefixtures("no_statistics")
async def test_status_without_data(recorder_mock, hass, freezer, entry, api):
    assert hass.states.get(STATUS).state == "waiting for first sync"
    api.empty = lambda s, e: True
    await start(hass, freezer)
    assert hass.states.get(STATUS).state == "no data received yet"
    api.empty = None
    await days(hass, freezer, date(2026, 3, 2), date(2026, 3, 2))
    assert hass.states.get(STATUS).state == "ok"
    api.delay_days = 30
    await days(hass, freezer, date(2026, 3, 3), date(2026, 3, 7))
    assert hass.states.get(STATUS).state == "no new data since 02.03.2026"


async def test_reload_and_removal_during_a_request(
    recorder_mock, hass, hass_storage, freezer, entry, api
):
    api.hold = asyncio.Event()
    when = datetime(2026, 3, 1, 9, 1, tzinfo=LOCAL_TZ)
    freezer.move_to(when)
    async_fire_time_changed(hass, when)
    await hass.async_block_till_done()
    assert len(api.requests) == 1
    old = entry.runtime_data
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert not old.syncing and entry.runtime_data is not old

    when += timedelta(minutes=2)
    freezer.move_to(when)
    async_fire_time_changed(hass, when)
    await hass.async_block_till_done()
    assert len(api.requests) == 2
    await hass.config_entries.async_remove(entry.entry_id)
    api.hold.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert f"salzburgnetz.{entry.entry_id}" not in hass_storage
    assert await stored(hass, CONSUMPTION) == []


async def test_statistics_are_restored(recorder_mock, hass, freezer, entry, api):
    await start(hass, freezer)
    before = await stored(hass, CONSUMPTION)
    assert len(before) == 89 * 24
    get_instance(hass).async_clear_statistics([CONSUMPTION])
    assert await stored(hass, CONSUMPTION) == []
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert await stored(hass, CONSUMPTION) == before
    # Nothing to do: nothing is written.
    with patch("custom_components.salzburgnetz.statistics.async_add_external_statistics") as write:
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert not write.called


async def options(hass, entry, **values):
    form = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        form["flow_id"], {"cap_year": 2026, **values}
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_price_corrections(recorder_mock, hass, freezer, entry, api):
    await start(hass, freezer)
    await options(hass, entry, price=20, price_from="2026-02-01")
    assert len(await stored(hass, COST)) == 28 * 24

    # Same price with a later date: the date was wrong, earlier costs disappear.
    await options(hass, entry, price=20, price_from="2026-02-15")
    costs = await stored(hass, COST)
    assert len(costs) == 14 * 24 and costs[0] == pytest.approx(0.2)

    # A new price leaves the earlier hours alone.
    await options(hass, entry, price=30, price_from="2026-02-28")
    costs = await stored(hass, COST)
    assert costs[-1] == pytest.approx(13 * 24 * 0.2 + 24 * 0.3)

    # Without a price, imported costs stay and nothing is added.
    await options(hass, entry)
    await days(hass, freezer, date(2026, 3, 2), date(2026, 3, 2))
    assert await stored(hass, COST) == costs

    # Starting over forgets the earlier prices, once.
    await options(hass, entry, price=10, price_from="2026-02-28", price_reset=True)
    assert len(await stored(hass, COST)) == 48
    await options(hass, entry, price=40, price_from="2026-03-01")
    costs = await stored(hass, COST)
    assert costs[-1] == pytest.approx(24 * 0.1 + 24 * 0.4)


@pytest.mark.parametrize(
    ("value", "unit", "price"),
    [("30.5", "ct/kWh", 0.305), ("85", "EUR/MWh", 0.085), ("-0.02", "EUR/kWh", -0.02),
     ("30.5", "EUR/kWh", None), ("nan", "EUR/kWh", None), ("21", "°C", None)],
)  # fmt: skip
async def test_price_sensor_units(recorder_mock, hass, freezer, entry, api, value, unit, price):
    await start(hass, freezer)
    hass.states.async_set("sensor.price", value, {"unit_of_measurement": unit, "valid_from": "2026-02-28"})
    await options(hass, entry, price_entity="sensor.price")
    costs = await stored(hass, COST)
    problem = hass.states.get(STATUS).attributes["price_problem"]
    if price is None:
        assert costs == [] and problem
    else:
        assert costs[0] == pytest.approx(price) and problem is None


@pytest.mark.usefixtures("no_statistics")
async def test_rejected_key(recorder_mock, hass, freezer, entry, api):
    await start(hass, freezer)
    api.fail[date(2026, 3, 2)] = SalzburgNetzAuthError("HTTP 401")
    await days(hass, freezer, date(2026, 3, 2), date(2026, 3, 2))
    assert "API key rejected" in hass.states.get(STATUS).state
    (flow,) = hass.config_entries.flow.async_progress()
    assert flow["step_id"] == "reauth_confirm"

    api.fail.clear()
    result = await hass.config_entries.flow.async_configure(
        flow["flow_id"], {"api_key": "y" * 20, "gpnr": "12345678"}
    )
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done(wait_background_tasks=True)
    await go(hass, freezer, datetime(2026, 3, 2, 11, 50, tzinfo=LOCAL_TZ))
    assert entry.data["api_key"] == "y" * 20
    assert hass.states.get(STATUS).state == "ok"
    assert not hass.config_entries.flow.async_progress()


@pytest.mark.usefixtures("no_statistics")
async def test_reconfigure_settles_rejected_key(recorder_mock, hass, freezer, entry, api):
    """Key and customer number via Reconfigure; the open request for a key closes."""
    await start(hass, freezer)
    api.fail[date(2026, 3, 2)] = SalzburgNetzAuthError("HTTP 401")
    await days(hass, freezer, date(2026, 3, 2), date(2026, 3, 2))
    api.fail.clear()
    form = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], {"api_key": "z" * 20, "gpnr": "2"}
    )
    assert result["errors"] == {"gpnr": "invalid_gpnr"}
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], {"api_key": "z" * 20, "gpnr": "1 765 4321"}
    )
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.data["gpnr"] == "17654321"
    await go(hass, freezer, datetime(2026, 3, 2, 11, 50, tzinfo=LOCAL_TZ))
    assert hass.states.get(STATUS).state == "ok"
    assert not hass.config_entries.flow.async_progress()


@pytest.mark.usefixtures("no_statistics")
async def test_corrected_customer_number_downloads_again(recorder_mock, hass, freezer, entry, api):
    api.empty = lambda s, e: True
    await start(hass, freezer)
    api.empty = None
    hass.config_entries.async_update_entry(entry, data={**entry.data, "gpnr": "17654321"})
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await go(hass, freezer, datetime(2026, 3, 1, 9, 5, tzinfo=LOCAL_TZ))
    assert hass.states.get(STATUS).state == "ok"


async def test_setup_form_has_neutral_name(recorder_mock, hass, entry):
    form = await hass.config_entries.flow.async_init("salzburgnetz", context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"],
        {"api_key": "x" * 20, "gpnr": "12345678", "zp": ZP[:-1] + "7"},
    )
    assert result["title"] == "Salzburg Netz"


N = pytest.mark.usefixtures("no_statistics")


@N
async def test_late_delivery_is_not_given_up(recorder_mock, hass, freezer, entry, api):
    """Nothing new for five weeks, then everything at once."""
    await start(hass, freezer)
    for i in range(36):
        day = date(2026, 3, 2) + timedelta(days=i)
        api.delay_days = 1 + i
        await days(hass, freezer, day, day)
    api.delay_days = 1
    await days(hass, freezer, date(2026, 4, 7), date(2026, 4, 12))
    assert missing(entry, date(2026, 4, 11)) == []


@N
async def test_history_arrives_despite_regular_holes(recorder_mock, hass, freezer, entry, api):
    api.holes = lambda day: day.toordinal() % 3 == 0
    await start(hass, freezer)
    await days(hass, freezer, date(2026, 3, 2), date(2026, 4, 5))
    assert entry.runtime_data.state["backfill_done"]
    assert all(len(api.on(date(2026, 3, d))) <= 2 for d in range(2, 32))


@N
async def test_refused_gap_is_given_up(recorder_mock, hass, freezer, entry, api):
    hole = date(2026, 1, 10)
    api.holes = lambda day: day == hole
    await start(hass, freezer)
    api.refuse = lambda s, e: SalzburgNetzHttpError("HTTP 404") if s == e == hole else None
    every_day = [date(2026, 3, d) for d in range(2, 26)]
    await days(hass, freezer, every_day[0], every_day[-1], every_day)
    asked = [when.date() for when, s, e in api.requests if s == e == hole]
    assert len(set(asked)) == 3 and len(asked) == 12  # 3 days with 4 tries each
    assert entry.runtime_data.state["backfill_done"]
    assert hass.states.get(STATUS).state == "ok"


@N
async def test_feed_in_only(recorder_mock, hass, freezer, entry, api):
    api.obis = "1-1:2.9.0"
    await start(hass, freezer)
    await days(hass, freezer, date(2026, 3, 2), date(2026, 3, 2))
    assert hass.states.get(STATUS).state == "ok"
    assert hass.states.get(STATUS).attributes["history_from"]


@N
async def test_short_limit_on_second_request(recorder_mock, hass, freezer, entry, api):
    """Only the second request is repeated, after the block."""
    await start(hass, freezer)
    day = date(2026, 3, 2)
    limit = SalzburgNetzRateLimited(timedelta(hours=2))
    api.refuse = lambda s, e: limit if e < date(2026, 2, 1) else None
    await days(hass, freezer, day, day)
    assert len(api.on(day)) == 2
    api.refuse = None
    await go(hass, freezer, datetime(2026, 3, 2, 13, 42, tzinfo=LOCAL_TZ))
    assert len(api.on(day)) == 3 and api.on(day)[2][1:] == api.on(day)[1][1:]
    assert hass.states.get(STATUS).state == "ok"
    await go(hass, freezer, datetime(2026, 3, 2, 18, 0, tzinfo=LOCAL_TZ))
    assert len(api.on(day)) == 3


@pytest.mark.parametrize("persistent_database", [True])
async def test_reset_with_database_file(recorder_mock, hass, freezer, entry, api):
    """Deleting and rewriting happen in order, also with a real file."""
    await start(hass, freezer)
    await options(hass, entry, price=20, price_from="2025-01-01")
    costs = await stored(hass, COST)
    assert len(costs) == 89 * 24
    await options(hass, entry, price=20, price_from="2025-01-01", price_reset=True)
    assert await stored(hass, COST) == costs


async def test_from_sensor_to_typed_price(recorder_mock, hass, freezer, entry, api):
    """Costs and caps that came from the sensor stay."""
    await start(hass, freezer)
    hass.states.async_set(
        "sensor.price",
        "0.3",
        {"valid_from": "2025-12-02", "deckel": {"2025": {"kwh": 500, "rabatt": 0.1}}},
    )
    await options(hass, entry, price_entity="sensor.price")
    costs = await stored(hass, COST)
    assert costs[-1] == pytest.approx(89 * 24 * 0.3 - 50)
    await options(hass, entry, price=30, price_from="2026-02-01")
    assert await stored(hass, COST) == costs


async def test_date_typed_too_early(recorder_mock, hass, freezer, entry, api):
    """Correcting the date brings back the price it had replaced."""
    await start(hass, freezer)
    await options(hass, entry, price=20, price_from="2026-01-01")
    await options(hass, entry, price=30, price_from="2025-02-15")
    await options(hass, entry, price=30, price_from="2026-02-15")
    costs = await stored(hass, COST)
    assert costs[-1] == pytest.approx(45 * 24 * 0.2 + 14 * 24 * 0.3)


async def test_reset_needs_a_date(recorder_mock, hass, freezer, entry, api):
    hass.states.async_set("sensor.price", "0.3")
    for source in ({}, {"price_entity": "sensor.price"}):
        form = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            form["flow_id"], {"cap_year": 2026, "price_reset": True, **source}
        )
        assert result["errors"] == {"price_reset": "reset_needs_date"}


async def test_night_price_in_dialog(recorder_mock, hass, freezer, entry, api):
    """Boiler tariff: day and night price, added later and corrected."""
    await start(hass, freezer)
    form = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        form["flow_id"], {"cap_year": 2026, "price_night": 20}
    )
    assert result["errors"] == {"price_night": "night_needs_price"}

    price = {"price": 30, "price_from": "2026-02-01"}
    await options(hass, entry, **price)
    await options(hass, entry, **price, price_night=20)
    costs = await stored(hass, COST)
    assert costs[-1] == pytest.approx(28 * (16 * 0.3 + 8 * 0.2))

    sensor = "sensor.zuhause_current_electricity_price"
    assert float(hass.states.get(sensor).state) == 0.3
    await go(hass, freezer, datetime(2026, 3, 1, 22, 0, tzinfo=LOCAL_TZ))
    assert float(hass.states.get(sensor).state) == 0.2
    await go(hass, freezer, datetime(2026, 3, 2, 6, 0, tzinfo=LOCAL_TZ))
    assert float(hass.states.get(sensor).state) == 0.3

    # Only the start date is corrected.
    await options(hass, entry, price=30, price_night=20, price_from="2026-02-15")
    # Before it, the price that was there first applies again.
    costs = await stored(hass, COST)
    assert costs[-1] == pytest.approx(14 * 24 * 0.3 + 14 * (16 * 0.3 + 8 * 0.2))

    # A plain restart changes nothing.
    with patch("custom_components.salzburgnetz.statistics.async_add_external_statistics") as write:
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    assert not write.called


async def test_corrections_never_lose_costs(recorder_mock, hass, freezer, entry, api):
    """20 ct from 1 February, then 30 ct from the 15th, with wrong dates in between."""
    await start(hass, freezer)
    right = pytest.approx(14 * 24 * 0.2 + 14 * 24 * 0.3)
    for first in (20, 21):  # date forgotten / typed correctly, changed and changed back
        await options(hass, entry, price=20, price_from="2026-02-01", price_reset=True)
        if first == 21:
            await options(hass, entry, price=30, price_from="2026-02-15")
        await options(hass, entry, price=30, price_from="2026-02-01")
        await options(hass, entry, price=30, price_from="2026-02-15")
        assert (await stored(hass, COST))[-1] == right


@N
async def test_refused_request_is_repeated_soon(recorder_mock, hass, freezer, entry, api):
    refusal = SalzburgNetzHttpError("HTTP 400: falsche Struktur")
    api.refuse = lambda s, e: refusal if len(api.requests) == 1 else None
    await start(hass, freezer)
    assert hass.states.get(STATUS).state == "request failed: HTTP 400: falsche Struktur"
    await go(hass, freezer, datetime(2026, 3, 1, 9, 12, tzinfo=LOCAL_TZ))
    assert hass.states.get(STATUS).state == "ok"
    assert len(api.requests) == 2

    # Not for ever: the daily run and three more.
    api.refuse = lambda s, e: refusal
    day = date(2026, 3, 2)
    for hour in range(11, 24):
        for minute in (40, 55):
            await go(hass, freezer, datetime(2026, 3, 2, hour, minute, tzinfo=LOCAL_TZ))
    assert len(api.on(day)) == 4


async def test_newest_result_wins(recorder_mock, hass, freezer, entry, api):
    """Overlapping work in threads: sensors, file and costs show the last state."""
    await start(hass, freezer)
    await options(hass, entry, price=20, price_from="2026-02-01")
    coordinator = entry.runtime_data
    for cents in range(21, 41):
        hass.states.async_set("sensor.price", str(cents / 100), {"valid_from": "2026-02-01"})
        changed = coordinator.pricing.update_from(hass.states.get("sensor.price"))
        hass.async_create_task(coordinator._async_price_changed(changed))
        await asyncio.sleep(0)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert float(hass.states.get("sensor.zuhause_current_electricity_price").state) == 0.4
    assert (await coordinator._store.async_load())["prices"][-1][1] == 0.4
    assert (await stored(hass, COST))[-1] == pytest.approx(28 * 24 * 0.4)


async def test_diagnostics_hide_personal_data(recorder_mock, hass, freezer, entry, api):
    await start(hass, freezer)
    result = json.dumps(await async_get_config_entry_diagnostics(hass, entry), default=str)
    assert '"consumption": 2136' in result
    for secret in (ZP, entry.data["api_key"], entry.data["gpnr"]):
        assert secret not in result


async def test_fixed_costs_and_summer_discount_in_dialog(
    recorder_mock, hass, freezer, entry, api
):
    form = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        form["flow_id"], {"cap_year": 2026, "fixed_costs": 100}
    )
    assert result["errors"] == {"price": "price_missing"}

    await start(hass, freezer)
    price = {"price": 30, "price_from": "2026-02-01"}
    await options(hass, entry, **price)
    await options(hass, entry, **price, fixed_costs=87.6, summer_discount=1.5)
    costs = await stored(hass, COST)
    assert costs[-1] == pytest.approx(28 * 24 * (0.3 + 0.01))
    sensor = "sensor.zuhause_current_electricity_price"
    assert float(hass.states.get(sensor).state) == 0.3
    await go(hass, freezer, datetime(2026, 4, 1, 10, 0, tzinfo=LOCAL_TZ))
    assert float(hass.states.get(sensor).state) == 0.285

    # Together with a price sensor.
    hass.states.async_set("sensor.price", "0.2", {"valid_from": "2026-02-01"})
    await options(hass, entry, price_entity="sensor.price", fixed_costs=87.6)
    assert (await stored(hass, COST))[28 * 24 - 1] == pytest.approx(28 * 24 * (0.2 + 0.01))


async def test_cost_can_be_chosen_before_the_first_costs(
    recorder_mock, hass, freezer, entry, api
):
    """The price starts today, its first hours arrive tomorrow."""
    await start(hass, freezer)
    assert COST not in await statistic_ids(hass)
    await options(hass, entry, price=30, price_from="2026-03-01")
    assert COST in await statistic_ids(hass)
    assert await stored(hass, COST) == []
    await days(hass, freezer, date(2026, 3, 2), date(2026, 3, 2))
    assert (await stored(hass, COST))[-1] == pytest.approx(24 * 0.3)


async def statistic_ids(hass):
    await async_wait_recording_done(hass)
    return {s["statistic_id"] for s in await async_list_statistic_ids(hass)}


@pytest.mark.parametrize("persistent_database", [True])
async def test_reset_while_the_recorder_still_deletes(recorder_mock, hass, freezer, entry, api):
    """The deletion has left the queue but isn't finished when we compare."""
    await start(hass, freezer)
    price = {"price": 20, "price_from": "2026-02-01"}
    await options(hass, entry, **price)
    costs = await stored(hass, COST)

    def slow(*args):
        time.sleep(0.5)
        clear_statistics(*args)

    with patch("homeassistant.components.recorder.statistics.clear_statistics", slow):
        await options(hass, entry, **price, price_reset=True)
        assert await stored(hass, COST) == costs


async def test_sensors_do_not_wait_for_the_recorder(recorder_mock, hass, freezer, entry, api):
    await start(hass, freezer)
    hass.states.async_set("sensor.price", "0.2", {"valid_from": "2026-02-01"})
    await options(hass, entry, price_entity="sensor.price")
    async with entry.runtime_data.statistics._lock:
        hass.states.async_set("sensor.price", "0.35", {"valid_from": "2026-02-01"})
        for _ in range(100):
            await hass.async_add_executor_job(time.sleep, 0.01)
            shown = float(hass.states.get("sensor.zuhause_current_electricity_price").state)
            if shown == 0.35:
                break
        assert shown == 0.35
    await hass.async_block_till_done(wait_background_tasks=True)


@pytest.mark.parametrize("where", ["parse_profile", "History.as_storage"])
async def test_reload_keeps_what_was_received(
    recorder_mock, hass, hass_storage, freezer, entry, api, where
):
    """Cancelled while a thread reads the answer or prepares the file."""
    module = "custom_components.salzburgnetz.coordinator."
    original = parse_profile if where == "parse_profile" else History.as_storage
    started = threading.Event()

    def slow(*args):
        started.set()
        time.sleep(0.3)
        return original(*args)

    with patch(module + where, slow):
        when = datetime(2026, 3, 1, 9, 1, tzinfo=LOCAL_TZ)
        freezer.move_to(when)
        async_fire_time_changed(hass, when)
        await hass.async_add_executor_job(started.wait, 5)
        assert await hass.config_entries.async_reload(entry.entry_id)
    assert len(entry.runtime_data.history.consumption) == 89 * 24
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(await stored(hass, CONSUMPTION)) == 89 * 24


async def test_update_entity_and_new_name(recorder_mock, hass, freezer, entry, api, caplog):
    await start(hass, freezer)
    await async_setup_component(hass, "homeassistant", {})
    await hass.services.async_call(
        "homeassistant", "update_entity", {"entity_id": STATUS}, blocking=True
    )
    assert "fails" not in caplog.text and entry.runtime_data.last_update_success
    hass.config_entries.async_update_entry(entry, title="Haus")
    await days(hass, freezer, date(2026, 3, 2), date(2026, 3, 2))
    await async_wait_recording_done(hass)
    (known,) = [s for s in await async_list_statistic_ids(hass) if s["statistic_id"] == CONSUMPTION]
    assert known["name"] == "Haus consumption"


async def test_editing_fixed_costs_and_later_start(recorder_mock, hass, freezer, entry, api):
    await start(hass, freezer)
    for values in (
        {"price_from": "2026-02-01", "fixed_costs": 1281.8},
        {"price_from": "2026-02-01", "fixed_costs": 128.18},
        {"price_from": "2026-02-15", "fixed_costs": 128.18},
    ):
        await options(hass, entry, price=30, **values)
    costs = await stored(hass, COST)
    assert len(costs) == 14 * 24
    assert costs[-1] == pytest.approx(14 * 24 * (0.3 + 128.18 / 8760), abs=1e-4)

    # Moved behind all data: no costs, but the statistic can still be chosen.
    await options(hass, entry, price=30, price_from="2026-03-20", fixed_costs=128.18)
    assert COST in await statistic_ids(hass) and await stored(hass, COST) == []

    form = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        form["flow_id"],
        {"cap_year": 2026, "price": 20, "price_from": "2026-01-01", "summer_discount": 150},
    )
    assert result["errors"] == {"summer_discount": "discount_too_high"}


@N
async def test_refused_history_is_repeated_soon(recorder_mock, hass, freezer, entry, api):
    """The first request for an older piece is refused, the same one works a minute later."""
    await start(hass, freezer)
    day = date(2026, 3, 2)
    refusal = SalzburgNetzHttpError("HTTP 400")
    api.refuse = lambda s, e: refusal if len(api.on(day)) == 2 else None
    await days(hass, freezer, day, day)
    _, refused, repeated = api.on(day)
    assert refused[1:] == repeated[1:]
    assert hass.states.get(STATUS).state == "ok"
    await go(hass, freezer, datetime(2026, 3, 2, 18, 0, tzinfo=LOCAL_TZ))
    assert len(api.on(day)) == 3


async def test_add_past_prices(recorder_mock, hass, freezer, entry, api):
    """Old prices fill the time before the current one, which doesn't change."""
    await start(hass, freezer)
    current = {"price": 30, "price_from": "2026-02-15", "fixed_costs": 87.6}
    await options(hass, entry, **current, cap_kwh=100, cap_discount=5)
    before = dict(entry.options)

    past = {"add_past": True, "price": 20, "price_from": "2026-01-01"}
    for values, field, error in (
        ({**past, "price_from": "2026-02-15"}, "price_from", "past_not_earlier"),
        ({**past, "price_reset": True}, "base", "past_and_reset"),
        ({"add_past": True, "price_from": "2026-01-01"}, "price", "past_incomplete"),
    ):
        form = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            form["flow_id"], {"cap_year": 2026, **values}
        )
        assert result["errors"] == {field: error}

    # January to mid-February, and December with a cap of its own. Any order works.
    await options(hass, entry, **past, cap_kwh=100, cap_discount=5)
    await options(
        hass, entry, add_past=True, price=10, price_from="2025-12-10",
        cap_year=2025, cap_kwh=600, cap_discount=4,
    )  # fmt: skip
    for key in ("price", "price_from", "fixed_costs", "price_entity"):
        assert entry.options[key] == before[key]
    # History starts on 2 December: 192 kWh are used before the first price.
    december = 22 * 24 * 0.1 - (600 - 8 * 24) * 0.04
    january = 45 * 24 * 0.2 - 100 * 0.05
    february = 14 * 24 * (0.3 + 0.01)
    costs = await stored(hass, COST)
    assert costs[-1] == pytest.approx(december + january + february)

    # Nothing changes with a restart, a corrected past price or a new current one.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert await stored(hass, COST) == costs
    await options(hass, entry, **{**past, "price": 21}, cap_kwh=100, cap_discount=5)
    assert (await stored(hass, COST))[-1] == pytest.approx(costs[-1] + 45 * 24 * 0.01)
    await options(hass, entry, price=40, price_from="2026-02-28", cap_kwh=100, cap_discount=5)
    assert [p[1] for p in entry.runtime_data.pricing.timeline] == [0.1, 0.21, 0.3, 0.4]

    # Starting over forgets them.
    await options(hass, entry, price=40, price_from="2026-02-28", price_reset=True)
    assert len(await stored(hass, COST)) == 24


async def test_add_past_price_to_a_sensor(recorder_mock, hass, freezer, entry, api):
    await start(hass, freezer)
    hass.states.async_set("sensor.price", "0.3", {"valid_from": "2026-02-01"})
    await options(hass, entry, price_entity="sensor.price")
    await options(
        hass, entry, price_entity="sensor.price", add_past=True,
        price=20, price_from="2026-01-01",
    )  # fmt: skip
    assert entry.options["price_entity"] == "sensor.price"
    assert (await stored(hass, COST))[-1] == pytest.approx(31 * 24 * 0.2 + 28 * 24 * 0.3)


async def test_cost_sensors(recorder_mock, hass, freezer, entry, api):
    """Same amounts as the cost statistic, per day, month and year."""

    def cost(period):
        return hass.states.get(f"sensor.zuhause_cost_{period}")

    await start(hass, freezer)
    assert cost("this_month").state == cost("last_full_day").state == "unknown"
    await options(hass, entry, price=20, price_from="2025-12-31", fixed_costs=876)
    day = 24 * (0.2 + 0.1)
    assert float(cost("last_full_day").state) == pytest.approx(day)
    assert cost("last_full_day").attributes["date"] == "2026-02-28"
    # 1 March: nothing of this month has arrived yet.
    assert float(cost("this_month").state) == 0
    assert cost("this_month").attributes["previous_month"] == pytest.approx(28 * day)
    assert float(cost("this_year").state) == pytest.approx(59 * day)
    assert cost("this_year").attributes["previous_year"] == pytest.approx(day)
    for period in ("last_full_day", "this_month", "this_year"):
        assert cost(period).attributes["unit_of_measurement"] == "EUR"
        assert "state_class" not in cost(period).attributes
    await days(hass, freezer, date(2026, 3, 2), date(2026, 3, 2))
    assert float(cost("this_month").state) == pytest.approx(day)
    assert (await stored(hass, COST))[-1] == pytest.approx(61 * day)
