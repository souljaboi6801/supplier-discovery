"""Research branch: only for items Tier 1 leaves short; web offers ranked, checked, and shown with notes."""

from datetime import UTC, date, datetime
from decimal import Decimal

from langgraph.checkpoint.memory import InMemorySaver

from supplier_agent.graph import build_graph
from supplier_agent.graph.checkpoint import make_serde
from supplier_agent.graph.nodes.alternatives import FoundAlternatives
from supplier_agent.models import PriceBreak, RequestItem, SearchRequest, SupplierRecord
from supplier_agent.sources.research import ResearchResult
from tests.test_graph import TODAY, StaticFx, config, providers
from tests.test_graph_alternatives import FakeFinder, cand


def web_record(mpn, price="20", stock=5000):
    return SupplierRecord(supplier_name="Shop A", distributor_type="unknown", mpn=mpn,
                          price_breaks=[PriceBreak(qty=1, unit_price=Decimal(price), currency="INR")], stock_qty=stock,
                          product_url="https://shop-a.example.in/p", source_tier=2, source_name="web:shop-a.example.in",
                          fetched_at=datetime(2026, 12, 17, tzinfo=UTC), notes="page JSON-LD (schema.org Offer)")


class FakeResearcher:
    def __init__(self, records=None, fail=False):
        self.records, self.fail, self.calls = records or [], fail, []

    async def research(self, mpn, qty):
        self.calls.append(mpn)
        if self.fail:
            raise RuntimeError("boom")
        return ResearchResult(records=[r for r in self.records if r.mpn == mpn], notes=["shop-a.example.in: 1 exact offer"])


REQ = SearchRequest(items=[RequestItem(mpn="NE555P", qty=10), RequestItem(mpn="GONE123", qty=10)],
                    deadline=date(2027, 1, 31))


def graph(researcher, finder=None):
    return build_graph(providers(), StaticFx(), checkpointer=InMemorySaver(serde=make_serde()), today=lambda: TODAY,
                       research=researcher, alternatives=finder)


async def test_research_only_for_short_items_and_offers_ranked():
    r = FakeResearcher([web_record("GONE123")])
    finder = FakeFinder(FoundAlternatives(candidates=[cand("NE555P")]))
    g = graph(r, finder)
    out = await g.ainvoke({"request": REQ}, config("r1"))
    assert r.calls == ["GONE123"]  # NE555P has enough Tier 1 offers
    gone = out["results"][1]
    [web] = [o for o in gone.offers if o.record.source_tier == 2]
    assert web.eligible and web.record.total_inr_at_qty == 200 and web.offer_id == "web:shop-a.example.in:GONE123"
    assert out["violations"] == []
    assert finder.calls == []  # research found a deliverable offer: no alternatives needed
    assert out["research_notes"] == ["GONE123: shop-a.example.in: 1 exact offer"]
    snap = await g.aget_state(config("r1"))
    assert "GONE123: shop-a.example.in: 1 exact offer" in snap.tasks[0].interrupts[0].value["notes"]


async def test_nothing_found_falls_through_to_alternatives():
    finder = FakeFinder(FoundAlternatives(candidates=[cand("NE555P")]))
    out = await graph(FakeResearcher(), finder).ainvoke({"request": REQ}, config("r2"))
    assert finder.calls == ["GONE123"] and out["alternatives"]


async def test_research_failure_is_a_note():
    out = await graph(FakeResearcher(fail=True)).ainvoke({"request": REQ}, config("r3"))
    assert out["research_notes"] == ["GONE123: web research failed (RuntimeError)"]
    assert out["status"] == "awaiting_review"


async def test_threshold_controls_when_research_runs():
    r = FakeResearcher()
    g = build_graph(providers(), StaticFx(), today=lambda: TODAY, human_review=False, research=r, research_min_offers=1)
    await g.ainvoke({"request": SearchRequest(items=[RequestItem(mpn="NE555P", qty=10)])})
    assert r.calls == []
