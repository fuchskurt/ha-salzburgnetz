"""The integration brings its own icon."""

import pytest

import custom_components.salzburgnetz  # noqa: F401
from homeassistant.setup import async_setup_component


@pytest.mark.parametrize("image", ["icon.png", "icon@2x.png", "logo.png", "dark_logo@2x.png"])
async def test_icon_is_served(hass, hass_client, enable_custom_integrations, image):
    assert await async_setup_component(hass, "brands", {})
    client = await hass_client()
    response = await client.get(f"/api/brands/integration/salzburgnetz/{image}")
    assert response.status == 200
    assert (await response.read()).startswith(b"\x89PNG")
