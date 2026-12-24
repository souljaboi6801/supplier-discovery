"""Runs searches in the background and records progress.

thread_id (checkpointer) == search_id (searches table), so a run can be
resumed from the database after a restart.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

from langgraph.types import Command

from supplier_agent.api.repo import SearchRepo
from supplier_agent.llm import BudgetExceededError, LLMUnavailableError
from supplier_agent.models import FetchResult, ItemResult, ReviewDecision

log = logging.getLogger(__name__)
SAFE_ERRORS = (LLMUnavailableError, BudgetExceededError)  # our own messages, no secrets


class TooManySearchesError(RuntimeError):
    pass


class Runtime:
    def __init__(self, graph: Any, repo: SearchRepo, max_active_per_user: int = 3, max_daily_per_user: int = 0) -> None:
        self.graph = graph
        self.repo = repo
        self.max_active = max_active_per_user
        self.max_daily = max_daily_per_user  # 0 = no daily limit
        self._tasks: set[asyncio.Task] = set()
        self._active: dict[str, int] = {}
        self._reviewing: set[str] = set()

    @staticmethod
    def config(search_id: str) -> dict:
        return {"configurable": {"thread_id": search_id}}

    async def start(self, user_id: str, graph_input: dict[str, Any], request_json: dict[str, Any]) -> str:
        if self._active.get(user_id, 0) >= self.max_active:
            raise TooManySearchesError(f"at most {self.max_active} searches at a time")
        if self.max_daily:
            midnight = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
            if await self.repo.count_since(user_id, midnight) >= self.max_daily:
                raise TooManySearchesError(f"daily limit reached: {self.max_daily} searches per day (resets 00:00 UTC)")
        search_id = await self.repo.create(user_id, request_json)
        self._active[user_id] = self._active.get(user_id, 0) + 1
        task = asyncio.create_task(self._run(search_id, user_id, graph_input))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return search_id

    async def wait_all(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def state(self, search_id: str) -> tuple[dict[str, Any], tuple[str, ...]]:
        snap = await self.graph.aget_state(self.config(search_id))
        return snap.values or {}, tuple(snap.next or ())

    async def _run(self, search_id: str, user_id: str, graph_input: dict[str, Any]) -> None:
        try:
            await self.repo.set_status(search_id, "running")
            await self._stream(search_id, graph_input)
            values, nxt = await self.state(search_id)
            if nxt == ("human_review",):
                await self.repo.save_offers(search_id, values.get("results", []))
                await self.repo.set_status(search_id, "awaiting_review")
                await self.repo.add_event(search_id, "human_review", "Waiting for your approval")
            else:
                await self.repo.set_status(search_id, values.get("status") or "failed")
        except Exception as e:
            log.exception("search %s failed", search_id)
            msg = str(e) if isinstance(e, SAFE_ERRORS) else type(e).__name__
            await self._safe(self.repo.add_event(search_id, "error", msg))
            await self._safe(self.repo.set_status(search_id, "failed"))
        finally:
            self._active[user_id] = max(0, self._active.get(user_id, 1) - 1)

    async def resume(self, search_id: str, decision: ReviewDecision) -> dict[str, Any]:
        if search_id in self._reviewing:
            raise TooManySearchesError("this search is already being reviewed")
        self._reviewing.add(search_id)
        try:
            await self._stream(search_id, Command(resume=decision.model_dump(mode="json")))
            values, _ = await self.state(search_id)
            status = values.get("status", "failed")
            if status == "approved":
                await self.repo.mark_selected(search_id, values.get("selected", []))
            await self.repo.set_status(search_id, status)
            return values
        finally:
            self._reviewing.discard(search_id)

    async def _stream(self, search_id: str, graph_input: Any) -> None:
        async for chunk in self.graph.astream(graph_input, self.config(search_id), stream_mode="updates"):
            for step, update in chunk.items():
                if step == "__interrupt__":
                    continue
                await self.repo.add_event(search_id, step, describe(step, update or {}))

    @staticmethod
    async def _safe(coro) -> None:
        try:
            await coro
        except Exception:
            log.exception("could not record failure")


def describe(step: str, update: dict[str, Any]) -> str | None:
    """One short, human-readable line per step for run_events (no numbers invented here either)."""
    if step == "fetch":
        f: FetchResult = update["fetches"][0]
        return f"{f.provider}: {f.error}" if f.error else f"{f.provider}: {len(f.records)} offers for item {f.item_index + 1}"
    if step in ("input_guardrail", "parse_request"):
        notes = update.get("parse_notes") or []
        req = update.get("request")
        head = f"{len(req.items)} part(s) to search" if req is not None else None
        return "; ".join([x for x in [head, *notes] if x]) or None
    if step == "rank":
        results: list[ItemResult] = update.get("results", [])
        return f"Ranked {sum(len(r.offers) for r in results)} offers for {len(results)} part(s)"
    if step == "output_guardrail":
        v = update.get("violations") or []
        return "All numbers traced to sources" if not v else f"Removed {len(v)} offer(s) with untraceable numbers"
    if step == "human_review":
        return f"Review: {update.get('status')}"
    return None
