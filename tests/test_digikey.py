"""Digi-Key client tests using recorded keyword-search responses."""

import json
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest

from supplier_agent.db import InMemoryApiCache
from supplier_agent.sources.digikey import (
    DigiKeyClient,
    TokenManager,
    parse_keyword_response,
)
from supplier_agent.sources.http import ProviderError
from tests.conftest import fast_limiter, load_fixture, no_sleep

NOW = datetime(2026, 12, 17, tzinfo=UTC)
FIX = {"NE555P": "kw_ne555p", "STM32F103C8T6": "kw_stm32f103c8t6"}


def fx(name: str) -> dict:
    return load_fixture("digikey", name)


class FakeDigiKey:
    def __init__(self, search_responses: list[httpx.Response] | None = None, expires_in: int = 599) -> None:
        self.token_calls = 0
        self.search_calls: list[httpx.Request] = []
        self.search_responses = search_responses
        self.expires_in = expires_in

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/oauth2/token":
            self.token_calls += 1
            return httpx.Response(
                200, json={"access_token": f"tok-{self.token_calls}", "expires_in": self.expires_in, "token_type": "Bearer"}
            )
        self.search_calls.append(request)
        if self.search_responses:
            return self.search_responses.pop(0)
        kw = json.loads(request.content)["Keywords"]
        return httpx.Response(200, json=fx(FIX.get(kw, "kw_not_found")))


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make_client(fake: FakeDigiKey, clock: Clock | None = None, cache=None) -> DigiKeyClient:
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    tokens = TokenManager(
        "CID", "SECRET", http, "https://api.digikey.com", clock=clock or Clock(), limiter=fast_limiter(), sleep=no_sleep
    )
    return DigiKeyClient(
        "CID", "SECRET", cache or InMemoryApiCache(), limiter=fast_limiter(), http=http, tokens=tokens, sleep=no_sleep
    )


# ---------------------------------------------------------------- parsing


def test_parse_one_record_per_packaging_and_marketplace_flag():
    records = parse_keyword_response("NE555P", fx("kw_ne555p"), NOW)
    assert len(records) == 2
    ti = next(r for r in records if r.manufacturer == "Texas Instruments")
    assert ti.distributor_type == "authorized" and ti.supplier_name == "Digi-Key"
    assert ti.stock_qty == 41979 and ti.moq == 1
    assert ti.price_breaks[0].unit_price == Decimal("55.2") and ti.price_breaks[0].currency == "INR"
    assert ti.lead_time_days == 26 * 7
    assert ti.supplier_part_number == "296-NE555P-ND"
    assert ti.product_url.startswith("https://www.digikey.in/")
    assert "Packaging: Tube" in ti.notes
    assert ti.country == "US"

    mkt = next(r for r in records if r.manufacturer == "GOODWORK")
    assert mkt.distributor_type == "unknown"  # third-party Marketplace seller
    assert "Marketplace" in mkt.supplier_name and "third party" in mkt.notes
    assert mkt.moq == 50
    assert mkt.lead_time_days is None  # "0" weeks = unknown
    assert mkt.country is None


def test_parse_in_stock_stm32():
    [r] = parse_keyword_response("STM32F103C8T6", fx("kw_stm32f103c8t6"), NOW)
    assert r.stock_qty == 8550
    assert r.datasheet_url and r.datasheet_url.endswith(".pdf")
    assert [b.qty for b in r.price_breaks] == sorted(b.qty for b in r.price_breaks)


def test_parse_not_found():
    assert parse_keyword_response("ZZNOTAPART123XYZ", fx("kw_not_found"), NOW) == []


def test_parse_variants_when_no_exact_match():
    data = fx("kw_ne555p")
    data["ExactMatches"] = []
    records = parse_keyword_response("NE555PX", data, NOW)
    assert records and all(r.confidence == 0.5 for r in records)


# ---------------------------------------------------------------- client + token


async def test_search_sends_locale_and_token_then_cache_hit():
    fake = FakeDigiKey()
    client = make_client(fake)
    first = await client.search_mpn("ne555p")
    second = await client.search_mpn("NE555P")
    assert fake.token_calls == 1 and len(fake.search_calls) == 1
    h = fake.search_calls[0].headers
    assert h["Authorization"] == "Bearer tok-1"
    assert h["X-DIGIKEY-Client-Id"] == "CID"
    assert (h["X-DIGIKEY-Locale-Site"], h["X-DIGIKEY-Locale-Currency"]) == ("IN", "INR")
    assert json.loads(fake.search_calls[0].content)["Keywords"] == "NE555P"
    assert second[0].from_cache and second[0].fetched_at == first[0].fetched_at


async def test_token_reused_then_refreshed_near_expiry():
    fake = FakeDigiKey()
    clock = Clock()
    client = make_client(fake, clock)
    await client.search_mpn("NE555P")
    await client.search_mpn("STM32F103C8T6")
    assert fake.token_calls == 1  # reused
    clock.now += 599 - 30  # inside the 60 s safety margin
    await client.search_mpn("ZZNOTAPART123XYZ")
    assert fake.token_calls == 2
    assert fake.search_calls[-1].headers["Authorization"] == "Bearer tok-2"


async def test_401_gets_new_token_and_retries_once():
    fake = FakeDigiKey([httpx.Response(401), httpx.Response(200, json=fx("kw_ne555p"))])
    records = await make_client(fake).search_mpn("NE555P")
    assert records
    assert fake.token_calls == 2


async def test_second_401_raises_without_secrets():
    fake = FakeDigiKey([httpx.Response(401), httpx.Response(401)])
    with pytest.raises(ProviderError) as e:
        await make_client(fake).search_mpn("NE555P")
    assert e.value.status == 401
    assert "SECRET" not in str(e.value) and "tok-" not in str(e.value)


async def test_bad_credentials_fail_clearly():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"ErrorMessage": "Invalid clientId"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    tm = TokenManager("CID", "SECRET", http, "https://api.digikey.com", limiter=fast_limiter(), sleep=no_sleep)
    with pytest.raises(ProviderError) as e:
        await tm.get()
    assert e.value.status == 401


async def test_filter_options_not_cached():
    cache = InMemoryApiCache()
    fake = FakeDigiKey([httpx.Response(200, json={**fx("kw_ne555p"), "FilterOptions": {"huge": [1] * 100}})])
    await make_client(fake, cache=cache).search_mpn("NE555P")
    [row] = cache._rows.values()
    assert "FilterOptions" not in row[0]


# ---------------------------------------------------------------- INR pricing (regression, 2026-12-21)
# digikey.in has its own INR price list; it is NOT the USD list times an exchange rate.
# 497-6063-ND @100 on 2026-12-21: digikey.in ₹504.8102 (also in the recorded IN/INR response);
# USD list $5.7193, and $5.7193 x 93.56 = ₹535.10, which is what a USD-converted view shows.


def test_digikey_inr_price_is_digikeys_own_list_not_converted_usd():
    from supplier_agent.models import RequestItem
    from supplier_agent.ranking import rank_offers

    [r] = parse_keyword_response("STM32F103C8T6", fx("kw_stm32f103c8t6"), NOW)
    brk100 = next(b for b in r.price_breaks if b.qty == 100)
    assert (brk100.unit_price, brk100.currency) == (Decimal("504.8102"), "INR")
    # even with a USD rate on hand, INR prices are used as-is (rate 1), never re-derived from USD
    rates = {"INR": Decimal(1), "USD": Decimal("93.56")}
    [o] = rank_offers([r], RequestItem(mpn="STM32F103C8T6", qty=100), rates, today=NOW.date())
    assert o.fx_rate_to_inr == Decimal(1)
    assert o.record.unit_price_at_qty == Decimal("504.8102")
    assert o.record.total_inr_at_qty == Decimal("50481.02")  # not 53,509.54 (USD 5.7193 x 93.56 x 100)


@pytest.mark.parametrize(
    "locale",
    [
        {"Site": "US", "Language": "en", "Currency": "USD"},  # what the API answers for site US, even if INR asked
        {"Site": "IN", "Language": "en", "Currency": "USD"},
        None,  # locale missing: never assume INR
    ],
)
def test_response_in_another_locale_is_rejected_not_relabelled(locale):
    data = fx("kw_stm32f103c8t6")
    if locale is None:
        data.pop("SearchLocaleUsed")
    else:
        data["SearchLocaleUsed"] = locale
    with pytest.raises(ProviderError, match="not the requested IN/INR"):
        parse_keyword_response("STM32F103C8T6", data, NOW)


async def test_wrong_locale_response_is_not_cached():
    usd = fx("kw_stm32f103c8t6")
    usd["SearchLocaleUsed"] = {"Site": "US", "Language": "en", "Currency": "USD"}
    fake = FakeDigiKey(search_responses=[httpx.Response(200, json=usd)])
    cache = InMemoryApiCache()
    client = make_client(fake, cache=cache)
    with pytest.raises(ProviderError):
        await client.search_mpn("STM32F103C8T6")
    records = await client.search_mpn("STM32F103C8T6")  # next call fetches again (fixture is IN/INR)
    assert len(fake.search_calls) == 2 and records[0].price_breaks[0].currency == "INR"
