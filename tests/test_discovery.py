import json

import httpx

from supplier_agent.db import InMemoryApiCache
from supplier_agent.rag.discovery import (
    dk_number,
    find_candidates,
    identity_filters,
    leaf_category,
    shortlist,
)
from supplier_agent.sources.digikey import DigiKeyClient, TokenManager
from tests.conftest import fast_limiter, load_fixture, no_sleep

TARGET = load_fixture("digikey", "kw_stm32f103c8t6")["ExactMatches"][0]
PARAM = load_fixture("digikey", "param_mcu_48lqfp_m3")


def test_dk_number():
    assert dk_number("64KB (64K x 8)") == 64000
    assert dk_number("20K x 8") == 20000
    assert dk_number("800mA") == 0.8 and dk_number("1A") == 1
    assert dk_number("-") is None


def test_leaf_category_and_identity_filters():
    assert leaf_category(TARGET) == (685, "Microcontrollers")
    names = [(n, pid) for n, pid, _ in identity_filters("mcu", TARGET)]
    assert names == [("Package / Case", 16), ("Core Processor", 506)]


def test_shortlist_drops_target_and_downgrades_and_prefers_family():
    d = shortlist("mcu", TARGET, PARAM["Products"], n=5)
    mpns = [c.mpn for c in d.candidates]
    assert "STM32F103C8T6" not in mpns and "the target itself" in d.skipped["STM32F103C8T6"]
    assert "RAM Size" in d.skipped["LPC1517JBD48E"]  # 12K x 8 < 20K x 8 on the distributor listing
    assert "Program Memory Size" in d.skipped["STM32F100C6T6BTR"]
    assert all(m.startswith("STM32F103") for m in mpns[:3])  # same family first
    assert {"STM32F103CBT7", "STM32F103CBT6TR", "STM32F103C8T7TR"} <= set(mpns)
    assert all(c.datasheet_url for c in d.candidates)


class Fake:
    def __init__(self):
        self.bodies = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/oauth2/token":
            return httpx.Response(200, json={"access_token": "t", "expires_in": 599, "token_type": "Bearer"})
        body = json.loads(request.content)
        self.bodies.append(body)
        if "FilterOptionsRequest" in body:
            return httpx.Response(200, json=load_fixture("digikey", "param_mcu_48lqfp_m3"))
        return httpx.Response(200, json=load_fixture("digikey", "kw_stm32f103c8t6"))


def client(fake: Fake) -> DigiKeyClient:
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake.handler))
    tokens = TokenManager("CID", "SECRET", http, "https://api.digikey.com", limiter=fast_limiter(), sleep=no_sleep)
    return DigiKeyClient("CID", "SECRET", InMemoryApiCache(), limiter=fast_limiter(), http=http, tokens=tokens,
                         sleep=no_sleep)


async def test_find_candidates_end_to_end_with_recorded_responses():
    fake = Fake()
    dk = client(fake)
    d = await find_candidates("STM32F103C8T6", "mcu", dk, n=5)
    assert d.dk_category == "Microcontrollers"
    assert d.filters == ["Package / Case = 48-LQFP", "Core Processor = ARM® Cortex®-M3"]
    assert len(d.candidates) == 5
    req = fake.bodies[-1]["FilterOptionsRequest"]
    assert req["CategoryFilter"] == [{"Id": "685"}] and req["MinimumQuantityAvailable"] == 1
    assert {f["ParameterId"] for f in req["ParameterFilterRequest"]["ParameterFilters"]} == {16, 506}
    again = await find_candidates("STM32F103C8T6", "mcu", dk, n=5)  # served from the cache
    assert len(fake.bodies) == 2 and [c.mpn for c in again.candidates] == [c.mpn for c in d.candidates]


class NotListed:
    async def exact_products(self, mpn):
        return []

    async def search_parametric(self, *a, **k):
        raise AssertionError("must not search without a target listing")


async def test_target_not_on_digikey():
    d = await find_candidates("GD32F103C8T6", "mcu", NotListed())
    assert d.candidates == [] and "not listed" in d.note


def test_dash_series_is_no_series():
    t = dict(TARGET, Series={"Name": "-"})
    products = [dict(p, Series={"Name": "-"}) for p in PARAM["Products"]]
    assert not any(c.same_series for c in shortlist("mcu", t, products).candidates)
