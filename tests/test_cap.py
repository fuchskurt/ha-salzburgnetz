"""Yearly price cap: arithmetic, and the shipped template sensor end to end."""

from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.salzburgnetz.cost import cap_usage, cost_rows, parse_caps
from homeassistant.setup import async_setup_component
from homeassistant.util.yaml import load_yaml

TZ = ZoneInfo("Europe/Vienna")
ZP = "AT0040000000000000000000002197186"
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
    await hass.async_block_till_done()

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
        "custom_components.salzburgnetz.sync.async_add_external_statistics"
    ) as write:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    rows = write.call_args.args[2]
    full = 0.30353
    assert rows[0]["state"] == pytest.approx(1499 * (full - 0.0828), abs=1e-5)
    assert rows[1]["state"] == pytest.approx(2 * full - 0.0828, abs=1e-5)

    state = hass.states.get("sensor.zuhause_preisdeckel_rest")
    assert float(state.state) == 0
    assert state.attributes["verbraucht"] == 1501
    assert state.attributes["erreicht_am"] == "2027-01-01T01:00:00+01:00"
    assert hass_storage[key]["data"]["caps"] == {"2027": {"kwh": 1500.0, "rabatt": 0.0828}}
    await hass.config_entries.async_unload(entry.entry_id)
