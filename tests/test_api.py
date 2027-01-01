"""HTTP client and parser."""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.salzburgnetz.api import (
    SalzburgNetzApi,
    SalzburgNetzAuthError,
    SalzburgNetzError,
    SalzburgNetzRateLimited,
    parse_profile,
)
from homeassistant.helpers.aiohttp_client import async_get_clientsession

URL = "https://api.salzburgnetz.at/api/v1/profile"
TZ = ZoneInfo("Europe/Vienna")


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


def row(day, time, value="0,25", **extra):
    return {"Datum": day, "Uhrzeit": time, "Wert": value, **extra}


def ts(*args, fold=0):
    return int(datetime(*args, tzinfo=TZ, fold=fold).timestamp())


def test_quarters_are_added_up():
    rows = [row("01.02.2026", f"10:{m:02}", "0,250") for m in (0, 15, 30, 45)]
    rows.append(row("2026-02-01", "11:00", "500", Einheit="Wh"))
    rows.append(row("01.02.2026", "12:00", "1.234,5"))
    expected = {ts(2026, 2, 1, 10): 1.0, ts(2026, 2, 1, 11): 0.5, ts(2026, 2, 1, 12): 1234.5}
    assert parse_profile({"data": rows})["consumption"] == expected


def test_directions_and_unknown_obis():
    rows = [
        row("01.02.2026", "10:00", "1", OBIS="1-1:1.9.0"),
        row("01.02.2026", "10:00", "2", OBIS="1-1:2.9.0"),
        row("01.02.2026", "10:00", "4", OBIS="1-1:9.9.9"),
    ]
    hour = ts(2026, 2, 1, 10)
    assert parse_profile(rows) == {"consumption": {hour: 1.0}, "feed_in": {hour: 2.0}}


@pytest.mark.parametrize("obis", ["1-1:1.9.0", "1-1:2.9.0"])
@pytest.mark.parametrize("with_offset", [True, False])
def test_repeated_hour_in_autumn(obis, with_offset):
    """Both 2 o'clock hours, also when the other direction is in the same answer."""
    rows = []
    for offset in ("+2", "+1"):
        for code in ("1-1:1.9.0", "1-1:2.9.0"):
            for minute in ("00", "15", "30", "45"):
                extra = {"UTC": offset} if with_offset else {}
                rows.append(row("25.10.2026", f"02:{minute}", "0,25", OBIS=code, **extra))
    kind = "consumption" if obis == "1-1:1.9.0" else "feed_in"
    assert parse_profile(rows)[kind] == {
        ts(2026, 10, 25, 2): 1.0,
        ts(2026, 10, 25, 2, fold=1): 1.0,
    }


def test_bad_rows_are_skipped():
    good = row("01.02.2026", "10:00", "1")
    bad = [
        row("01.02.2026", "10:15", "NaN"),
        row("01.02.2026", "10:15", None),
        row("01.02.2026", "10:15", UTC="99"),
        row("0001-01-01", "00:00", UTC="+2"),
        row("yesterday", "10:15"),
    ]
    assert parse_profile([*bad, good])["consumption"] == {ts(2026, 2, 1, 10): 1.0}


@pytest.mark.parametrize("payload", [None, [], {}, {"message": "nothing"}])
def test_no_rows(payload):
    assert parse_profile(payload) == {"consumption": {}, "feed_in": {}}


async def test_no_date_in_the_future(hass, aioclient_mock, freezer):
    """Just after midnight in Vienna it is still yesterday in UTC."""
    freezer.move_to("2026-01-01T23:30:00+00:00")
    aioclient_mock.post(URL, json=[])
    await fetch(hass)
    assert aioclient_mock.mock_calls[0][2]["BIS"] == "2026-01-01"
