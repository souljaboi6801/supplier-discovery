"""element14 client tests using recorded India-store responses."""

from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest

from supplier_agent.db import InMemoryApiCache
from supplier_agent.sources.element14 import Element14Client, parse_search_response
from supplier_agent.sources.http import ProviderError
from tests.conftest import fast_limiter, load_fixture, no_sleep

NOW = datetime(2026, 12, 17, tzinfo=UTC)
STORE = "in.element14.com"
FIX = {"NE555P": "ne555p", "STM32F103C8T6": "stm32f103c8t6", "LM358": "lm358"}


def fx(name: str) -> dict:
    return load_fixture("element14", name)


class FakeE14:
    def __init__(self, responses: list[httpx.Response] | None = None) -> None:
        self.calls: list[httpx.Request] = []
        self.responses = responses

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        if self.responses:
            return self.responses.pop(0)
        mpn = request.url.params["term"].removeprefix("manuPartNum:")
        return httpx.Response(200, json=fx(FIX.get(mpn, "not_found")))


def make_client(fake: FakeE14) -> Element14Client:
    return Element14Client(
        "E14-KEY-XYZ",
        InMemoryApiCache(),
        limiter=fast_limiter(),
        http=httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)),
        sleep=no_sleep,
    )


def test_parse_exact_match_only():
    records = parse_search_response("NE555P", fx("ne555p"), STORE, NOW)
    assert {r.mpn for r in records} == {"NE555P"}  # NE555PSR / NE555PWR dropped
    [r] = records
    assert r.manufacturer == "TEXAS INSTRUMENTS"
    assert r.stock_qty == 9227 and r.moq == 1
    assert r.price_breaks[0].qty == 1 and r.price_breaks[0].unit_price == Decimal("57.5")
    assert r.price_breaks[0].currency == "INR"  # from the store, not the response
    assert r.lead_time_days == 106
    assert r.country == "GB"  # only the UK warehouse has stock
    # verified in a browser: redirects to the real product page ('/dp/3006909' alone is a 404)
    assert r.product_url == "https://in.element14.com/texas-instruments/ne555p/x/dp/3006909"
    assert r.supplier_part_number == "3006909"
    assert r.distributor_type == "authorized" and r.source_name == "element14"


def test_parse_stm32_has_datasheet():
    records = parse_search_response("STM32F103C8T6", fx("stm32f103c8t6"), STORE, NOW)
    assert records and all(r.mpn == "STM32F103C8T6" for r in records)
    assert records[0].stock_qty == 89645
    assert records[0].datasheet_url


def test_parse_variants_when_no_exact():
    # recorded response has 39 LM358* listings but no bare "LM358"
    records = parse_search_response("LM358", fx("lm358"), STORE, NOW)
    assert len(records) == 39
    assert all(r.confidence == 0.5 and "Not an exact match" in r.notes for r in records)


def test_trailing_dot_listing_counts_as_exact():
    records = parse_search_response("LM358DR2G", fx("lm358"), STORE, NOW)
    assert {r.mpn for r in records} == {"LM358DR2G", "LM358DR2G."}
    assert all(r.confidence == 1.0 for r in records)


def test_parse_not_found():
    assert parse_search_response("ZZNOTAPART123XYZ", fx("not_found"), STORE, NOW) == []


def test_unknown_store_rejected():
    with pytest.raises(ValueError, match="unknown element14 store"):
        Element14Client("k", InMemoryApiCache(), store="xx.example.com")


async def test_request_params_and_cache_hit():
    fake = FakeE14()
    client = make_client(fake)
    await client.search_mpn("ne555p")
    second = await client.search_mpn("NE555P")
    assert len(fake.calls) == 1 and second[0].from_cache
    p = fake.calls[0].url.params
    assert p["term"] == "manuPartNum:NE555P"
    assert p["storeInfo.id"] == STORE
    assert p["callInfo.responseDataFormat"] == "json"
    assert p["callInfo.apiKey"] == "E14-KEY-XYZ"


async def test_fault_raises_without_key():
    fault = {"Fault": {"Code": "403", "Description": "Developer Inactive"}}
    fake = FakeE14([httpx.Response(200, json=fault)])
    with pytest.raises(ProviderError) as e:
        await make_client(fake).search_mpn("NE555P")
    assert "Developer Inactive" in str(e.value)
    assert "E14-KEY-XYZ" not in str(e.value)


async def test_http_403_not_retried():
    fake = FakeE14([httpx.Response(403)])
    with pytest.raises(ProviderError) as e:
        await make_client(fake).search_mpn("NE555P")
    assert e.value.status == 403 and len(fake.calls) == 1


def test_product_url_slugs_awkward_mpns():
    from supplier_agent.sources.element14 import product_url

    assert product_url(STORE, "MICROCHIP", "MCP2551-I/SN", "1234") == "https://in.element14.com/microchip/mcp2551-i-sn/x/dp/1234"
    assert product_url(STORE, "ANALOG DEVICES", "LTC6655BHMS8-2.5#PBF", "9") == (
        "https://in.element14.com/analog-devices/ltc6655bhms8-2-5-pbf/x/dp/9"
    )
    assert product_url(STORE, None, None, None) is None
