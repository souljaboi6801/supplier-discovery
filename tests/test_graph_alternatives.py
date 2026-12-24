"""Alternatives branch: only for items with no eligible offer; priced live; accepted only by an explicit pick."""

from datetime import date

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from supplier_agent.graph import build_graph
from supplier_agent.graph.checkpoint import make_serde
from supplier_agent.graph.nodes.alternatives import FoundAlternatives
from supplier_agent.graph.nodes.review import decision_errors
from supplier_agent.models import (
    AltCandidate,
    RequestItem,
    ReviewDecision,
    SearchRequest,
)
from tests.test_graph import TODAY, StaticFx, config, providers


def cand(mpn, verdict="similar", **kw):
    return AltCandidate(mpn=mpn, manufacturer=kw.pop("manufacturer", None), verdict=verdict, score=0.9,
                        headline=f"{mpn} {verdict}", differences=["supply narrower"],
                        not_proven=["pin functions not checked"], **kw)


class FakeFinder:
    def __init__(self, found=None, fail=False):
        self.found, self.fail, self.calls = found or FoundAlternatives(), fail, []

    async def find(self, mpn, manufacturer):
        self.calls.append(mpn)
        if self.fail:
            raise RuntimeError("boom")
        return self.found


REQ = SearchRequest(items=[RequestItem(mpn="NE555P", qty=10), RequestItem(mpn="GONE123", qty=10)],
                    deadline=date(2027, 1, 31))


def graph_with(finder, saver=None):
    return build_graph(providers(), StaticFx(), checkpointer=saver or InMemorySaver(serde=make_serde()),
                       today=lambda: TODAY, alternatives=finder)


async def test_only_unfillable_items_get_alternatives_priced_and_verified():
    finder = FakeFinder(FoundAlternatives(candidates=[cand("NE555P")]))
    out = await graph_with(finder).ainvoke({"request": REQ}, config("a1"))
    assert finder.calls == ["GONE123"]  # NE555P has offers: no alternatives searched for it
    [alt] = out["alternatives"]
    assert alt.item_index == 1 and alt.for_mpn == "GONE123" and alt.candidate.mpn == "NE555P"
    assert alt.best is not None and all(o.offer_id.startswith("alt:NE555P:") for o in alt.result.offers)
    assert out["violations"] == []  # alternative offers went through the same number guardrail


async def test_review_shows_alternatives_and_never_picks_one_by_default():
    saver = InMemorySaver(serde=make_serde())
    g = graph_with(FakeFinder(FoundAlternatives(candidates=[cand("NE555P")])), saver)
    await g.ainvoke({"request": REQ}, config("a2"))
    snap = await g.aget_state(config("a2"))
    payload = snap.tasks[0].interrupts[0].value
    item = payload["items"][1]
    assert item["eligible_offers"] == [] and item["alternatives"][0]["mpn"] == "NE555P"
    assert "NOT drop-in" in item["alternatives"][0]["verdict_label"]
    assert "never chosen for you" in payload["alternatives_note"]
    out = await g.ainvoke(Command(resume={"action": "approve"}), config("a2"))
    assert [s.item.mpn for s in out["selected"]] == ["NE555P"]  # item 0 only; GONE123 left unfilled
    assert all(s.alternative_for is None for s in out["selected"])


async def test_explicit_pick_accepts_the_alternative():
    saver = InMemorySaver(serde=make_serde())
    g = graph_with(FakeFinder(FoundAlternatives(candidates=[cand("NE555P", "drop_in")])), saver)
    out = await g.ainvoke({"request": REQ}, config("a3"))
    alt_offer = out["alternatives"][0].best.offer_id
    decision = ReviewDecision(action="approve", selections={1: alt_offer})
    assert decision_errors(out["results"], decision, out["alternatives"]) == []
    assert decision_errors(out["results"], decision) != []  # without the alternatives it is unknown
    out = await g.ainvoke(Command(resume=decision.model_dump()), config("a3"))
    picked = next(s for s in out["selected"] if s.item_index == 1)
    assert picked.alternative_for == "GONE123" and picked.verdict == "drop_in"
    assert picked.item.mpn == "GONE123" and picked.offer.record.mpn == "NE555P"


async def test_alt_offer_for_wrong_item_is_rejected():
    g = graph_with(FakeFinder(FoundAlternatives(candidates=[cand("NE555P")])))
    out = await g.ainvoke({"request": REQ}, config("a4"))
    wrong = ReviewDecision(action="approve", selections={0: out["alternatives"][0].best.offer_id})
    assert decision_errors(out["results"], wrong, out["alternatives"]) != []


async def test_finder_failure_or_nothing_found_is_a_note_not_a_crash():
    out = await graph_with(FakeFinder(fail=True)).ainvoke({"request": REQ}, config("a5"))
    assert out["alternatives"] == [] and "alternatives search failed (RuntimeError)" in out["alt_notes"][0]
    out = await graph_with(FakeFinder(FoundAlternatives(note="category not supported"))).ainvoke(
        {"request": REQ}, config("a6"))
    assert out["alt_notes"] == ["GONE123: no checked alternative: category not supported"]
    assert out["status"] == "awaiting_review"


async def test_without_finder_graph_is_unchanged():
    out = await build_graph(providers(), StaticFx(), today=lambda: TODAY, human_review=False).ainvoke({"request": REQ})
    assert "alternatives" not in out
