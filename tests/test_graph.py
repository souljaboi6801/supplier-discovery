"""End-to-end graph tests with recorded provider data, fake LLM and in-memory checkpointer."""

import asyncio
from datetime import UTC, date, datetime
from decimal import Decimal

import httpx
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from supplier_agent.db import InMemoryApiCache
from supplier_agent.fx import FxRates
from supplier_agent.graph import build_graph
from supplier_agent.graph.checkpoint import make_serde
from supplier_agent.graph.nodes.parse import ParsedItem, ParsedRequest
from supplier_agent.models import RequestItem, SearchRequest
from supplier_agent.sources import digikey, element14, mouser
from supplier_agent.sources.http import ProviderError
from tests.conftest import fast_limiter, load_fixture, no_sleep

NOW = datetime(2026, 12, 17, tzinfo=UTC)
TODAY = date(2026, 12, 17)
FIX = {"NE555P": "ne555p", "STM32F103C8T6": "stm32f103c8t6"}


class RecordedProvider:
    """Parses recorded fixtures like the real client would. Tracks concurrency."""

    active = 0
    peak = 0

    def __init__(self, name: str, fail: bool = False) -> None:
        self.name, self.fail = name, fail

    async def search_mpn(self, mpn: str):
        RecordedProvider.active += 1
        RecordedProvider.peak = max(RecordedProvider.peak, RecordedProvider.active)
        try:
            await asyncio.sleep(0.01)
            if self.fail:
                raise ProviderError(self.name, "daily limit reached", 429)
            m = FIX.get(mpn, "not_found")
            if self.name == "mouser":
                return mouser.parse_search_response(mpn, load_fixture("mouser", m), NOW)
            if self.name == "digikey":
                return digikey.parse_keyword_response(mpn, load_fixture("digikey", f"kw_{m}"), NOW)
            return element14.parse_search_response(mpn, load_fixture("element14", m), "in.element14.com", NOW)
        finally:
            RecordedProvider.active -= 1


class StaticFx:
    async def to_inr(self, currencies):
        return {"INR": Decimal(1)}


class FakeLLM:
    def __init__(self, result: ParsedRequest) -> None:
        self.result = result
        self.calls = 0

    async def structured(self, schema, messages, max_tokens=0):
        self.calls += 1
        return self.result


def providers(**fail):
    return {n: RecordedProvider(n, fail=fail.get(n, False)) for n in ("mouser", "digikey", "element14")}


def config(thread="t1"):
    return {"configurable": {"thread_id": thread}}


async def test_structured_request_ranks_three_providers_in_parallel():
    RecordedProvider.peak = 0
    graph = build_graph(providers(), StaticFx(), checkpointer=InMemorySaver(serde=make_serde()), today=lambda: TODAY)
    req = SearchRequest(
        items=[RequestItem(mpn="STM32F103C8T6", qty=100), RequestItem(mpn="NE555P", qty=100)],
        deadline=date(2027, 1, 31),
    )
    out = await graph.ainvoke({"request": req}, config())

    assert out["status"] == "awaiting_review"
    assert out["violations"] == []  # output guardrail: every number traced
    assert RecordedProvider.peak >= 3  # fetches really ran at the same time
    assert len(out["fetches"]) == 6  # 2 items x 3 providers

    stm32, ne555 = out["results"]
    assert {o.record.source_name for o in stm32.offers} == {"mouser", "digikey", "element14"}
    assert stm32.best is not None and stm32.best.rank == 1
    assert stm32.best.record.source_name in ("digikey", "element14")  # Mouser has 0 stock
    for o in stm32.offers:
        if o.eligible:  # every number traced to a source record
            assert o.record.total_inr_at_qty == (o.record.unit_price_at_qty * o.order_qty).quantize(Decimal("0.01"))
    assert ne555.best.record.distributor_type == "authorized"


async def test_state_is_checkpointed_and_loads_back():
    saver = InMemorySaver(serde=make_serde())
    graph = build_graph(providers(), StaticFx(), checkpointer=saver, today=lambda: TODAY)
    await graph.ainvoke({"request": SearchRequest(items=[RequestItem(mpn="NE555P", qty=10)])}, config("t2"))
    snap = await graph.aget_state(config("t2"))
    assert snap.values["status"] == "awaiting_review"
    assert snap.next == ("human_review",)  # paused at the gate
    assert snap.values["results"][0].best.record.mpn == "NE555P"
    history = [s async for s in graph.aget_state_history(config("t2"))]
    assert len(history) >= 4  # one checkpoint per step


async def test_one_provider_failing_does_not_sink_the_search():
    graph = build_graph(providers(digikey=True), StaticFx(), today=lambda: TODAY, human_review=False)
    out = await graph.ainvoke({"request": SearchRequest(items=[RequestItem(mpn="NE555P", qty=10)])})
    [res] = out["results"]
    assert res.errors == ["digikey HTTP 429: daily limit reached"]
    assert {o.record.source_name for o in res.offers} == {"mouser", "element14"}


async def test_free_text_goes_through_llm_and_code_checks():
    llm = FakeLLM(
        ParsedRequest(
            items=[ParsedItem(mpn="NE555P", qty=100, manufacturer=None), ParsedItem(mpn="LM317", qty=5, manufacturer=None)],
            deadline="2027-01-31",
        )
    )
    graph = build_graph(providers(), StaticFx(), llm=llm, today=lambda: TODAY, human_review=False)
    out = await graph.ainvoke({"query": "I need 100 NE555P by end of January"})
    assert llm.calls == 1
    assert [r.item.mpn for r in out["results"]] == ["NE555P"]  # invented LM317 dropped
    assert any("LM317" in n for n in out["parse_notes"])
    assert out["request"].deadline == date(2027, 1, 31)


async def test_unparseable_request_stops_before_fetching():
    llm = FakeLLM(ParsedRequest(items=[], deadline=None))
    graph = build_graph(providers(), StaticFx(), llm=llm, today=lambda: TODAY)
    out = await graph.ainvoke({"query": "hello there"})
    assert out["status"] == "failed" and not out.get("fetches") and not out.get("results")


async def test_fx_rates_called_only_for_foreign_currencies():
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.params["base"])
        return httpx.Response(200, json={"base": "USD", "rates": {"INR": 85.25}})

    fx = FxRates(InMemoryApiCache(), http=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
                 limiter=fast_limiter(), sleep=no_sleep)
    assert await fx.to_inr({"INR"}) == {"INR": Decimal(1)}
    assert calls == []
    rates = await fx.to_inr({"INR", "USD"})
    rates2 = await fx.to_inr({"usd"})
    assert rates["USD"] == Decimal("85.25") and rates2["USD"] == Decimal("85.25")
    assert calls == ["USD"]  # second lookup served from cache


# ---------------------------------------------------------------- human review


async def _paused(thread: str, saver):
    graph = build_graph(providers(), StaticFx(), checkpointer=saver, today=lambda: TODAY)
    req = SearchRequest(
        items=[RequestItem(mpn="STM32F103C8T6", qty=100), RequestItem(mpn="NE555P", qty=100)],
        deadline=date(2027, 1, 31),  # Mouser STM32 (0 stock, 280-day lead) misses it
    )
    out = await graph.ainvoke({"request": req}, config(thread))
    return graph, out


async def test_pause_payload_lists_eligible_offers():
    _, out = await _paused("r0", InMemorySaver(serde=make_serde()))
    [intr] = out["__interrupt__"]
    payload = intr.value
    assert payload["actions"] == ["approve", "reject"]
    first = payload["items"][0]
    assert first["mpn"] == "STM32F103C8T6" and first["best_offer_id"]
    assert all(o["offer_id"] and o["total_inr"] for o in first["eligible_offers"])


async def test_approve_defaults_to_rank_one_and_survives_restart():
    saver = InMemorySaver(serde=make_serde())
    _, before = await _paused("r1", saver)
    best_ids = [r.best.offer_id for r in before["results"]]
    # a NEW graph object with the same checkpointer = server restarted in between
    graph2 = build_graph(providers(), StaticFx(), checkpointer=saver, today=lambda: TODAY)
    out = await graph2.ainvoke(Command(resume={"action": "approve"}), config("r1"))
    assert out["status"] == "approved"
    assert [s.offer.offer_id for s in out["selected"]] == best_ids


async def test_approve_with_user_selection():
    saver = InMemorySaver(serde=make_serde())
    graph, before = await _paused("r2", saver)
    second = [o for o in before["results"][0].offers if o.eligible][1]
    out = await graph.ainvoke(Command(resume={"action": "approve", "selections": {0: second.offer_id}}), config("r2"))
    assert out["selected"][0].offer.offer_id == second.offer_id
    assert out["selected"][1].offer.rank == 1  # item 1 not chosen -> rank 1


async def test_reject_selects_nothing():
    saver = InMemorySaver(serde=make_serde())
    graph, _ = await _paused("r3", saver)
    out = await graph.ainvoke(Command(resume={"action": "reject", "comment": "too pricey"}), config("r3"))
    assert out["status"] == "rejected" and out["selected"] == []
    assert out["review"].comment == "too pricey"


async def test_decision_errors_catch_bad_choices():
    from supplier_agent.graph.nodes.review import decision_errors
    from supplier_agent.models import ReviewDecision

    _, out = await _paused("r4", InMemorySaver(serde=make_serde()))
    results = out["results"]
    mouser = next(o for o in results[0].offers if o.record.source_name == "mouser")  # ineligible: 0 stock
    errs = decision_errors(
        results, ReviewDecision(action="approve", selections={0: mouser.offer_id, 1: "nope", 9: "x"})
    )
    assert any("not eligible" in e for e in errs)
    assert any("no offer 'nope'" in e for e in errs)
    assert "No item 9" in errs


async def test_guardrails_in_graph_reject_bad_items():
    graph = build_graph(providers(), StaticFx(), today=lambda: TODAY, human_review=False)
    req = SearchRequest(
        items=[RequestItem(mpn="NE555P", qty=2_000_000), RequestItem(mpn="<script>", qty=5),
               RequestItem(mpn="NE555P", qty=10), RequestItem(mpn="ne555p", qty=5)],
        deadline=date(2020, 1, 1),
    )
    out = await graph.ainvoke({"request": req})
    assert [(r.item.mpn, r.item.qty) for r in out["results"]] == [("NE555P", 15)]
    notes = " | ".join(out["parse_notes"])
    assert "between 1 and 1,000,000" in notes and "not a valid part number" in notes
    assert "listed twice" in notes and "in the past" in notes
