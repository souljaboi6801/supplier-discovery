"""Rows the UI reads: `searches`, `run_events`, `supplier_records`.

Written with the service key (FastAPI only). Streamlit reads them with the
user's JWT, and RLS shows each user only their own rows.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime
from typing import Any, Protocol

from supabase import Client

from supplier_agent.db import get_service_client
from supplier_agent.models import ItemResult, SelectedOffer


class SearchRepo(Protocol):
    async def create(self, user_id: str, request: dict[str, Any]) -> str: ...
    async def get(self, search_id: str) -> dict[str, Any] | None: ...
    async def set_status(self, search_id: str, status: str) -> None: ...
    async def add_event(self, search_id: str, step: str, message: str | None = None) -> None: ...
    async def save_offers(self, search_id: str, results: list[ItemResult]) -> None: ...
    async def mark_selected(self, search_id: str, selected: list[SelectedOffer]) -> None: ...
    async def get_events(self, search_id: str, limit: int = 30) -> list[dict[str, Any]]: ...
    async def list_for_user(self, user_id: str, limit: int = 20) -> list[dict[str, Any]]: ...
    async def count_since(self, user_id: str, since: datetime) -> int: ...


def offer_rows(search_id: str, results: list[ItemResult]) -> list[dict[str, Any]]:
    rows = []
    for i, res in enumerate(results):
        for o in res.offers:
            record = o.model_dump(mode="json")
            record["item_index"] = i
            record["record"]["product_url"] = None  # order links only after approval, via the API (rule 4)
            rows.append({"search_id": search_id, "record": record, "rank": o.rank, "approved": None})
    return rows


class SupabaseSearchRepo:
    def __init__(self, client: Client | None = None) -> None:
        self._client = client

    @property
    def client(self) -> Client:
        if self._client is None:
            self._client = get_service_client()
        return self._client

    async def _run(self, fn):
        return await asyncio.to_thread(fn)

    async def create(self, user_id: str, request: dict[str, Any]) -> str:
        row = await self._run(
            lambda: self.client.table("searches")
            .insert({"user_id": user_id, "request": request, "status": "queued"})
            .execute()
            .data[0]
        )
        return row["id"]

    async def get(self, search_id: str) -> dict[str, Any] | None:
        rows = await self._run(
            lambda: self.client.table("searches").select("*").eq("id", search_id).limit(1).execute().data
        )
        return rows[0] if rows else None

    async def set_status(self, search_id: str, status: str) -> None:
        now = datetime.now(UTC).isoformat()
        await self._run(
            lambda: self.client.table("searches").update({"status": status, "updated_at": now}).eq("id", search_id).execute()
        )

    async def add_event(self, search_id: str, step: str, message: str | None = None) -> None:
        await self._run(
            lambda: self.client.table("run_events")
            .insert({"search_id": search_id, "step": step, "message": message})
            .execute()
        )

    async def get_events(self, search_id: str, limit: int = 30) -> list[dict[str, Any]]:
        rows = await self._run(
            lambda: self.client.table("run_events").select("step,message,created_at").eq("search_id", search_id)
            .order("id", desc=True).limit(limit).execute().data
        )
        return list(reversed(rows))

    async def count_since(self, user_id: str, since: datetime) -> int:
        resp = await self._run(
            lambda: self.client.table("searches").select("id", count="exact").eq("user_id", user_id)
            .gte("created_at", since.isoformat()).limit(1).execute()
        )
        return int(resp.count or 0)

    async def list_for_user(self, user_id: str, limit: int = 20) -> list[dict[str, Any]]:
        return await self._run(
            lambda: self.client.table("searches").select("id,status,request,created_at").eq("user_id", user_id)
            .order("created_at", desc=True).limit(limit).execute().data
        )

    async def save_offers(self, search_id: str, results: list[ItemResult]) -> None:
        rows = offer_rows(search_id, results)

        def _save() -> None:
            self.client.table("supplier_records").delete().eq("search_id", search_id).execute()
            if rows:
                self.client.table("supplier_records").insert(rows).execute()

        await self._run(_save)

    async def mark_selected(self, search_id: str, selected: list[SelectedOffer]) -> None:
        def _mark() -> None:
            t = self.client.table("supplier_records")
            t.update({"approved": False}).eq("search_id", search_id).execute()
            for s in selected:
                (
                    t.update({"approved": True})
                    .eq("search_id", search_id)
                    .eq("record->>offer_id", s.offer.offer_id)
                    .eq("record->>item_index", str(s.item_index))
                    .execute()
                )

        await self._run(_mark)


class InMemorySearchRepo:
    """Same behaviour, for tests."""

    def __init__(self) -> None:
        self.searches: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self.offers: dict[str, list[dict[str, Any]]] = {}

    async def create(self, user_id: str, request: dict[str, Any]) -> str:
        sid = str(uuid.uuid4())
        self.searches[sid] = {"id": sid, "user_id": user_id, "request": request, "status": "queued",
                              "created_at": datetime.now(UTC).isoformat()}
        return sid

    async def get(self, search_id: str) -> dict[str, Any] | None:
        return self.searches.get(search_id)

    async def set_status(self, search_id: str, status: str) -> None:
        self.searches[search_id]["status"] = status

    async def add_event(self, search_id: str, step: str, message: str | None = None) -> None:
        self.events.append({"search_id": search_id, "step": step, "message": message})

    async def get_events(self, search_id: str, limit: int = 30) -> list[dict[str, Any]]:
        return [e for e in self.events if e["search_id"] == search_id][-limit:]

    async def count_since(self, user_id: str, since: datetime) -> int:
        return sum(s["user_id"] == user_id and datetime.fromisoformat(s["created_at"]) >= since
                   for s in self.searches.values())

    async def list_for_user(self, user_id: str, limit: int = 20) -> list[dict[str, Any]]:
        mine = [s for s in self.searches.values() if s["user_id"] == user_id]
        return list(reversed(mine))[:limit]

    async def save_offers(self, search_id: str, results: list[ItemResult]) -> None:
        self.offers[search_id] = offer_rows(search_id, results)

    async def mark_selected(self, search_id: str, selected: list[SelectedOffer]) -> None:
        chosen = {(s.item_index, s.offer.offer_id) for s in selected}
        for row in self.offers.get(search_id, []):
            row["approved"] = (row["record"]["item_index"], row["record"]["offer_id"]) in chosen
