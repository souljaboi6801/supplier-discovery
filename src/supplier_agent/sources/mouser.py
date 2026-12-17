"""Mouser Search API v2 (Tier 1) -> SupplierRecord.

Docs: https://api.mouser.com/api/docs/ui/index
Limits: ~30 calls/min, 1,000/day. Attribution to Mouser is required wherever
results are shown.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from supplier_agent.config import get_settings
from supplier_agent.db import ApiCache, SupabaseApiCache
from supplier_agent.models import PriceBreak, SupplierRecord
from supplier_agent.sources.common import (
    first_int,
    normalise_mpn,
    pick_matches,
    positive_int,
    to_decimal,
)
from supplier_agent.sources.http import (
    ProviderError,
    RateLimiter,
    Sleep,
    send_with_retry,
)

__all__ = ["MouserClient", "normalise_mpn", "parse_search_response"]

PROVIDER = "mouser"
SEARCH_URL = "https://api.mouser.com/api/v2/search/partnumber"
CACHE_TTL = timedelta(hours=6)  # stock and prices move; keep it short
ATTRIBUTION = "Data from Mouser Electronics"

# One limiter per process, shared by every MouserClient.
_LIMITER = RateLimiter(PROVIDER, max_calls=30, period=60, daily_limit=1000)


class MouserClient:
    def __init__(
        self,
        api_key: str,
        cache: ApiCache,
        limiter: RateLimiter = _LIMITER,
        http: httpx.AsyncClient | None = None,
        ttl: timedelta = CACHE_TTL,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._api_key = api_key
        self._cache = cache
        self._limiter = limiter
        self._http = http or httpx.AsyncClient(timeout=30)
        self._ttl = ttl
        self._sleep = sleep

    @classmethod
    def from_settings(cls, cache: ApiCache | None = None) -> MouserClient:
        s = get_settings()
        s.require("mouser_api_key")
        return cls(s.mouser_api_key.get_secret_value(), cache or SupabaseApiCache())  # type: ignore[union-attr]

    async def aclose(self) -> None:
        await self._http.aclose()

    async def search_mpn(self, mpn: str) -> list[SupplierRecord]:
        """Live offers for one MPN. Exact matches only, unless there are none."""
        query = normalise_mpn(mpn)
        if not query:
            raise ValueError("empty MPN")
        key = f"{PROVIDER}:partnumber:v2:{query}"

        cached = await self._cache.get(key)
        if cached is not None:
            return parse_search_response(query, cached.response, cached.fetched_at, from_cache=True)

        data = await self._fetch(query)
        fetched_at = datetime.now(UTC)
        await self._cache.set(key, PROVIDER, data, self._ttl, fetched_at)
        return parse_search_response(query, data, fetched_at)

    async def _fetch(self, query: str) -> dict[str, Any]:
        body = {"SearchByPartRequest": {"mouserPartNumber": query, "partSearchOptions": "Exact"}}

        async def send() -> httpx.Response:
            return await self._http.post(SEARCH_URL, params={"apiKey": self._api_key}, json=body)

        response = await send_with_retry(PROVIDER, send, self._limiter, sleep=self._sleep)
        try:
            data = response.json()
        except ValueError:
            raise ProviderError(PROVIDER, "response was not JSON", response.status_code) from None
        errors = data.get("Errors") or []
        if errors:
            messages = "; ".join(str(e.get("Message") or e.get("Code") or e) for e in errors)
            raise ProviderError(PROVIDER, messages)
        return data


# ---------------------------------------------------------------- parsing


def parse_search_response(
    query: str, data: dict[str, Any], fetched_at: datetime, from_cache: bool = False
) -> list[SupplierRecord]:
    parts = (data.get("SearchResults") or {}).get("Parts") or []
    chosen, is_exact = pick_matches(query, parts, lambda p: p.get("ManufacturerPartNumber"))
    return [_to_record(p, query, fetched_at, from_cache, is_exact) for p in chosen]


def _to_record(
    p: dict[str, Any], query: str, fetched_at: datetime, from_cache: bool, is_exact: bool
) -> SupplierRecord:
    notes = [ATTRIBUTION]
    if not is_exact:
        notes.append(f"Not an exact match for {query}")
    if p.get("LifecycleStatus"):
        notes.append(f"Lifecycle: {p['LifecycleStatus']}")
    if p.get("SuggestedReplacement"):
        notes.append(f"Mouser suggests replacement: {p['SuggestedReplacement']}")
    for o in p.get("AvailabilityOnOrder") or []:
        if o.get("Quantity"):
            notes.append(f"On order: {o['Quantity']} due {str(o.get('Date', ''))[:10]}")

    return SupplierRecord(
        supplier_name="Mouser Electronics",
        distributor_type="authorized",
        mpn=p.get("ManufacturerPartNumber") or query,
        manufacturer=p.get("Manufacturer") or None,
        description=p.get("Description") or None,
        price_breaks=_price_breaks(p.get("PriceBreaks") or []),
        stock_qty=_stock(p),
        moq=positive_int(p.get("Min")),
        order_multiple=positive_int(p.get("Mult")),
        lead_time_days=_lead_time_days(p.get("LeadTime")),
        country="US",
        datasheet_url=p.get("DataSheetUrl") or None,
        product_url=p.get("ProductDetailUrl") or None,
        source_tier=1,
        source_name=PROVIDER,
        supplier_part_number=p.get("MouserPartNumber") or None,
        fetched_at=fetched_at,
        from_cache=from_cache,
        confidence=1.0 if is_exact else 0.5,
        notes="; ".join(notes),
    )


def _price_breaks(raw: list[dict[str, Any]]) -> list[PriceBreak]:
    out = []
    for b in raw:
        qty, currency = b.get("Quantity"), b.get("Currency")
        price = to_decimal(b["RawPrice"]) if b.get("RawPrice") is not None else to_decimal(b.get("Price"))
        if qty and price is not None and currency:
            out.append(PriceBreak(qty=int(qty), unit_price=price, currency=currency))
    return sorted(out, key=lambda b: b.qty)


def _stock(p: dict[str, Any]) -> int | None:
    if p.get("AvailabilityInStock") is not None:
        return first_int(p["AvailabilityInStock"])
    availability = p.get("Availability") or ""
    return first_int(availability) if "in stock" in availability.lower() else None


def _lead_time_days(value: Any) -> int | None:
    n = first_int(value)
    if not n:
        return None  # "0 Days" means unknown
    return n * 7 if "week" in str(value).lower() else n
