"""Guardrails. Code only, no LLM.

Input:  clean the free text, validate every request item (MPN shape, quantity range),
        merge duplicates, drop past deadlines.
Output: every number shown to the user must trace to a source record, and every
        computed number (order qty, price at qty, FX, total) must recompute exactly.
        Anything that fails is removed and reported as a violation (target: 0).
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date
from decimal import Decimal

from supplier_agent.models import (
    FetchResult,
    ItemResult,
    RankedOffer,
    RequestItem,
    SearchRequest,
    SupplierRecord,
)
from supplier_agent.pricing import money, order_quantity, unit_price_at
from supplier_agent.sources.common import normalise_mpn
from supplier_agent.terms import IMPORT_DUTY_BADGE, delivery, price_basis

MAX_QUERY_CHARS = 4000
MAX_QTY = 1_000_000
MPN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9\-_/.#+,()= ]{0,63}$")
INJECTION_RE = re.compile(
    r"ignore (all |any )?(previous|prior|above) (instructions|prompts?)|disregard .{0,30}instructions"
    r"|system prompt|you are now|act as|reveal .{0,20}(key|secret|prompt)|<\s*/?\s*(system|assistant)\s*>",
    re.IGNORECASE,
)


# ---------------------------------------------------------------- input


def clean_query(text: str | None) -> tuple[str, list[str]]:
    """Strip control characters, cap length, flag instruction-like text."""
    notes: list[str] = []
    text = text or ""
    text = "".join(c for c in text if c in "\n\t" or unicodedata.category(c)[0] != "C").strip()
    if len(text) > MAX_QUERY_CHARS:
        text = text[:MAX_QUERY_CHARS]
        notes.append(f"Request cut to {MAX_QUERY_CHARS} characters")
    if INJECTION_RE.search(text):
        # Not blocked: the parser only extracts fields and code checks them against the text,
        # so embedded instructions cannot change what the agent does. We just say so.
        notes.append("Text that looks like instructions to the assistant was ignored")
    return text, notes


def check_request(request: SearchRequest, today: date) -> tuple[SearchRequest | None, list[str]]:
    """Validate items; merge duplicates; drop a past deadline. None if nothing valid is left."""
    notes: list[str] = []
    merged: dict[tuple[str, str], RequestItem] = {}
    for item in request.items:
        mpn = item.mpn.strip()
        if not MPN_RE.match(mpn):
            notes.append(f"Rejected part number '{mpn[:40]}': not a valid part number")
            continue
        if not 1 <= item.qty <= MAX_QTY:
            notes.append(f"Rejected {mpn}: quantity {item.qty} must be between 1 and {MAX_QTY:,}")
            continue
        key = (normalise_mpn(mpn), (item.manufacturer or "").strip().lower())
        if key in merged:
            prev = merged[key]
            merged[key] = prev.model_copy(update={"qty": prev.qty + item.qty})
            notes.append(f"{mpn} listed twice: quantities added ({prev.qty} + {item.qty})")
        else:
            merged[key] = item.model_copy(update={"mpn": mpn})

    deadline = request.deadline
    if deadline and deadline < today:
        notes.append(f"Ignored deadline {deadline.isoformat()}: it is in the past")
        deadline = None

    if not merged:
        notes.append("No valid part number with a quantity was found")
        return None, notes
    return request.model_copy(update={"items": list(merged.values()), "deadline": deadline}), notes


# ---------------------------------------------------------------- output

SOURCE_FIELDS = (
    "supplier_name", "distributor_type", "mpn", "manufacturer", "price_breaks", "stock_qty", "moq",
    "order_multiple", "lead_time_days", "product_url", "datasheet_url", "source_tier", "source_name",
    "supplier_part_number", "fetched_at",
)


def _source_view(r: SupplierRecord) -> tuple:
    """Hashable fingerprint of every source-given field."""
    return tuple(
        tuple((b.qty, b.unit_price, b.currency) for b in r.price_breaks) if f == "price_breaks" else getattr(r, f)
        for f in SOURCE_FIELDS
    )


def verify_offer(
    offer: RankedOffer, sources: set[tuple], fx: dict[str, Decimal], duty_pct: Decimal | None = None
) -> str | None:
    """None if every number traces to a source or recomputes exactly; else the problem."""
    r = offer.record
    label = f"{r.source_name}:{r.supplier_part_number or r.mpn}"
    if _source_view(r) not in sources:
        return f"{label}: values differ from every fetched source record"
    basis = price_basis(r.source_name, r.distributor_type)
    if (offer.price_basis, offer.prices_include_gst) != (basis.label, basis.includes_gst):
        return f"{label}: price basis '{offer.price_basis}' is not the cited distributor terms"
    if offer.import_duty_badge != (IMPORT_DUTY_BADGE if basis.import_duty_extra else None):
        return f"{label}: import duty badge does not match the cited distributor terms"
    from supplier_agent.ranking import (
        landed_estimate,  # local: ranking imports pricing too
    )

    if (offer.est_landed_inr, offer.est_landed_label) != landed_estimate(
        r.total_inr_at_qty, basis.import_duty_extra, duty_pct
    ):
        return f"{label}: landed-cost estimate {offer.est_landed_inr} does not recompute"
    deliv = delivery(r.source_name, r.country, r.distributor_type)
    if (offer.delivery_label, offer.delivery_days_max) != ((deliv.label, deliv.max_days) if deliv else (None, None)):
        return f"{label}: delivery time '{offer.delivery_label}' is not the cited distributor terms"
    if offer.order_qty is None:
        return None if r.unit_price_at_qty is None and r.total_inr_at_qty is None else f"{label}: price without quantity"

    q = order_quantity(offer.requested_qty, r.moq, r.order_multiple, r.price_breaks)
    if q != offer.order_qty:
        return f"{label}: order quantity {offer.order_qty} does not recompute ({q})"
    if r.unit_price_at_qty is None and r.total_inr_at_qty is None:
        return None  # nothing priced: nothing to check
    brk = unit_price_at(r.price_breaks, q)
    if brk is None or brk.unit_price != r.unit_price_at_qty:
        return f"{label}: unit price {r.unit_price_at_qty} not in the source price breaks at {q}"
    rate = fx.get(brk.currency.upper())
    if rate is None or rate != offer.fx_rate_to_inr:
        return f"{label}: FX rate {offer.fx_rate_to_inr} not from the rate source"
    if money(brk.unit_price * q * rate) != r.total_inr_at_qty:
        return f"{label}: total {r.total_inr_at_qty} does not recompute"
    return None


def verify_results(
    results: list[ItemResult], fetches: list[FetchResult], fx: dict[str, Decimal], duty_pct: Decimal | None = None
) -> tuple[list[ItemResult], list[str]]:
    """Drop any offer that fails verification. Returns (clean results, violations)."""
    violations: list[str] = []
    clean = []
    for i, res in enumerate(results):
        sources = {_source_view(r) for f in fetches if f.item_index == i for r in f.records}
        kept = []
        for offer in res.offers:
            problem = verify_offer(offer, sources, fx, duty_pct)
            if problem:
                violations.append(f"{res.item.mpn}: {problem}")
            else:
                kept.append(offer)
        clean.append(res.model_copy(update={"offers": kept}))
    return clean, violations
