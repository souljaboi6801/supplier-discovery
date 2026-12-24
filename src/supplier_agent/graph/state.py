"""Graph state. `fetches` uses operator.add so parallel fetch nodes append, never overwrite."""

from __future__ import annotations

import operator
from decimal import Decimal
from typing import Annotated, Literal, TypedDict

from supplier_agent.models import (
    AlternativeOption,
    FetchResult,
    ItemResult,
    ReviewDecision,
    SearchRequest,
    SelectedOffer,
    SupplierRecord,
)

Status = Literal["running", "awaiting_review", "approved", "rejected", "failed"]


class AgentState(TypedDict, total=False):
    query: str | None  # free text from the user (parsed by the LLM, checked by code)
    request: SearchRequest | None  # structured request (skips the LLM)
    import_duty_pct: Decimal | None  # user setting (never from the LLM); copied onto the request
    quotes: list[SupplierRecord]  # Tier 3: records parsed from the user's quote files (sources/quotes.py)
    parse_notes: list[str]  # what the guardrails / parser changed or rejected, and why
    fetches: Annotated[list[FetchResult], operator.add]
    fx_rates: dict[str, Decimal]
    results: list[ItemResult]
    research_notes: list[str]  # P8: what the web research tried for short items (pages opened / skipped, why)
    violations: list[str]  # output guardrail: offers removed because a number did not trace
    alternatives: list[AlternativeOption]  # for items with no eligible offer (accepting one needs approval)
    alt_notes: list[str]  # why an item got no alternatives (not supported, no datasheet, ...)
    review: ReviewDecision | None
    selected: list[SelectedOffer]
    status: Status


class FetchTask(TypedDict):
    """Payload for one parallel fetch (sent with the Send API)."""

    item_index: int
    mpn: str
    provider: str
