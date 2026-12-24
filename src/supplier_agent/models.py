"""Pydantic models shared across the project (see docs/DATA_MODEL.md).

Rule 1: every number here comes from a source (API, page, file) or from code,
never from an LLM.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, Field, field_validator


class PriceBreak(BaseModel):
    qty: int = Field(gt=0)
    unit_price: Decimal = Field(ge=0)
    currency: str  # ISO 4217, e.g. "INR"


class SupplierRecord(BaseModel):
    supplier_name: str
    distributor_type: Literal["authorized", "broker", "unknown"]
    mpn: str
    manufacturer: str | None = None
    description: str | None = None
    price_breaks: list[PriceBreak] = []
    unit_price_at_qty: Decimal | None = None  # computed in code (P3)
    total_inr_at_qty: Decimal | None = None  # computed in code (P3)
    stock_qty: int | None = None
    moq: int | None = None
    order_multiple: int | None = None
    lead_time_days: int | None = None
    country: str | None = None  # ship-from country of the distributor
    datasheet_url: str | None = None
    product_url: str | None = None
    source_tier: Literal[1, 2, 3, 4]
    source_name: str  # "mouser", "digikey", "element14", ...
    supplier_part_number: str | None = None  # distributor's own SKU
    fetched_at: datetime
    from_cache: bool = False
    confidence: float = Field(default=1.0, ge=0, le=1)
    notes: str | None = None


# ---------------------------------------------------------------- requests


class RequestItem(BaseModel):
    mpn: str = Field(min_length=1)
    qty: int = Field(gt=0)
    manufacturer: str | None = None  # optional: only offers from this maker are eligible

    @field_validator("mpn")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("empty MPN")
        return v


class SearchRequest(BaseModel):
    items: list[RequestItem] = Field(min_length=1, max_length=200)
    deadline: date | None = None
    region: str = "IN"
    # Optional user setting, off by default: the user's OWN duty estimate, used only for a
    # separate "estimated landed cost" column. Ranking always uses source prices.
    import_duty_pct: Decimal | None = Field(default=None, ge=0, le=100)


# ---------------------------------------------------------------- graph results


class FetchResult(BaseModel):
    """What one (item x provider) fetch produced."""

    item_index: int
    provider: str
    records: list[SupplierRecord] = []
    error: str | None = None


class RankedOffer(BaseModel):
    """A SupplierRecord plus what code worked out for the requested quantity."""

    record: SupplierRecord  # unit_price_at_qty / total_inr_at_qty filled in by code
    offer_id: str = ""  # stable id within an item, e.g. "digikey:296-NE555P-ND"
    requested_qty: int
    order_qty: int | None  # after MOQ / order multiple / first price break
    fx_rate_to_inr: Decimal | None = None
    price_basis: str = ""  # e.g. "excl. GST and import duty" (terms.py, cited)
    prices_include_gst: bool | None = None  # None = distributor does not say
    import_duty_badge: str | None = None  # "+ import duty at delivery" when the buyer pays duty on top
    est_landed_inr: Decimal | None = None  # ESTIMATE: total x (1 + user's duty %), only if the user set one
    est_landed_label: str | None = None  # e.g. "estimate: excl. GST, incl. your 10% duty estimate"
    delivery_label: str | None = None  # e.g. "4-6 business days (UK stock)"; None = not stated
    delivery_days_max: int | None = None
    latest_arrival: date | None = None  # today (+ lead time if backorder) + max delivery days
    earliest_arrival: date | None = None  # NOT BEFORE: today (+ lead time) (+ min delivery days if stated)
    eligible: bool
    reasons: list[str] = []  # why ineligible, or what to watch out for
    score: float | None = None  # 0..1, 1 = best eligible offer
    rank: int | None = None  # 1-based among eligible offers


class ItemResult(BaseModel):
    item: RequestItem
    offers: list[RankedOffer] = []  # eligible first (by rank), then ineligible
    errors: list[str] = []  # provider failures for this item

    @property
    def best(self) -> RankedOffer | None:
        return next((o for o in self.offers if o.eligible), None)


# ---------------------------------------------------------------- human review


class ReviewDecision(BaseModel):
    """What the user decided at the human_review pause."""

    action: Literal["approve", "reject"]
    selections: dict[int, str] = {}  # item_index -> offer_id; missing items use the rank-1 offer
    comment: str | None = Field(default=None, max_length=1000)


class SelectedOffer(BaseModel):
    item_index: int
    item: RequestItem
    offer: RankedOffer
    alternative_for: str | None = None  # set when the user accepted an alternative part for item.mpn
    verdict: str | None = None  # the alternative's code verdict (drop_in / similar) at acceptance


# ---------------------------------------------------------------- alternatives (P6)


class AltCandidate(BaseModel):
    """One checked alternative part. Verdict, score and differences come from compare_specs (code), never the LLM."""

    mpn: str
    manufacturer: str | None = None
    verdict: Literal["drop_in", "similar"]  # not_compatible parts are never offered
    score: float
    downgraded: bool = False
    headline: str = ""  # written by code from the verdict
    differences: list[str] = []
    not_proven: list[str] = []  # includes "pin functions not checked" (always)
    explanation: list[str] = []  # code-checked points, each ending with its citations "[MPN p.N]"


class AlternativeOption(BaseModel):
    """An alternative for an item no supplier can deliver: the checked part plus its live offers."""

    item_index: int
    for_mpn: str
    candidate: AltCandidate
    result: ItemResult  # offers for the candidate at the item's qty and deadline; offer ids start with "alt:"

    @property
    def best(self) -> RankedOffer | None:
        return self.result.best
