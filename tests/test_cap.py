"""Yearly price cap: arithmetic, and the shipped template sensor end to end."""

from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.salzburgnetz.tariff import cap_usage, cost_rows, parse_caps
from homeassistant.data_entry_flow import InvalidData
from homeassistant.setup import async_setup_component
from homeassistant.util.yaml import load_yaml

TZ = ZoneInfo("Europe/Vienna")
ZP = "AT0040000000000000000000002197186"


def cost_writes(write):
    """Rows of every cost import (consumption is written too)."""
    return [
        c.args[2]
        for c in write.call_args_list
        if c.args[1]["statistic_id"].startswith("salzburgnetz:cost_")
    ]


JAN1 = int(datetime(2027, 1, 1, tzinfo=TZ).timestamp())
H = 3600


def test_parse_caps_ignores_bad_entries():
    good = {"kwh": 1500, "rabatt": 0.08}
    assert parse_caps({"2027": good, "x": good, "2028": {"kwh": 1}, "2029": None}) == {
        2027: (1500.0, 0.08)
    }
    assert parse_caps(None) == parse_caps("text") == {}


def test_cap_splits_hour_and_follows_local_year():
    # The hour before local midnight is 2026 and must not use up the cap.
    hours = {JAN1 - H: 5.0, JAN1: 2.0, JAN1 + H: 2.0, JAN1 + 2 * H: 1.0}
    caps = {2027: (3.0, 0.1)}
    rows = cost_rows(hours, [[JAN1 - H, 0.3]], 0, caps, TZ)
    assert [r[1] for r in rows] == pytest.approx([1.5, 0.4, 0.5, 0.3])
    assert rows[-1][2] == pytest.approx(2.7)
    # A partial rewrite gives the same rows.
    assert cost_rows(hours, [[JAN1 - H, 0.3]], JAN1 + H, caps, TZ) == rows[2:]
    assert cap_usage(hours, 3.0, 2027, TZ) == (5.0, JAN1 + H)


async def test_example_template(
    recorder_mock, enable_custom_integrations, hass, hass_storage, freezer
):
    freezer.move_to("2027-01-02T12:00:00+01:00")
    await hass.config.async_update(currency="EUR", time_zone="Europe/Vienna")
    config = load_yaml(str(Path(__file__).parents[1] / "examples/strompreis.yaml"))
    assert await async_setup_component(hass, "template", config)
    await hass.async_block_till_done(wait_background_tasks=True)

    entry = MockConfigEntry(
        domain="salzburgnetz",
        title="Zuhause",
        unique_id=ZP,
        data={"api_key": "x" * 20, "gpnr": "12345678", "zp": ZP},
        options={"price_entity": "sensor.strompreis"},
    )
    entry.add_to_hass(hass)
    key = f"salzburgnetz.{entry.entry_id}"
    hours = {str(JAN1): 1499.0, str(JAN1 + H): 2.0}
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {"hours": {"consumption": hours}, "state": {"last_sync": "2027-01-02"}},
    }
    with patch(
        "custom_components.salzburgnetz.statistics.async_add_external_statistics"
    ) as write:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
    rows = cost_writes(write)[-1]
    full = 0.30353
    assert rows[0]["state"] == pytest.approx(1499 * (full - 0.0828), abs=1e-5)
    assert rows[1]["state"] == pytest.approx(2 * full - 0.0828, abs=1e-5)

    state = hass.states.get("sensor.zuhause_price_cap_remaining")
    assert float(state.state) == 0
    assert state.attributes["verbraucht"] == 1501
    assert state.attributes["erreicht_am"] == "2027-01-01T01:00:00+01:00"
    assert hass_storage[key]["data"]["caps"] == {"2027": {"kwh": 1500.0, "rabatt": 0.0828}}
    await hass.config_entries.async_unload(entry.entry_id)


async def test_price_and_cap_from_options_dialog(
    recorder_mock, enable_custom_integrations, hass, hass_storage, freezer
):
    """Everything typed into the dialog, no price sensor and no YAML."""
    freezer.move_to("2027-01-02T12:00:00+01:00")
    await hass.config.async_update(currency="EUR", time_zone="Europe/Vienna")
    entry = MockConfigEntry(
        domain="salzburgnetz",
        title="Zuhause",
        unique_id=ZP,
        data={"api_key": "x" * 20, "gpnr": "12345678", "zp": ZP},
    )
    entry.add_to_hass(hass)
    key = f"salzburgnetz.{entry.entry_id}"
    hours = {str(JAN1): 1499.0, str(JAN1 + H): 2.0}
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {"hours": {"consumption": hours}, "state": {"last_sync": "2027-01-02"}},
    }

    async def submit(**values):
        form = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(form["flow_id"], values)
        await hass.async_block_till_done(wait_background_tasks=True)
        return result

    cap = {"cap_year": 2027, "cap_kwh": 1500, "cap_discount": 8.28}
    price = {"price": 30.353, "price_from": "2027-01-01"}
    with patch(
        "custom_components.salzburgnetz.statistics.async_add_external_statistics"
    ) as write:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert not cost_writes(write)

        for bad, field in (
            ({**price, **cap, "price_entity": "sensor.x"}, "base"),
            ({"price": 30, **cap}, "price_from"),
            ({**price, "cap_year": 2027, "cap_kwh": 1500}, "base"),
            ({**price, **cap, "cap_discount": 40}, "cap_discount"),
        ):
            result = await submit(**bad)
            assert result["type"] == "form" and field in result["errors"]

        assert (await submit(**price, **cap))["type"] == "create_entry"
        rows = cost_writes(write)[-1]
        assert [r["state"] for r in rows] == pytest.approx(
            [1499 * 0.22073, 0.22073 + 0.30353], abs=1e-5
        )
        assert float(hass.states.get("sensor.zuhause_price_cap_remaining").state) == 0

        # Next year's price and cap leave 2027 as it is.
        await submit(
            price=32, price_from="2028-01-01", cap_year=2028, cap_kwh=1000, cap_discount=5
        )
        assert cost_writes(write)[-1] == rows
        assert set(entry.options["caps"]) == {"2027", "2028"}

        # Empty cap fields remove the cap of that year only.
        await submit(price=32, price_from="2028-01-01", cap_year=2027)
        assert set(entry.options["caps"]) == {"2028"}
        assert cost_writes(write)[-1][0]["state"] == pytest.approx(1499 * 0.30353)
    await hass.config_entries.async_unload(entry.entry_id)


async def test_two_metering_points(
    recorder_mock, enable_custom_integrations, hass, hass_storage, freezer
):
    """Household and boiler: own price, own cap, own statistics."""
    freezer.move_to("2027-01-02T12:00:00+01:00")
    await hass.config.async_update(currency="EUR", time_zone="Europe/Vienna")
    hours = {str(JAN1): 1499.0, str(JAN1 + H): 2.0}
    meters = {
        "Zuhause": (ZP, 30.353, 8.28),
        "Boiler": (ZP[:-7] + "7654321", 26.861, 7.08),
    }
    entries = []
    with patch(
        "custom_components.salzburgnetz.statistics.async_add_external_statistics"
    ) as write:
        for name, (zp, price, discount) in meters.items():
            form = await hass.config_entries.flow.async_init(
                "salzburgnetz", context={"source": "user"}
            )
            result = await hass.config_entries.flow.async_configure(
                form["flow_id"],
                {"name": name, "api_key": "x" * 20, "gpnr": "12345678", "zp": zp},
            )
            assert result["type"] == "create_entry"
            entry = result["result"]
            entries.append(entry)
            await hass.async_block_till_done(wait_background_tasks=True)
            await hass.config_entries.async_unload(entry.entry_id)
            key = f"salzburgnetz.{entry.entry_id}"
            hass_storage[key] = {
                "version": 1,
                "key": key,
                "data": {
                    "hours": {"consumption": hours},
                    "state": {"last_sync": "2027-01-02"},
                },
            }
            assert await hass.config_entries.async_setup(entry.entry_id)
            form = await hass.config_entries.options.async_init(entry.entry_id)
            await hass.config_entries.options.async_configure(
                form["flow_id"],
                {
                    "price": price,
                    "price_from": "2027-01-01",
                    "cap_year": 2027,
                    "cap_kwh": 1500,
                    "cap_discount": discount,
                },
            )
            await hass.async_block_till_done(wait_background_tasks=True)

    costs = {c.args[1]["name"]: c.args for c in write.call_args_list}
    for name, (zp, price, discount) in meters.items():
        _, meta, rows = costs[f"{name} cost"]
        assert meta["statistic_id"] == f"salzburgnetz:cost_{zp[-7:]}"
        # 1500 kWh at the capped price, the 1501st at the normal one.
        assert rows[-1]["sum"] == pytest.approx((1501 * price - 1500 * discount) / 100, abs=1e-3)
        slug = name.lower()
        assert float(hass.states.get(f"sensor.{slug}_price_cap_remaining").state) == 0
        current = hass.states.get(f"sensor.{slug}_current_electricity_price")
        assert float(current.state) == pytest.approx(price / 100)
        assert current.attributes["unit_of_measurement"] == "EUR/kWh"
        assert "state_class" not in current.attributes

    form = await hass.config_entries.flow.async_init(
        "salzburgnetz", context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"],
        {"api_key": "x" * 20, "gpnr": "12345678", "zp": "003" + ZP[-7:]},
    )
    assert result["reason"] == "same_ending"
    for entry in entries:
        await hass.config_entries.async_unload(entry.entry_id)


async def test_current_price_sensor(
    recorder_mock, enable_custom_integrations, hass, hass_storage, freezer
):
    """Follows cap and start dates, and can be the source for another meter."""
    freezer.move_to("2027-01-02T12:00:00+01:00")
    await hass.config.async_update(currency="EUR", time_zone="Europe/Vienna")
    caps = {"2027": {"kwh": 1500, "rabatt": 0.08}}
    options = [
        {"price": 30, "price_from": "2027-01-01", "caps": caps},
        {"price_entity": "sensor.zuhause_current_electricity_price"},
    ]
    entries = []
    price = "sensor.{}_current_electricity_price"
    with patch(
        "custom_components.salzburgnetz.statistics.async_add_external_statistics"
    ) as write:
        for name, zp, opts, used in (
            ("Zuhause", ZP, options[0], 100.0),
            ("Boiler", ZP[:-7] + "7654321", options[1], 1600.0),
        ):
            entry = MockConfigEntry(
                domain="salzburgnetz",
                title=name,
                unique_id=zp,
                data={"api_key": "x" * 20, "gpnr": "12345678", "zp": zp},
                options=opts,
            )
            entry.add_to_hass(hass)
            entries.append(entry)
            key = f"salzburgnetz.{entry.entry_id}"
            hass_storage[key] = {
                "version": 1,
                "key": key,
                "data": {
                    "hours": {"consumption": {str(JAN1): used}},
                    "state": {"last_sync": "2027-01-02"},
                },
            }
            if entry.state.value != "loaded":
                assert await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done(wait_background_tasks=True)

        home = hass.states.get(price.format("zuhause"))
        assert float(home.state) == pytest.approx(0.22) and home.attributes["im_deckel"]
        # The boiler takes over price and cap, but its own 1500 kWh are used up.
        boiler = hass.states.get(price.format("boiler"))
        assert float(boiler.state) == pytest.approx(0.30)
        assert cost_writes(write)[-1][0]["state"] == pytest.approx(1600 * 0.3 - 1500 * 0.08)

        # A night price is taken over as well.
        hass.config_entries.async_update_entry(
            entries[0], options={**options[0], "price_night": 25}
        )
        assert await hass.config_entries.async_reload(entries[0].entry_id)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert entries[1].runtime_data.pricing.timeline[-1][1:] == [0.3, 0.25]

        # A meter can't be its own price source.
        form = await hass.config_entries.options.async_init(entries[0].entry_id)
        with pytest.raises(InvalidData):
            await hass.config_entries.options.async_configure(
                form["flow_id"],
                {"cap_year": 2027, "price_entity": price.format("zuhause")},
            )

        # The new year has no cap, and midnight is at the night price.
        freezer.move_to("2028-01-01T00:00:01+01:00")
        async_fire_time_changed(hass)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert float(hass.states.get(price.format("zuhause")).state) == pytest.approx(0.25)
    for entry in entries:
        await hass.config_entries.async_unload(entry.entry_id)
