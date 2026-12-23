"""Digi-Key Product Information API v4 (Tier 1) -> SupplierRecord.

Auth: OAuth2 client credentials (2-legged). Token lives ~10 min.
Search: keyword search, because `productdetails` returns 404 when several
manufacturers share an MPN ("Duplicate Products found").
One Digi-Key product has several packagings (Tray, Cut Tape, Tape & Reel...),
each with its own price, stock and MOQ: each becomes its own record.
Limits: 1,000 calls/day (X-RateLimit-* headers), burst 120/min.
"""

from __future__ import annotations

import asyncio
import time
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

PROVIDER = "digikey"
HOSTS = {"production": "https://api.digikey.com", "sandbox": "https://sandbox-api.digikey.com"}
CACHE_TTL = timedelta(hours=6)
TOKEN_MARGIN_S = 60  # refresh this long before expiry

_LIMITER = RateLimiter(PROVIDER, max_calls=120, period=60, daily_limit=1000)
_TOKEN_LIMITER = RateLimiter(f"{PROVIDER}-token", max_calls=10, period=60)


class TokenManager:
    """Holds one access token; refreshes it before expiry or after a 401."""

    def __init__(
        self,
        client_id: str,
        client_secret: str,
        http: httpx.AsyncClient,
        host: str,
        clock=time.monotonic,
        limiter: RateLimiter = _TOKEN_LIMITER,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._id, self._secret = client_id, client_secret
        self._http, self._host = http, host
        self._clock, self._limiter, self._sleep = clock, limiter, sleep
        self._token: str | None = None
        self._expires_at = 0.0
        self._lock = asyncio.Lock()
        self.refresh_count = 0

    async def get(self) -> str:
        async with self._lock:
            if self._token is None or self._clock() >= self._expires_at - TOKEN_MARGIN_S:
                await self._refresh()
            return self._token  # type: ignore[return-value]

    def invalidate(self) -> None:
        self._token = None

    async def _refresh(self) -> None:
        async def send() -> httpx.Response:
            return await self._http.post(
                f"{self._host}/v1/oauth2/token",
                data={"client_id": self._id, "client_secret": self._secret, "grant_type": "client_credentials"},
            )

        response = await send_with_retry(PROVIDER, send, self._limiter, sleep=self._sleep)
        body = response.json()
        if "access_token" not in body:
            raise ProviderError(PROVIDER, "token response had no access_token", response.status_code)
        self._token = body["access_token"]
        self._expires_at = self._clock() + float(body.get("expires_in", 600))
        self.refresh_count += 1


class DigiKeyClient:
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        cache: ApiCache,
        env: str = "production",
        site: str = "IN",
        currency: str = "INR",
        limiter: RateLimiter = _LIMITER,
        http: httpx.AsyncClient | None = None,
        tokens: TokenManager | None = None,
        ttl: timedelta = CACHE_TTL,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._client_id = client_id
        self._cache = cache
        self._host = HOSTS[env]
        self._site, self._currency = site, currency
        self._limiter = limiter
        self._http = http or httpx.AsyncClient(timeout=30)
        self._tokens = tokens or TokenManager(client_id, client_secret, self._http, self._host, sleep=sleep)
        self._ttl = ttl
        self._sleep = sleep

    @classmethod
    def from_settings(cls, cache: ApiCache | None = None) -> DigiKeyClient:
        s = get_settings()
        s.require("digikey_client_id", "digikey_client_secret")
        return cls(
            s.digikey_client_id.get_secret_value(),  # type: ignore[union-attr]
            s.digikey_client_secret.get_secret_value(),  # type: ignore[union-attr]
            cache or SupabaseApiCache(),
            env=s.digikey_env,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def search_mpn(self, mpn: str) -> list[SupplierRecord]:
        query = normalise_mpn(mpn)
        if not query:
            raise ValueError("empty MPN")
        key = f"{PROVIDER}:keyword:v4:{self._site}:{self._currency}:{query}"

        cached = await self._cache.get(key)
        if cached is not None:
            return parse_keyword_response(
                query, cached.response, cached.fetched_at, from_cache=True, site=self._site, currency=self._currency
            )

        data = await self._fetch(query)
        fetched_at = datetime.now(UTC)
        # parse before caching: a response in the wrong locale is rejected and never cached
        records = parse_keyword_response(query, data, fetched_at, site=self._site, currency=self._currency)
        await self._cache.set(key, PROVIDER, data, self._ttl, fetched_at)
        return records

    async def exact_products(self, mpn: str) -> list[dict[str, Any]]:
        """Raw Digi-Key products that exactly match the MPN (with Category and Parameters), via the same cached
        keyword search as search_mpn (which also rejects responses in the wrong locale)."""
        await self.search_mpn(mpn)
        query = normalise_mpn(mpn)
        cached = await self._cache.get(f"{PROVIDER}:keyword:v4:{self._site}:{self._currency}:{query}")
        data = cached.response if cached is not None else await self._fetch(query)
        return list(data.get("ExactMatches") or [])

    async def search_parametric(self, category_id: int, filters: dict[int, list[str]], keywords: str = "",
                                limit: int = 50) -> dict[str, Any]:
        """Products in one category whose parameters have the given value ids (ParameterId -> ValueIds), in stock,
        most stock first. Raw response (Products with Parameters), cached like search_mpn."""
        key = (f"{PROVIDER}:parametric:v4:{self._site}:{self._currency}:{category_id}:{keywords}:"
               + ";".join(f"{k}={','.join(sorted(v))}" for k, v in sorted(filters.items())) + f":{limit}")
        cached = await self._cache.get(key)
        if cached is not None:
            return cached.response
        body: dict[str, Any] = {
            "Keywords": keywords, "Limit": limit, "Offset": 0,
            "FilterOptionsRequest": {
                "CategoryFilter": [{"Id": str(category_id)}],
                "MinimumQuantityAvailable": 1,
                "ParameterFilterRequest": {
                    "CategoryFilter": {"Id": str(category_id)},
                    "ParameterFilters": [{"ParameterId": pid, "FilterValues": [{"Id": v} for v in vals]}
                                         for pid, vals in filters.items()],
                },
            },
            "SortOptions": {"Field": "QuantityAvailable", "SortOrder": "Descending"},
        }
        data = await self._fetch(keywords, body)
        if data.get("SearchLocaleUsed", {}).get("Currency") not in (None, self._currency):
            raise ProviderError(PROVIDER, "response not in the requested currency")
        await self._cache.set(key, PROVIDER, data, self._ttl, datetime.now(UTC))
        return data

    async def _fetch(self, query: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        body = body or {"Keywords": query, "Limit": 10, "Offset": 0}

        for attempt in (1, 2):
            token = await self._tokens.get()
            headers = {
                "Authorization": f"Bearer {token}",
                "X-DIGIKEY-Client-Id": self._client_id,
                "X-DIGIKEY-Locale-Site": self._site,
                "X-DIGIKEY-Locale-Language": "en",
                "X-DIGIKEY-Locale-Currency": self._currency,
            }

            async def send(headers: dict[str, str] = headers) -> httpx.Response:
                return await self._http.post(f"{self._host}/products/v4/search/keyword", json=body, headers=headers)

            try:
                response = await send_with_retry(PROVIDER, send, self._limiter, sleep=self._sleep)
            except ProviderError as e:
                if e.status == 401 and attempt == 1:
                    self._tokens.invalidate()  # badge rejected: get a new one, try once more
                    continue
                raise
            data = response.json()
            data.pop("FilterOptions", None)  # large and unused: keep the cache small
            return data
        raise AssertionError("unreachable")


# ---------------------------------------------------------------- parsing


def parse_keyword_response(
    query: str,
    data: dict[str, Any],
    fetched_at: datetime,
    from_cache: bool = False,
    site: str = "IN",
    currency: str = "INR",
) -> list[SupplierRecord]:
    """Prices must be Digi-Key's own list for the requested site and currency (digikey.in: INR), never
    converted by us. The API can silently answer in another locale (asking site US for INR returns USD),
    so the locale it reports is checked; a missing or different one is an error, never assumed."""
    used = data.get("SearchLocaleUsed") or {}
    if (used.get("Site"), used.get("Currency")) != (site, currency):
        raise ProviderError(
            PROVIDER,
            f"answered in locale {used.get('Site') or '?'}/{used.get('Currency') or '?'}, "
            f"not the requested {site}/{currency}; prices not used",
        )
    exact = data.get("ExactMatches") or []
    if exact:
        products, is_exact = exact, True
    else:
        products, is_exact = pick_matches(query, data.get("Products") or [], lambda p: p.get("ManufacturerProductNumber"))
    records = []
    for p in products:
        for v in p.get("ProductVariations") or []:
            records.append(_to_record(p, v, query, currency, fetched_at, from_cache, is_exact))
    return records


def _to_record(
    p: dict[str, Any],
    v: dict[str, Any],
    query: str,
    currency: str,
    fetched_at: datetime,
    from_cache: bool,
    is_exact: bool,
) -> SupplierRecord:
    marketplace = bool(v.get("MarketPlace"))
    seller = (v.get("Supplier") or {}).get("Name")
    packaging = (v.get("PackageType") or {}).get("Name")
    status = (p.get("ProductStatus") or {}).get("Status")

    notes = []
    if packaging:
        notes.append(f"Packaging: {packaging}")
    if marketplace:
        notes.append(f"Digi-Key Marketplace: sold and shipped by third party '{seller}', not Digi-Key")
    if not is_exact:
        notes.append(f"Not an exact match for {query}")
    if status and status != "Active":
        notes.append(f"Status: {status}")
    for flag, text in (("Discontinued", "Discontinued"), ("EndOfLife", "End of life"), ("Ncnr", "Non-cancellable")):
        if p.get(flag):
            notes.append(text)
    if v.get("DigiReelFee"):
        notes.append(f"Digi-Reel fee: {v['DigiReelFee']} {currency}")

    lead_weeks = positive_int(p.get("ManufacturerLeadWeeks"))
    description = p.get("Description") or {}

    return SupplierRecord(
        supplier_name=f"Digi-Key Marketplace ({seller})" if marketplace else "Digi-Key",
        distributor_type="unknown" if marketplace else "authorized",
        mpn=p.get("ManufacturerProductNumber") or query,
        manufacturer=(p.get("Manufacturer") or {}).get("Name"),
        description=description.get("ProductDescription") or description.get("DetailedDescription"),
        price_breaks=_price_breaks(v.get("StandardPricing") or [], currency),
        stock_qty=_int_or_none(v.get("QuantityAvailableforPackageType")),
        moq=positive_int(v.get("MinimumOrderQuantity")),
        lead_time_days=lead_weeks * 7 if lead_weeks else None,
        country=None if marketplace else "US",
        datasheet_url=p.get("DatasheetUrl") or None,
        product_url=p.get("ProductUrl") or None,
        source_tier=1,
        source_name=PROVIDER,
        supplier_part_number=v.get("DigiKeyProductNumber"),
        fetched_at=fetched_at,
        from_cache=from_cache,
        confidence=1.0 if is_exact else 0.5,
        notes="; ".join(notes) or None,
    )


def _price_breaks(raw: list[dict[str, Any]], currency: str) -> list[PriceBreak]:
    out = []
    for b in raw:
        qty, price = b.get("BreakQuantity"), to_decimal(b.get("UnitPrice"))
        if qty and price is not None:
            out.append(PriceBreak(qty=int(qty), unit_price=price, currency=currency))
    return sorted(out, key=lambda b: b.qty)


def _int_or_none(value: Any) -> int | None:
    return int(value) if isinstance(value, int | float) and not isinstance(value, bool) else None
