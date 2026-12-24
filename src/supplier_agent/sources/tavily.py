"""Tavily web search (Tier 4): last resort, only to DISCOVER product-page URLs for Tier 2.

Nothing Tavily returns is ever used as a price, stock or lead time: titles and snippets only help the research
subagent decide which pages to open, and they are passed to it as untrusted data. Results are cached (7 days) and
calls are capped per day (free plan: about 1,000 credits a month).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel

from supplier_agent.config import get_settings
from supplier_agent.db import ApiCache, SupabaseApiCache
from supplier_agent.sources.common import normalise_mpn
from supplier_agent.sources.http import (
    ProviderError,
    RateLimiter,
    Sleep,
    send_with_retry,
)

PROVIDER = "tavily"
SEARCH_URL = "https://api.tavily.com/search"
CACHE_TTL = timedelta(days=7)
MAX_RESULTS = 8
_LIMITER = RateLimiter(PROVIDER, max_calls=5, period=60, daily_limit=30)


class WebHit(BaseModel):
    url: str
    title: str = ""
    snippet: str = ""  # untrusted text: for choosing pages only, never a number source

    @property
    def host(self) -> str:
        return urlsplit(self.url).netloc.lower()


def parse_hits(data: dict[str, Any]) -> list[WebHit]:
    out = []
    for r in data.get("results") or []:
        url = str(r.get("url") or "")
        if urlsplit(url).scheme not in ("http", "https"):
            continue
        out.append(WebHit(url=url, title=str(r.get("title") or "")[:200], snippet=str(r.get("content") or "")[:400]))
    return out


class TavilyClient:
    def __init__(self, api_key: str, cache: ApiCache, limiter: RateLimiter = _LIMITER,
                 http: httpx.AsyncClient | None = None, sleep: Sleep = asyncio.sleep) -> None:
        self._key, self._cache, self._limiter = api_key, cache, limiter
        self._http = http or httpx.AsyncClient(timeout=30)
        self._sleep = sleep

    @classmethod
    def from_settings(cls, cache: ApiCache | None = None) -> TavilyClient:
        s = get_settings()
        s.require("tavily_api_key")
        return cls(s.tavily_api_key.get_secret_value(), cache or SupabaseApiCache())  # type: ignore[union-attr]

    async def aclose(self) -> None:
        await self._http.aclose()

    async def find_pages(self, mpn: str) -> list[WebHit]:
        query = normalise_mpn(mpn)
        if not query:
            raise ValueError("empty MPN")
        key = f"{PROVIDER}:pages:v1:{query}"
        cached = await self._cache.get(key)
        if cached is not None:
            return parse_hits(cached.response)
        body = {"query": f'"{query}" price stock buy', "max_results": MAX_RESULTS, "search_depth": "basic",
                "include_answer": False}

        async def send() -> httpx.Response:
            return await self._http.post(SEARCH_URL, json=body, headers={"Authorization": f"Bearer {self._key}"})

        response = await send_with_retry(PROVIDER, send, self._limiter, sleep=self._sleep)
        try:
            data = response.json()
        except ValueError:
            raise ProviderError(PROVIDER, "response was not JSON", response.status_code) from None
        slim = {"results": [{k: r.get(k) for k in ("url", "title", "content")} for r in data.get("results") or []]}
        await self._cache.set(key, PROVIDER, slim, CACHE_TTL, datetime.now(UTC))
        return parse_hits(slim)
