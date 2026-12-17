"""Mouser client tests using recorded API responses (tests/fixtures/mouser)."""

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest

from supplier_agent.db import InMemoryApiCache
from supplier_agent.sources.http import ProviderError, RateLimiter
from supplier_agent.sources.mouser import (
    MouserClient,
    normalise_mpn,
    parse_search_response,
)

FIXTURES = Path(__file__).parent / "fixtures" / "mouser"
NOW = datetime(2026, 12, 17, tzinfo=UTC)


def fixture(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


class FakeMouser:
    """Serves recorded responses and counts real HTTP calls."""

    def __init__(self, responses: list[httpx.Response] | None = None) -> None:
        self.calls: list[httpx.Request] = []
        self.responses = responses

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if self.responses:
            return self.responses.pop(0)
        mpn = json.loads(request.content)["SearchByPartRequest"]["mouserPartNumber"]
        name = {"STM32F103C8T6": "stm32f103c8t6", "NE555P": "ne555p", "LM358": "lm358"}.get(mpn, "not_found")
        return httpx.Response(200, json=fixture(name))


async def no_sleep(_: float) -> None:
    return None


def make_client(fake: FakeMouser, cache=None) -> MouserClient:
    return MouserClient(
        api_key="TEST-KEY-123",
        cache=cache or InMemoryApiCache(),
        limiter=RateLimiter("mouser", max_calls=30, period=60, daily_limit=1000, sleep=no_sleep),
        http=httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)),
        sleep=no_sleep,
    )


# ---------------------------------------------------------------- parsing


def test_parse_in_stock_part():
    [r] = parse_search_response("NE555P", fixture("ne555p"), NOW)
    assert r.mpn == "NE555P"
    assert r.manufacturer == "Texas Instruments"
    assert r.stock_qty == 60300
    assert r.moq == 1 and r.order_multiple == 1
    assert r.lead_time_days == 182
    assert r.price_breaks[0].qty == 1
    assert r.price_breaks[0].unit_price == Decimal("56.37")
    assert r.price_breaks[0].currency == "INR"
    assert [b.qty for b in r.price_breaks] == sorted(b.qty for b in r.price_breaks)
    assert r.product_url.startswith("https://www.mouser.in/")
    assert r.source_name == "mouser" and r.source_tier == 1
    assert r.distributor_type == "authorized"
    assert r.fetched_at == NOW and r.from_cache is False
    assert "Mouser" in r.notes  # attribution


def test_parse_out_of_stock_part():
    [r] = parse_search_response("STM32F103C8T6", fixture("stm32f103c8t6"), NOW)
    assert r.stock_qty == 0  # a real zero, not unknown
    assert r.lead_time_days == 280
    assert r.datasheet_url is None  # Mouser sent ""
    assert r.price_breaks[-1].qty == 1500
    assert r.supplier_part_number == "511-STM32F103C8T6"


def test_parse_keeps_only_exact_matches():
    records = parse_search_response("LM358", fixture("lm358"), NOW)
    assert records, "fixture has exact LM358 listings"
    assert {r.mpn for r in records} == {"LM358"}
    assert all(r.confidence == 1.0 for r in records)


def test_parse_unknown_values_become_none():
    # onsemi LM358 listing: no prices, Min "0", "0 Days", stock null
    records = parse_search_response("LM358", fixture("lm358"), NOW)
    unpriced = [r for r in records if not r.price_breaks]
    assert unpriced
    r = unpriced[0]
    assert r.moq is None and r.lead_time_days is None and r.stock_qty is None


def test_parse_falls_back_to_variants_when_no_exact_match():
    records = parse_search_response("LM358X", fixture("lm358"), NOW)
    assert records
    assert all(r.confidence == 0.5 for r in records)
    assert all("Not an exact match for LM358X" in r.notes for r in records)


def test_parse_not_found():
    assert parse_search_response("ZZNOTAPART123XYZ", fixture("not_found"), NOW) == []


def test_normalise_mpn():
    assert normalise_mpn("  stm32f103 c8t6 ") == "STM32F103C8T6"
    assert normalise_mpn("LM358DR2G.") == "LM358DR2G"
    assert normalise_mpn("LM358D .") == "LM358D"


# ---------------------------------------------------------------- client


async def test_search_then_cache_hit():
    fake = FakeMouser()
    client = make_client(fake)
    first = await client.search_mpn("ne555p")
    second = await client.search_mpn("NE555P ")
    assert len(fake.calls) == 1  # second call served from cache
    assert first[0].from_cache is False
    assert second[0].from_cache is True
    assert second[0].fetched_at == first[0].fetched_at  # original fetch time, not cache-read time
    assert second[0].stock_qty == first[0].stock_qty


async def test_request_shape():
    fake = FakeMouser()
    await make_client(fake).search_mpn("STM32F103C8T6")
    req = fake.calls[0]
    assert req.method == "POST"
    assert req.url.params["apiKey"] == "TEST-KEY-123"
    body = json.loads(req.content)
    assert body == {"SearchByPartRequest": {"mouserPartNumber": "STM32F103C8T6", "partSearchOptions": "Exact"}}


async def test_retries_rate_limit_then_succeeds():
    fake = FakeMouser([httpx.Response(429), httpx.Response(200, json=fixture("ne555p"))])
    records = await make_client(fake).search_mpn("NE555P")
    assert len(fake.calls) == 2
    assert records[0].stock_qty == 60300


async def test_api_error_message_without_key():
    err = {"Errors": [{"Code": "Invalid", "Message": "Invalid unique identifier."}], "SearchResults": None}
    fake = FakeMouser([httpx.Response(200, json=err)])
    with pytest.raises(ProviderError) as e:
        await make_client(fake).search_mpn("NE555P")
    assert "Invalid unique identifier" in str(e.value)
    assert "TEST-KEY-123" not in str(e.value)


async def test_errors_are_not_cached():
    cache = InMemoryApiCache()
    fake = FakeMouser([httpx.Response(403), httpx.Response(200, json=fixture("ne555p"))])
    client = make_client(fake, cache)
    with pytest.raises(ProviderError):
        await client.search_mpn("NE555P")
    records = await client.search_mpn("NE555P")
    assert records[0].from_cache is False


async def test_empty_mpn_rejected():
    with pytest.raises(ValueError):
        await make_client(FakeMouser()).search_mpn("   ")
