"""alternatives: for items no supplier can deliver, find checked alternative parts and price them live.

Like a shop assistant who, when your size is sold out, brings two or three close fits from the back with a note
on how each one differs; you still decide. Here:

- the finder (rag/finder.py) returns candidates with code verdicts (drop_in / similar; not_compatible never shown);
- each candidate is priced from the same providers at the item's qty and deadline, ranked by the same code, and
  checked by the same output guardrail (every number traced to an API response);
- nothing is accepted here: the user must pick an alternative's offer at human_review (rule 4). Offer ids start
  with "alt:" so they can never be mistaken for the original part's offers.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import date
from typing import Any, Protocol

from pydantic import BaseModel

from supplier_agent.guardrails import verify_results
from supplier_agent.models import (
    AltCandidate,
    AlternativeOption,
    FetchResult,
    ItemResult,
    RankedOffer,
    RequestItem,
    SearchRequest,
    SupplierRecord,
)
from supplier_agent.ranking import rank_offers
from supplier_agent.sources.http import ProviderError

MAX_ALTERNATIVES = 3


class FoundAlternatives(BaseModel):
    candidates: list[AltCandidate] = []
    note: str = ""  # why there are none (category not supported, target datasheet missing, ...)


class AlternativeFinder(Protocol):
    async def find(self, mpn: str, manufacturer: str | None) -> FoundAlternatives: ...


class Provider(Protocol):
    async def search_mpn(self, mpn: str) -> list[SupplierRecord]: ...


def alt_offer_id(candidate_mpn: str, offer_id: str) -> str:
    return f"alt:{candidate_mpn}:{offer_id}"


async def fetch_all(providers: dict[str, Provider], mpn: str, index: int) -> list[FetchResult]:
    async def one(name: str, p: Provider) -> FetchResult:
        try:
            return FetchResult(item_index=index, provider=name, records=await p.search_mpn(mpn))
        except ProviderError as e:
            return FetchResult(item_index=index, provider=name, error=str(e))
        except Exception as e:  # noqa: BLE001  one failing provider must not sink the alternative
            return FetchResult(item_index=index, provider=name, error=f"{name}: {type(e).__name__}")

    return list(await asyncio.gather(*(one(n, p) for n, p in providers.items())))


def needs_alternatives(results: list[ItemResult]) -> list[int]:
    return [i for i, r in enumerate(results) if r.best is None]


async def find_alternatives_for(
    request: SearchRequest,
    results: list[ItemResult],
    finder: AlternativeFinder,
    providers: dict[str, Provider],
    fx: Any,
    fx_rates: dict,
    today: Callable[[], date],
    dedupe: Callable[[list[SupplierRecord]], list[SupplierRecord]],
    with_ids: Callable[[list[RankedOffer]], list[RankedOffer]],
    k: int = MAX_ALTERNATIVES,
) -> dict[str, Any]:
    options: list[AlternativeOption] = []
    notes: list[str] = []
    violations: list[str] = []
    rates = dict(fx_rates)
    for i in needs_alternatives(results):
        item = request.items[i]
        try:
            found = await finder.find(item.mpn, item.manufacturer)
        except Exception as e:  # noqa: BLE001  a failed alternatives search must not sink the whole search
            notes.append(f"{item.mpn}: alternatives search failed ({type(e).__name__})")
            continue
        offered = [c for c in found.candidates if c.verdict in ("drop_in", "similar")][:k]
        if not offered:
            notes.append(f"{item.mpn}: no checked alternative{': ' + found.note if found.note else ''}")
            continue
        for cand in offered:
            fetches = await fetch_all(providers, cand.mpn, 0)
            currencies = {b.currency for f in fetches for r in f.records for b in r.price_breaks} - set(rates)
            if currencies:
                rates.update(await fx.to_inr(currencies))
            alt_item = RequestItem(mpn=cand.mpn, qty=item.qty, manufacturer=cand.manufacturer)
            records = dedupe([r for f in fetches for r in f.records])
            offers = with_ids(rank_offers(records, alt_item, rates, request.deadline, today(), request.import_duty_pct))
            res = ItemResult(item=alt_item, offers=offers, errors=[f.error for f in fetches if f.error])
            [clean], bad = verify_results([res], fetches, rates, request.import_duty_pct)
            violations += [f"alternative {v}" for v in bad]
            clean = clean.model_copy(update={"offers": [
                o.model_copy(update={"offer_id": alt_offer_id(cand.mpn, o.offer_id)}) for o in clean.offers]})
            options.append(AlternativeOption(item_index=i, for_mpn=item.mpn, candidate=cand, result=clean))
    return {"alternatives": options, "alt_notes": notes, "fx_rates": rates, "alt_violations": violations}
