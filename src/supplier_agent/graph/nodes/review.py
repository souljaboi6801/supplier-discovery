"""human_review: pause the graph until the user approves or rejects.

The pause is a LangGraph `interrupt`; the checkpointer keeps the run, so the
answer can come minutes or days later (POST /review/{id}).
"""

from __future__ import annotations

from typing import Any

from supplier_agent.models import ItemResult, ReviewDecision, SelectedOffer


def review_payload(results: list[ItemResult], notes: list[str]) -> dict[str, Any]:
    """JSON-safe summary shown at the pause (numbers as strings, straight from the records)."""
    items = []
    for i, res in enumerate(results):
        items.append(
            {
                "item_index": i,
                "mpn": res.item.mpn,
                "qty": res.item.qty,
                "best_offer_id": res.best.offer_id if res.best else None,
                "eligible_offers": [
                    {
                        "offer_id": o.offer_id,
                        "rank": o.rank,
                        "supplier": o.record.supplier_name,
                        "total_inr": str(o.record.total_inr_at_qty),
                        "stock": o.record.stock_qty,
                    }
                    for o in res.offers
                    if o.eligible
                ],
                "errors": res.errors,
            }
        )
    return {"question": "Approve these offers?", "actions": ["approve", "reject"], "items": items, "notes": notes}


def decision_errors(results: list[ItemResult], decision: ReviewDecision) -> list[str]:
    """Problems with a decision (unknown item, unknown or ineligible offer). Empty = valid."""
    errors = []
    for idx, offer_id in decision.selections.items():
        if not 0 <= idx < len(results):
            errors.append(f"No item {idx}")
            continue
        offer = next((o for o in results[idx].offers if o.offer_id == offer_id), None)
        if offer is None:
            errors.append(f"Item {idx}: no offer '{offer_id}'")
        elif not offer.eligible:
            errors.append(f"Item {idx}: offer '{offer_id}' is not eligible ({'; '.join(offer.reasons)})")
    return errors


def apply_decision(results: list[ItemResult], decision: ReviewDecision) -> list[SelectedOffer]:
    """Chosen offer per item: the user's pick if valid, else rank 1. Items with no eligible offer are skipped."""
    if decision.action != "approve":
        return []
    selected = []
    for i, res in enumerate(results):
        wanted = decision.selections.get(i)
        offer = next((o for o in res.offers if o.offer_id == wanted and o.eligible), None) or res.best
        if offer is not None:
            selected.append(SelectedOffer(item_index=i, item=res.item, offer=offer))
    return selected
