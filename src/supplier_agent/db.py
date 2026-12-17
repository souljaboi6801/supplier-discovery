"""Supabase client + the `api_cache` (raw API responses, with expiry).

The cache stores the *raw* provider response, so parsers can improve
without spending API calls again.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from typing import Any, Protocol

from supabase import Client, create_client

from supplier_agent.config import get_settings

# httpx logs full request URLs at INFO; some providers put keys in the query string.
logging.getLogger("httpx").setLevel(logging.WARNING)


@lru_cache
def get_service_client() -> Client:
    """Supabase client with the service key. FastAPI/agent side only, never Streamlit."""
    s = get_settings()
    s.require("supabase_url", "supabase_service_key")
    return create_client(s.supabase_url, s.supabase_service_key.get_secret_value())  # type: ignore[arg-type,union-attr]


@dataclass(frozen=True)
class CachedResponse:
    response: Any
    fetched_at: datetime


class ApiCache(Protocol):
    async def get(self, key: str) -> CachedResponse | None: ...
    async def set(
        self, key: str, provider: str, response: Any, ttl: timedelta, fetched_at: datetime | None = None
    ) -> None: ...


class InMemoryApiCache:
    """Same behaviour as the Supabase cache; used in tests and offline runs."""

    def __init__(self) -> None:
        self._rows: dict[str, tuple[Any, datetime, datetime]] = {}

    async def get(self, key: str) -> CachedResponse | None:
        row = self._rows.get(key)
        if row is None or row[2] <= datetime.now(UTC):
            return None
        return CachedResponse(row[0], row[1])

    async def set(
        self, key: str, provider: str, response: Any, ttl: timedelta, fetched_at: datetime | None = None
    ) -> None:
        now = fetched_at or datetime.now(UTC)
        self._rows[key] = (response, now, now + ttl)


class SupabaseApiCache:
    """`api_cache` table. A cache failure never breaks a search: it logs and moves on."""

    def __init__(self, client: Client | None = None) -> None:
        self._client = client
        self._log = logging.getLogger(__name__)

    @property
    def client(self) -> Client:
        if self._client is None:
            self._client = get_service_client()
        return self._client

    async def get(self, key: str) -> CachedResponse | None:
        def _get() -> list[dict[str, Any]]:
            return (
                self.client.table("api_cache")
                .select("response, fetched_at")
                .eq("key", key)
                .gt("expires_at", datetime.now(UTC).isoformat())
                .limit(1)
                .execute()
                .data
            )

        try:
            rows = await asyncio.to_thread(_get)
        except Exception as e:  # noqa: BLE001
            self._log.warning("api_cache read failed (%s); continuing without cache", type(e).__name__)
            return None
        if not rows:
            return None
        return CachedResponse(rows[0]["response"], datetime.fromisoformat(rows[0]["fetched_at"]))

    async def set(
        self, key: str, provider: str, response: Any, ttl: timedelta, fetched_at: datetime | None = None
    ) -> None:
        now = fetched_at or datetime.now(UTC)
        row = {
            "key": key,
            "provider": provider,
            "response": response,
            "fetched_at": now.isoformat(),
            "expires_at": (now + ttl).isoformat(),
        }
        try:
            await asyncio.to_thread(lambda: self.client.table("api_cache").upsert(row).execute())
        except Exception as e:  # noqa: BLE001
            self._log.warning("api_cache write failed (%s)", type(e).__name__)
