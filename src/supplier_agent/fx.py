"""Currency rates to INR from Frankfurter (ECB reference rates, no key needed).

Called only for currencies other than INR; cached in `api_cache` for 12 h.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from decimal import Decimal

import httpx

from supplier_agent.db import ApiCache
from supplier_agent.sources.http import (
    ProviderError,
    RateLimiter,
    Sleep,
    send_with_retry,
)

PROVIDER = "frankfurter"
URL = "https://api.frankfurter.dev/v1/latest"
CACHE_TTL = timedelta(hours=12)

_LIMITER = RateLimiter(PROVIDER, max_calls=10, period=1)


class FxRates:
    def __init__(
        self,
        cache: ApiCache,
        http: httpx.AsyncClient | None = None,
        limiter: RateLimiter = _LIMITER,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._cache = cache
        self._http = http or httpx.AsyncClient(timeout=20)
        self._limiter = limiter
        self._sleep = sleep

    async def aclose(self) -> None:
        await self._http.aclose()

    async def to_inr(self, currencies: set[str]) -> dict[str, Decimal]:
        """Rate per currency: 1 unit of currency = rate INR. Missing = unavailable."""
        rates = {"INR": Decimal(1)}
        for cur in sorted(c.upper() for c in currencies if c and c.upper() != "INR"):
            rate = await self._rate(cur)
            if rate is not None:
                rates[cur] = rate
        return rates

    async def _rate(self, currency: str) -> Decimal | None:
        key = f"{PROVIDER}:{currency}:INR"
        cached = await self._cache.get(key)
        data = cached.response if cached else None
        if data is None:
            try:
                response = await send_with_retry(
                    PROVIDER,
                    lambda: self._http.get(URL, params={"base": currency, "symbols": "INR"}),
                    self._limiter,
                    sleep=self._sleep,
                )
                data = response.json()
            except (ProviderError, ValueError):
                return None
            await self._cache.set(key, PROVIDER, data, CACHE_TTL)
        rate = (data.get("rates") or {}).get("INR")
        return Decimal(str(rate)) if rate else None
