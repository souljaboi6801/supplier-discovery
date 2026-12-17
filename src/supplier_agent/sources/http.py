"""Shared HTTP helpers for providers: rate limiting, retry with backoff, safe errors.

Errors never contain the request URL, because some providers (Mouser,
element14) put the API key in the query string.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime

import httpx

RETRY_STATUS = {429, 500, 502, 503, 504}

Sleep = Callable[[float], Awaitable[None]]
Clock = Callable[[], float]


class ProviderError(RuntimeError):
    def __init__(self, provider: str, message: str, status: int | None = None) -> None:
        self.provider = provider
        self.status = status
        prefix = f"{provider} HTTP {status}" if status else provider
        super().__init__(f"{prefix}: {message}")


class QuotaExceededError(ProviderError):
    pass


class RateLimiter:
    """Sliding window (max_calls per period seconds) plus a per-day cap.

    The day count lives in this process only; `api_cache` is what keeps
    real usage low across restarts.
    """

    def __init__(
        self,
        provider: str,
        max_calls: int,
        period: float,
        daily_limit: int | None = None,
        clock: Clock = time.monotonic,
        sleep: Sleep = asyncio.sleep,
        today: Callable[[], date] = lambda: datetime.now(UTC).date(),
    ) -> None:
        self.provider = provider
        self.max_calls = max_calls
        self.period = period
        self.daily_limit = daily_limit
        self._clock, self._sleep, self._today = clock, sleep, today
        self._calls: deque[float] = deque()
        self._day = today()
        self.calls_today = 0
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            if self._today() != self._day:
                self._day, self.calls_today = self._today(), 0
            if self.daily_limit is not None and self.calls_today >= self.daily_limit:
                raise QuotaExceededError(self.provider, f"daily limit of {self.daily_limit} calls reached")
            while True:
                now = self._clock()
                while self._calls and now - self._calls[0] >= self.period:
                    self._calls.popleft()
                if len(self._calls) < self.max_calls:
                    break
                await self._sleep(self.period - (now - self._calls[0]))
            self._calls.append(self._clock())
            self.calls_today += 1


async def send_with_retry(
    provider: str,
    send: Callable[[], Awaitable[httpx.Response]],
    limiter: RateLimiter,
    attempts: int = 4,
    base_delay: float = 1.0,
    sleep: Sleep = asyncio.sleep,
) -> httpx.Response:
    """Call `send` under the rate limit; retry 429/5xx and network errors with backoff."""
    for attempt in range(1, attempts + 1):
        await limiter.acquire()
        try:
            response = await send()
        except httpx.TransportError as e:
            if attempt == attempts:
                raise ProviderError(provider, f"network error: {type(e).__name__}") from None
            await sleep(base_delay * 2 ** (attempt - 1))
            continue
        if response.status_code in RETRY_STATUS and attempt < attempts:
            retry_after = response.headers.get("Retry-After", "")
            delay = float(retry_after) if retry_after.isdigit() else base_delay * 2 ** (attempt - 1)
            await sleep(delay)
            continue
        if response.status_code >= 400:
            raise ProviderError(provider, _short_reason(response), response.status_code)
        return response
    raise AssertionError("unreachable")


def _short_reason(response: httpx.Response) -> str:
    return response.reason_phrase or "request failed"
