"""human_review: pause the graph until the user approves or rejects.

The pause is a LangGraph `interrupt`; the checkpointer keeps the run, so the
answer can come minutes or days later (POST /review/{id}).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from supplier_agent.models import (
    AlternativeOption,
    ItemResult,
    RankedOffer,
    ReviewDecision,
    SelectedOffer,
)

VERDICT_LABEL = {
    "drop_in": "drop-in by datasheet checks (pin functions not checked)",
    "similar": "similar, NOT drop-in: check the differences",
}


def _offer_view(o: RankedOffer) -> dict[str, Any]:
    return {"offer_id": o.offer_id, "rank": o.rank, "supplier": o.record.supplier_name,
            "total_inr": str(o.record.total_inr_at_qty), "stock": o.record.stock_qty}


def alternatives_payload(alts: Sequence[AlternativeOption], item_index: int) -> list[dict[str, Any]]:
    return [
        {
            "mpn": a.candidate.mpn,
            "manufacturer": a.candidate.manufacturer,
            "verdict": a.candidate.verdict,
            "verdict_label": VERDICT_LABEL[a.candidate.verdict],
            "headline": a.candidate.headline,
            "differences": a.candidate.differences,
            "not_proven": a.candidate.not_proven,
            "explanation": a.candidate.explanation,
            "eligible_offers": [_offer_view(o) for o in a.result.offers if o.eligible],
        }
        for a in alts
        if a.item_index == item_index
    ]


def review_payload(results: list[ItemResult], notes: list[str], alternatives: Sequence[AlternativeOption] = (),
                   alt_notes: Sequence[str] = ()) -> dict[str, Any]:
    """JSON-safe summary shown at the pause (numbers as strings, straight from the records)."""
    items = []
    for i, res in enumerate(results):
        items.append(
            {
                "item_index": i,
                "mpn": res.item.mpn,
                "qty": res.item.qty,
                "best_offer_id": res.best.offer_id if res.best else None,
                "eligible_offers": [_offer_view(o) for o in res.offers if o.eligible],
                "alternatives": alternatives_payload(alternatives, i),
                "errors": res.errors,
            }
        )
    out = {"question": "Approve these offers?", "actions": ["approve", "reject"], "items": items, "notes": notes}
    if alternatives or alt_notes:
        out["alternatives_note"] = ("An alternative part is used only if you pick one of its offers (selections: "
                                    "item_index -> an 'alt:' offer id). It is never chosen for you.")
        out["alt_notes"] = list(alt_notes)
    return out


def _find_alt(alternatives: Sequence[AlternativeOption], idx: int, offer_id: str):
    for a in alternatives:
        if a.item_index == idx:
            for o in a.result.offers:
                if o.offer_id == offer_id:
                    return a, o
    return None, None


def decision_errors(results: list[ItemResult], decision: ReviewDecision,
                    alternatives: Sequence[AlternativeOption] = ()) -> list[str]:
    """Problems with a decision (unknown item, unknown or ineligible offer). Empty = valid."""
    errors = []
    for idx, offer_id in decision.selections.items():
        if not 0 <= idx < len(results):
            errors.append(f"No item {idx}")
            continue
        offer = next((o for o in results[idx].offers if o.offer_id == offer_id), None)
        if offer is None:
            offer = _find_alt(alternatives, idx, offer_id)[1]
        if offer is None:
            errors.append(f"Item {idx}: no offer '{offer_id}'")
        elif not offer.eligible:
            errors.append(f"Item {idx}: offer '{offer_id}' is not eligible ({'; '.join(offer.reasons)})")
    return errors


def apply_decision(results: list[ItemResult], decision: ReviewDecision,
                   alternatives: Sequence[AlternativeOption] = ()) -> list[SelectedOffer]:
    """Chosen offer per item: the user's pick if valid, else rank 1 of the ORIGINAL part. An alternative part is
    used only when the user picked one of its offers (rule 4); it is never a default. Items with no eligible
    offer and no pick are skipped."""
    if decision.action != "approve":
        return []
    selected = []
    for i, res in enumerate(results):
        wanted = decision.selections.get(i)
        alt, alt_offer = _find_alt(alternatives, i, wanted) if wanted else (None, None)
        if alt is not None and alt_offer is not None and alt_offer.eligible:
            selected.append(SelectedOffer(item_index=i, item=res.item, offer=alt_offer, alternative_for=res.item.mpn,
                                          verdict=alt.candidate.verdict))
            continue
        offer = next((o for o in res.offers if o.offer_id == wanted and o.eligible), None) or res.best
        if offer is not None:
            selected.append(SelectedOffer(item_index=i, item=res.item, offer=offer))
    return selected
