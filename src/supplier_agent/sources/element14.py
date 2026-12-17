"""element14 Product Search API (Basic, Tier 1) -> SupplierRecord.

Search by manufacturer part number on one store (India: in.element14.com, INR).
The response has no currency field: the store decides it, so only stores in
STORE_CURRENCY are allowed.
Limits: 2 calls/s, 1,000/day.
"""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from supplier_agent.config import get_settings
from supplier_agent.db import ApiCache, SupabaseApiCache
from supplier_agent.models import PriceBreak, SupplierRecord
from supplier_agent.sources.common import (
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

PROVIDER = "element14"
SEARCH_URL = "https://api.element14.com/catalog/products"
CACHE_TTL = timedelta(hours=6)
STORE_CURRENCY = {
    "in.element14.com": "INR",
    "uk.farnell.com": "GBP",
    "www.newark.com": "USD",
}
WAREHOUSE_COUNTRY = {"UK": "GB", "SG": "SG", "US": "US", "IN": "IN"}

_LIMITER = RateLimiter(PROVIDER, max_calls=2, period=1, daily_limit=1000)


class Element14Client:
    def __init__(
        self,
        api_key: str,
        cache: ApiCache,
        store: str = "in.element14.com",
        limiter: RateLimiter = _LIMITER,
        http: httpx.AsyncClient | None = None,
        ttl: timedelta = CACHE_TTL,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        if store not in STORE_CURRENCY:
            raise ValueError(f"unknown element14 store {store!r}; add its currency to STORE_CURRENCY")
        self._api_key = api_key
        self._cache = cache
        self._store = store
        self._limiter = limiter
        self._http = http or httpx.AsyncClient(timeout=30)
        self._ttl = ttl
        self._sleep = sleep

    @classmethod
    def from_settings(cls, cache: ApiCache | None = None) -> Element14Client:
        s = get_settings()
        s.require("element14_api_key")
        return cls(
            s.element14_api_key.get_secret_value(),  # type: ignore[union-attr]
            cache or SupabaseApiCache(),
            store=s.element14_store,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def search_mpn(self, mpn: str) -> list[SupplierRecord]:
        query = normalise_mpn(mpn)
        if not query:
            raise ValueError("empty MPN")
        key = f"{PROVIDER}:mpn:{self._store}:{query}"

        cached = await self._cache.get(key)
        if cached is not None:
            return parse_search_response(query, cached.response, self._store, cached.fetched_at, from_cache=True)

        data = await self._fetch(query)
        fetched_at = datetime.now(UTC)
        await self._cache.set(key, PROVIDER, data, self._ttl, fetched_at)
        return parse_search_response(query, data, self._store, fetched_at)

    async def _fetch(self, query: str) -> dict[str, Any]:
        params = {
            "term": f"manuPartNum:{query}",
            "storeInfo.id": self._store,
            "resultsSettings.offset": 0,
            "resultsSettings.numberOfResults": 20,
            "resultsSettings.responseGroup": "large",
            "callInfo.responseDataFormat": "json",
            "callInfo.apiKey": self._api_key,
        }

        async def send() -> httpx.Response:
            return await self._http.get(SEARCH_URL, params=params)

        response = await send_with_retry(PROVIDER, send, self._limiter, sleep=self._sleep)
        try:
            data = response.json()
        except ValueError:
            raise ProviderError(PROVIDER, "response was not JSON", response.status_code) from None
        if "Fault" in data:
            fault = data["Fault"] or {}
            raise ProviderError(PROVIDER, str(fault.get("Description") or fault.get("Code") or "API fault"))
        return data


# ---------------------------------------------------------------- parsing


def parse_search_response(
    query: str, data: dict[str, Any], store: str, fetched_at: datetime, from_cache: bool = False
) -> list[SupplierRecord]:
    currency = STORE_CURRENCY[store]
    products = (data.get("manufacturerPartNumberSearchReturn") or {}).get("products") or []
    chosen, is_exact = pick_matches(query, products, lambda p: p.get("translatedManufacturerPartNumber"))
    return [_to_record(p, query, store, currency, fetched_at, from_cache, is_exact) for p in chosen]


def _to_record(
    p: dict[str, Any],
    query: str,
    store: str,
    currency: str,
    fetched_at: datetime,
    from_cache: bool,
    is_exact: bool,
) -> SupplierRecord:
    stock = p.get("stock") or {}
    stocked_in = [
        b.get("region") for b in stock.get("breakdown") or [] if (b.get("inv") or 0) > 0 and b.get("region")
    ]

    notes = []
    if not is_exact:
        notes.append(f"Not an exact match for {query}")
    if p.get("packSize") or p.get("unitOfMeasure"):
        notes.append(f"Pack: {p.get('packSize') or 1} {p.get('unitOfMeasure') or ''}".strip())
    if p.get("reeling"):
        notes.append("Re-reel option")
    if p.get("productStatus") and p["productStatus"] != "STOCKED":
        notes.append(f"Status: {p['productStatus']}")
    if stocked_in:
        notes.append(f"Ships from warehouse: {', '.join(stocked_in)}")

    datasheets = p.get("datasheets") or []
    sku = p.get("sku")

    return SupplierRecord(
        supplier_name="element14",
        distributor_type="authorized",
        mpn=p.get("translatedManufacturerPartNumber") or query,
        manufacturer=p.get("brandName") or p.get("vendorName"),
        description=p.get("displayName"),
        price_breaks=_price_breaks(p.get("prices") or [], currency),
        stock_qty=stock.get("level") if isinstance(stock.get("level"), int) else None,
        moq=positive_int(p.get("translatedMinimumOrderQuality")),  # sic: API field name
        lead_time_days=positive_int(stock.get("leastLeadTime")),
        country=WAREHOUSE_COUNTRY.get(stocked_in[0]) if len(set(stocked_in)) == 1 else None,
        datasheet_url=(datasheets[0].get("url") if datasheets else None),
        product_url=product_url(store, p.get("brandName") or p.get("vendorName"), p.get("translatedManufacturerPartNumber"), sku),
        source_tier=1,
        source_name=PROVIDER,
        supplier_part_number=sku,
        fetched_at=fetched_at,
        from_cache=from_cache,
        confidence=1.0 if is_exact else 0.5,
        notes="; ".join(notes) or None,
    )


def _slug(text: str | None) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-") or "x"


def product_url(store: str, brand: str | None, mpn: str | None, sku: str | None) -> str | None:
    """The API returns no product URL. element14 pages live at /<brand>/<mpn>/<description>/dp/<order code>;
    the description part may be any slug (the site redirects), but '/dp/<code>' alone is a 404.
    Checked in a browser on 2026-12-17 with /texas-instruments/ne555p/x/dp/3006909."""
    if not sku:
        return None
    return f"https://{store}/{_slug(brand)}/{_slug(mpn)}/x/dp/{sku}"


def _price_breaks(raw: list[dict[str, Any]], currency: str) -> list[PriceBreak]:
    out = []
    for b in raw:
        qty, price = b.get("from"), to_decimal(b.get("cost"))
        if qty and price is not None:
            out.append(PriceBreak(qty=int(qty), unit_price=price, currency=currency))
    return sorted(out, key=lambda b: b.qty)
