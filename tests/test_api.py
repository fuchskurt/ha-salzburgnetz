"""HTTP client."""

from datetime import date, timedelta

import pytest

from custom_components.salzburgnetz.api import (
    SalzburgNetzApi,
    SalzburgNetzAuthError,
    SalzburgNetzError,
    SalzburgNetzRateLimited,
)
from homeassistant.helpers.aiohttp_client import async_get_clientsession

URL = "https://api.salzburgnetz.at/api/v1/profile"


async def fetch(hass):
    api = SalzburgNetzApi(async_get_clientsession(hass), "key", "12345678", "AT00")
    return await api.async_get_profile(date(2026, 1, 1), date(2026, 1, 2))


async def test_request(hass, aioclient_mock):
    aioclient_mock.post(URL, json=[{"Wert": "1"}])
    assert await fetch(hass) == [{"Wert": "1"}]
    _, _, body, headers = aioclient_mock.mock_calls[0]
    assert body == {"GPNR": "12345678", "ZP": "AT00", "AB": "2026-01-01", "BIS": "2026-01-02", "FORMAT": "json"}
    assert headers["Authorization"] == "Bearer key"


@pytest.mark.parametrize(
    ("response", "error", "text"),
    [
        ({"status": 401}, SalzburgNetzAuthError, "401"),
        ({"status": 502, "text": "bad gateway"}, SalzburgNetzError, "502: bad gateway"),
        ({"status": 400, "text": '{"error": "Bad Request", "detail": "Falsch"}'}, SalzburgNetzError, "^HTTP 400: Falsch$"),
        ({"status": 200, "text": "<html>"}, SalzburgNetzError, "unreadable"),
        ({"status": 200, "content": b"\xff\xfe{"}, SalzburgNetzError, "unreadable"),
        ({"exc": TimeoutError()}, SalzburgNetzError, "TimeoutError"),
    ],
)
async def test_errors(hass, aioclient_mock, response, error, text):
    aioclient_mock.post(URL, **response)
    with pytest.raises(error, match=text):
        await fetch(hass)


@pytest.mark.parametrize(
    ("headers", "hours"),
    [({}, 24), ({"Retry-After": "3"}, 3), ({"Retry-After": "0"}, 1), ({"Retry--After": "1,5"}, 1.5),
     ({"Retry-After": "3600"}, 24), ({"Retry-After": "9" * 20}, 24)],
)  # fmt: skip
async def test_rate_limit(hass, aioclient_mock, headers, hours):
    aioclient_mock.post(URL, status=429, headers=headers)
    with pytest.raises(SalzburgNetzRateLimited) as err:
        await fetch(hass)
    assert err.value.retry_after == timedelta(hours=hours)


async def test_no_date_in_the_future(hass, aioclient_mock, freezer):
    """Just after midnight in Vienna it is still yesterday in UTC."""
    freezer.move_to("2026-01-01T23:30:00+00:00")
    aioclient_mock.post(URL, json=[])
    await fetch(hass)
    assert aioclient_mock.mock_calls[0][2]["BIS"] == "2026-01-01"
