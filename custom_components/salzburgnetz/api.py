"""Client for the Salzburg Netz service portal API."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import logging
import re
from typing import Any

import aiohttp

from .const import API_BASE, MAX_BLOCK_HOURS, MIN_BLOCK_HOURS

_LOGGER = logging.getLogger(__name__)

class SalzburgNetzError(Exception):
    """Generic API error."""


class SalzburgNetzHttpError(SalzburgNetzError):
    """The server answered this request with an error."""


class SalzburgNetzAuthError(SalzburgNetzError):
    """API key rejected."""


class SalzburgNetzRateLimited(SalzburgNetzError):
    """Daily request limit reached."""

    def __init__(self, retry_after: timedelta) -> None:
        super().__init__(f"rate limited, retry after {retry_after}")
        self.retry_after = retry_after


class SalzburgNetzApi:
    """Minimal client for the load profile endpoint."""

    def __init__(
        self, session: aiohttp.ClientSession, api_key: str, gpnr: str, zp: str
    ) -> None:
        self._session = session
        self._api_key = api_key
        self._gpnr = gpnr
        self._zp = zp

    async def async_get_profile(self, start: date, end: date) -> Any:
        """Fetch 15-minute load profile rows for start..end (dates inclusive)."""
        body = {
            "GPNR": self._gpnr,
            "ZP": self._zp,
            "AB": start.isoformat(),
            # The API counts days in UTC and refuses dates in the future.
            "BIS": min(end, datetime.now(timezone.utc).date()).isoformat(),
            "FORMAT": "json",
        }
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Accept": "application/json",
        }
        try:
            async with self._session.post(
                f"{API_BASE}/profile",
                json=body,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=180),
            ) as resp:
                if resp.status in (401, 403):
                    raise SalzburgNetzAuthError(f"HTTP {resp.status}")
                if resp.status == 429:
                    raise SalzburgNetzRateLimited(_retry_after(resp.headers))
                if resp.status >= 400:
                    text = _error_text(await resp.text(errors="replace"))
                    raise SalzburgNetzHttpError(f"HTTP {resp.status}: {text}")
                return await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise SalzburgNetzError(str(err) or type(err).__name__) from err
        except ValueError as err:  # not JSON, or not even text
            raise SalzburgNetzError("unreadable answer from the server") from err


def _error_text(body: str) -> str:
    """The explanation in an error answer, which comes as 'detail' or 'details'."""
    try:
        error = json.loads(body)
    except ValueError:
        error = None
    if isinstance(error, dict):
        body = str(error.get("detail") or error.get("details") or error.get("error") or body)
    return body[:200]


def _retry_after(headers: Any) -> timedelta:
    """Read the retry delay; the API sends it in hours, sometimes as 'Retry--After'."""
    for name in ("Retry-After", "Retry--After"):
        value = headers.get(name)
        if value:
            match = re.search(r"\d+(?:[.,]\d+)?", str(value))
            if match:
                hours = float(match.group().replace(",", "."))
                return timedelta(hours=max(MIN_BLOCK_HOURS, min(hours, MAX_BLOCK_HOURS)))
    return timedelta(hours=MAX_BLOCK_HOURS)
