"""The core graph:

    input_guardrail -> parse_request
      -> fetch (Send: one per item x provider, in parallel)
      -> merge_and_normalise (adds the user's quote-file records as provider "quote"; FX rates)
      -> rank -> output_guardrail
      -> research (only items with fewer than research_min_offers eligible offers, and only if a researcher is given:
         Tavily finds pages, the subagent picks which to open, web_extract reads offers; re-ranked and re-checked)
      -> alternatives (only items with no eligible offer, and only if a finder is given)
      -> human_review (interrupt: approve / reject) -> END

Dependencies (provider clients, LLM, FX) are passed in, so tests use fakes.
human_review needs a checkpointer (it pauses the run); pass human_review=False to stop
after output_guardrail instead (evals).
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import date
from typing import Any, Protocol

from langgraph.graph import END, START, StateGraph
from langgraph.types import Send, interrupt

from supplier_agent.fx import FxRates
from supplier_agent.graph.nodes.alternatives import (
    AlternativeFinder,
    find_alternatives_for,
    needs_alternatives,
)
from supplier_agent.graph.nodes.parse import StructuredLLM, parse_free_text
from supplier_agent.graph.nodes.review import apply_decision, review_payload
from supplier_agent.graph.state import AgentState, FetchTask
from supplier_agent.guardrails import check_request, clean_query, verify_results
from supplier_agent.models import (
    FetchResult,
    ItemResult,
    RankedOffer,
    ReviewDecision,
    SupplierRecord,
)
from supplier_agent.ranking import rank_offers
from supplier_agent.sources.http import ProviderError
from supplier_agent.sources.research import Researcher


class Provider(Protocol):
    async def search_mpn(self, mpn: str) -> list[SupplierRecord]: ...


class Rates(Protocol):
    async def to_inr(self, currencies: set[str]) -> dict: ...


def build_graph(
    providers: dict[str, Provider],
    fx: Rates | FxRates,
    llm: StructuredLLM | None = None,
    checkpointer: Any = None,
    today: Callable[[], date] = date.today,
    human_review: bool = True,
    alternatives: AlternativeFinder | None = None,
    research: Researcher | None = None,
    research_min_offers: int = 2,
):
    async def input_guardrail(state: AgentState) -> dict:
        if state.get("request") is not None:
            return {"parse_notes": [], "status": "running"}
        text, notes = clean_query(state.get("query"))
        if not text:
            return {"query": "", "parse_notes": [*notes, "Empty request"], "status": "failed"}
        return {"query": text, "parse_notes": notes, "status": "running"}

    async def parse_request(state: AgentState) -> dict:
        if state.get("status") == "failed":
            return {}
        notes = list(state.get("parse_notes", []))
        request = state.get("request")
        if request is None:
            if llm is None:
                return {"parse_notes": [*notes, "Free-text requests need the LLM"], "status": "failed"}
            request, parse_notes = await parse_free_text(llm, state["query"] or "", today())
            notes += parse_notes
        if request is not None:
            if state.get("import_duty_pct") is not None:  # user setting, applied by code
                request = request.model_copy(update={"import_duty_pct": state["import_duty_pct"]})
            request, check_notes = check_request(request, today())
            notes += check_notes
        return {"request": request, "parse_notes": notes, "status": "running" if request else "failed"}

    def fan_out(state: AgentState):
        request = state.get("request")
        if request is None or state.get("status") == "failed":
            return END
        return [
            Send("fetch", FetchTask(item_index=i, mpn=item.mpn, provider=name))
            for i, item in enumerate(request.items)
            for name in providers
        ]

    async def fetch(task: FetchTask) -> dict:
        provider = providers[task["provider"]]
        try:
            records = await provider.search_mpn(task["mpn"])
            result = FetchResult(item_index=task["item_index"], provider=task["provider"], records=records)
        except ProviderError as e:  # message is safe: never contains URLs or keys
            result = FetchResult(item_index=task["item_index"], provider=task["provider"], error=str(e))
        except Exception as e:  # noqa: BLE001  one failing provider must not sink the search
            result = FetchResult(
                item_index=task["item_index"], provider=task["provider"], error=f"{task['provider']}: {type(e).__name__}"
            )
        return {"fetches": [result]}

    async def merge_and_normalise(state: AgentState) -> dict:
        quoted = quote_fetches(state.get("request"), state.get("quotes", []))
        fetches = [*state.get("fetches", []), *quoted]
        currencies = {b.currency for f in fetches for r in f.records for b in r.price_breaks}
        return {"fetches": quoted, "fx_rates": await fx.to_inr(currencies)}

    def rank_item(i: int, request: Any, fetches: list[FetchResult], rates: dict) -> ItemResult:
        item = request.items[i]
        mine = [f for f in fetches if f.item_index == i]
        records = _dedupe([r for f in mine for r in f.records])
        offers = _with_ids(rank_offers(records, item, rates, request.deadline, today(), request.import_duty_pct))
        return ItemResult(item=item, offers=offers, errors=[f.error for f in mine if f.error])

    async def rank(state: AgentState) -> dict:
        request = state["request"]
        assert request is not None
        fetches, rates = state.get("fetches", []), state.get("fx_rates", {})
        return {"results": [rank_item(i, request, fetches, rates) for i in range(len(request.items))]}

    def short_items(results: list[ItemResult]) -> list[int]:
        return [i for i, r in enumerate(results) if sum(o.eligible for o in r.offers) < research_min_offers]

    async def do_research(state: AgentState) -> dict:
        request = state["request"]
        assert request is not None and research is not None
        new_fetches, notes = [], []
        for i in short_items(state["results"]):
            item = request.items[i]
            try:
                rr = await research.research(item.mpn, item.qty)
            except Exception as e:  # noqa: BLE001  research is optional; never sink the search
                notes.append(f"{item.mpn}: web research failed ({type(e).__name__})")
                continue
            notes += [f"{item.mpn}: {n}" for n in rr.notes]
            if rr.records:
                new_fetches.append(FetchResult(item_index=i, provider="web", records=rr.records))
        if not new_fetches:
            return {"research_notes": notes}
        rates = dict(state.get("fx_rates", {}))
        missing = {b.currency for f in new_fetches for r in f.records for b in r.price_breaks} - set(rates)
        if missing:
            rates.update(await fx.to_inr(missing))
        fetches = [*state.get("fetches", []), *new_fetches]
        touched = {f.item_index for f in new_fetches}
        results = [rank_item(i, request, fetches, rates) if i in touched else r for i, r in enumerate(state["results"])]
        results, violations = verify_results(results, fetches, rates, request.import_duty_pct)
        old = state.get("violations", [])
        return {"fetches": new_fetches, "fx_rates": rates, "results": results, "research_notes": notes,
                "violations": [*old, *(v for v in violations if v not in old)]}

    async def output_guardrail(state: AgentState) -> dict:
        request = state["request"]
        results, violations = verify_results(
            state["results"], state.get("fetches", []), state.get("fx_rates", {}), request.import_duty_pct if request else None
        )
        return {"results": results, "violations": violations, "status": "awaiting_review"}

    async def find_alts(state: AgentState) -> dict:
        request = state["request"]
        assert request is not None and alternatives is not None
        out = await find_alternatives_for(request, state["results"], alternatives, providers, fx,
                                          state.get("fx_rates", {}), today, _dedupe, _with_ids)
        return {"alternatives": out["alternatives"], "alt_notes": out["alt_notes"], "fx_rates": out["fx_rates"],
                "violations": [*state.get("violations", []), *out["alt_violations"]]}

    after_guard = "human_review" if human_review else END

    def route_alternatives(state: AgentState):
        if alternatives is not None and needs_alternatives(state.get("results", [])):
            return "alternatives"
        return after_guard

    def route_after_guard(state: AgentState):
        if research is not None and short_items(state.get("results", [])):
            return "research"
        return route_alternatives(state)

    async def review(state: AgentState) -> dict:
        alts = state.get("alternatives", [])
        notes = [*state.get("parse_notes", []), *state.get("research_notes", [])]
        answer = interrupt(review_payload(state["results"], notes, alts,
                                          state.get("alt_notes", [])))
        decision = ReviewDecision.model_validate(answer)
        return {
            "review": decision,
            "selected": apply_decision(state["results"], decision, alts),
            "status": "approved" if decision.action == "approve" else "rejected",
        }

    g = StateGraph(AgentState)
    g.add_node("input_guardrail", input_guardrail)
    g.add_node("parse_request", parse_request)
    g.add_node("fetch", fetch)
    g.add_node("merge_and_normalise", merge_and_normalise)
    g.add_node("rank", rank)
    g.add_node("output_guardrail", output_guardrail)
    g.add_edge(START, "input_guardrail")
    g.add_edge("input_guardrail", "parse_request")
    g.add_conditional_edges("parse_request", fan_out, ["fetch", END])
    g.add_edge("fetch", "merge_and_normalise")
    g.add_edge("merge_and_normalise", "rank")
    g.add_edge("rank", "output_guardrail")
    alt_targets = ["alternatives", after_guard] if alternatives is not None else [after_guard]
    if alternatives is not None:
        g.add_node("alternatives", find_alts)
        g.add_edge("alternatives", after_guard)
    if research is not None:
        g.add_node("research", do_research)
        g.add_conditional_edges("output_guardrail", route_after_guard, ["research", *alt_targets])
        g.add_conditional_edges("research", route_alternatives, alt_targets)
    elif alternatives is not None:
        g.add_conditional_edges("output_guardrail", route_alternatives, alt_targets)
    else:
        g.add_edge("output_guardrail", after_guard)
    if human_review:
        g.add_node("human_review", review)
        g.add_edge("human_review", END)
    return g.compile(checkpointer=checkpointer)


def _mpn_key(mpn: str) -> str:
    return "".join(mpn.upper().split())


def quote_fetches(request: Any, quotes: list[SupplierRecord]) -> list[FetchResult]:
    """Quote records as one more provider per item (exact MPN match, spaces and case ignored), so ranking, the
    output guardrail and review treat them like API records."""
    if request is None or not quotes:
        return []
    out = []
    for i, item in enumerate(request.items):
        mine = [r for r in quotes if _mpn_key(r.mpn) == _mpn_key(item.mpn)]
        if mine:
            out.append(FetchResult(item_index=i, provider="quote", records=mine))
    return out


def _dedupe(records: list[SupplierRecord]) -> list[SupplierRecord]:
    seen, out = set(), []
    for r in records:
        key = (r.source_name, r.supplier_name, r.supplier_part_number or r.product_url, r.mpn.upper())
        if key not in seen:
            seen.add(key)
            out.append(r)
    return out


def _with_ids(offers: list[RankedOffer]) -> list[RankedOffer]:
    seen: dict[str, int] = {}
    out = []
    for o in offers:
        r = o.record
        who = f":{re.sub(r'[^a-z0-9]+', '-', r.supplier_name.lower()).strip('-')[:24]}" if r.source_tier == 3 else ""
        base = f"{r.source_name}{who}:{r.supplier_part_number or r.mpn}"
        seen[base] = seen.get(base, 0) + 1
        oid = base if seen[base] == 1 else f"{base}#{seen[base]}"
        out.append(o.model_copy(update={"offer_id": oid}))
    return out
