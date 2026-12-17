from datetime import date

import httpx
import pytest

from supplier_agent.sources.http import (
    ProviderError,
    QuotaExceededError,
    RateLimiter,
    send_with_retry,
)


class FakeTime:
    """A clock that only moves when the code 'sleeps'."""

    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def limiter(t: FakeTime, **kw) -> RateLimiter:
    return RateLimiter("test", clock=t.clock, sleep=t.sleep, **kw)


async def test_limiter_waits_when_window_is_full():
    t = FakeTime()
    rl = limiter(t, max_calls=2, period=60)
    await rl.acquire()
    await rl.acquire()
    assert t.slept == []
    await rl.acquire()  # third call in the same minute must wait
    assert t.slept == [60]


async def test_limiter_daily_cap_and_reset():
    t = FakeTime()
    day = [date(2026, 1, 1)]
    rl = limiter(t, max_calls=100, period=1, daily_limit=2, today=lambda: day[0])
    await rl.acquire()
    await rl.acquire()
    with pytest.raises(QuotaExceededError):
        await rl.acquire()
    day[0] = date(2026, 1, 2)
    await rl.acquire()  # new day, counter reset
    assert rl.calls_today == 1


def responses(*items):
    it = iter(items)

    async def send():
        item = next(it)
        if isinstance(item, Exception):
            raise item
        return item

    return send


async def test_retry_on_429_then_success():
    t = FakeTime()
    send = responses(httpx.Response(429, headers={"Retry-After": "3"}), httpx.Response(200))
    r = await send_with_retry("test", send, limiter(t, max_calls=10, period=1), sleep=t.sleep)
    assert r.status_code == 200
    assert t.slept == [3]


async def test_retry_on_network_error_with_backoff():
    t = FakeTime()
    send = responses(httpx.ConnectError("boom"), httpx.Response(503), httpx.Response(200))
    r = await send_with_retry("test", send, limiter(t, max_calls=10, period=1), base_delay=1, sleep=t.sleep)
    assert r.status_code == 200
    assert t.slept == [1, 2]


async def test_gives_up_and_raises_without_url():
    t = FakeTime()
    req = httpx.Request("POST", "https://api.example.com/x?apiKey=SECRET123")
    send = responses(*[httpx.Response(500, request=req)] * 3)
    with pytest.raises(ProviderError) as e:
        await send_with_retry("test", send, limiter(t, max_calls=10, period=1), attempts=3, sleep=t.sleep)
    assert e.value.status == 500
    assert "SECRET123" not in str(e.value)


async def test_client_error_is_not_retried():
    t = FakeTime()
    send = responses(httpx.Response(403))
    with pytest.raises(ProviderError) as e:
        await send_with_retry("test", send, limiter(t, max_calls=10, period=1), sleep=t.sleep)
    assert e.value.status == 403
    assert t.slept == []
