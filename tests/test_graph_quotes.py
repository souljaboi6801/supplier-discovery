"""Quote-file records in the graph: ranked with API offers, source = file, checked by the output guardrail."""

from datetime import date
from pathlib import Path

from langgraph.checkpoint.memory import InMemorySaver

from supplier_agent.graph import build_graph
from supplier_agent.graph.checkpoint import make_serde
from supplier_agent.graph.nodes.review import apply_decision
from supplier_agent.guardrails import verify_results
from supplier_agent.models import RequestItem, ReviewDecision, SearchRequest
from supplier_agent.sources.quotes import parse_quote
from tests.test_graph import TODAY, StaticFx, config, providers

QUOTE = parse_quote((Path(__file__).parent / "fixtures" / "quotes" / "acme_quote.pdf").read_bytes(), "acme_quote.pdf",
                    today=TODAY)


async def run(req):
    g = build_graph(providers(), StaticFx(), checkpointer=InMemorySaver(serde=make_serde()), today=lambda: TODAY)
    return await g.ainvoke({"request": req, "quotes": QUOTE.records}, config("q1"))


async def test_quote_rows_appear_in_ranking_with_source_file():
    out = await run(SearchRequest(items=[RequestItem(mpn="NE555P", qty=500), RequestItem(mpn="stm32f103c8t6 ", qty=1000)],
                                  deadline=date(2027, 3, 31)))
    assert out["violations"] == []  # quote numbers traced to the parsed file records
    ne, stm = out["results"]
    q = next(o for o in ne.offers if o.record.source_name == "quote")
    assert q.record.source_tier == 3 and q.record.supplier_name == "Acme Components Pvt Ltd"
    assert q.offer_id == "quote:acme-components-pvt-ltd:NE555P"
    assert q.record.total_inr_at_qty == 4900  # 500 x INR 9.80, from the quote
    assert "Seller is not an authorized distributor (unknown)" in q.reasons
    sq = next(o for o in stm.offers if o.record.source_name == "quote")
    assert sq.eligible and sq.record.unit_price_at_qty == 182.5  # 1000 -> first break; lead 56 d within deadline
    assert "acme_quote.pdf" in sq.record.notes


async def test_quote_lead_time_vs_deadline_and_user_can_pick_it():
    out = await run(SearchRequest(items=[RequestItem(mpn="STM32F103C8T6", qty=1000)], deadline=date(2027, 1, 31)))
    sq = next(o for o in out["results"][0].offers if o.record.source_name == "quote")
    assert not sq.eligible and any("Lead time misses deadline" in r for r in sq.reasons)  # 56 days > deadline
    out = await run(SearchRequest(items=[RequestItem(mpn="NE555P", qty=500)]))
    q = next(o for o in out["results"][0].offers if o.record.source_name == "quote")
    [sel] = apply_decision(out["results"], ReviewDecision(action="approve", selections={0: q.offer_id}))
    assert sel.offer.record.source_name == "quote"


async def test_tampered_quote_price_is_caught():
    out = await run(SearchRequest(items=[RequestItem(mpn="NE555P", qty=500)]))
    res = out["results"][0]
    q = next(o for o in res.offers if o.record.source_name == "quote")
    bad = q.model_copy(update={"record": q.record.model_copy(update={"price_breaks": [
        q.record.price_breaks[0].model_copy(update={"unit_price": 1})]})})
    tampered = res.model_copy(update={"offers": [bad]})
    clean, violations = verify_results([tampered], out["fetches"], out["fx_rates"])
    assert clean[0].offers == [] and violations
