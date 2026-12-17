"""FastAPI (thin): agent endpoints only. Holds all secret keys; Streamlit never does.

Run (Windows needs the selector loop for async Postgres):
    uv run uvicorn supplier_agent.api.main:app --loop asyncio:SelectorEventLoop
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from decimal import Decimal
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, status
from pydantic import BaseModel, Field, model_validator

from supplier_agent.api.auth import current_user_id
from supplier_agent.api.runtime import Runtime, TooManySearchesError
from supplier_agent.graph.nodes.review import decision_errors
from supplier_agent.models import (
    ItemResult,
    ReviewDecision,
    SearchRequest,
    SelectedOffer,
)

# ---------------------------------------------------------------- schemas


class SearchIn(BaseModel):
    query: str | None = Field(default=None, max_length=4000)
    request: SearchRequest | None = None
    import_duty_pct: Decimal | None = Field(default=None, ge=0, le=100)  # optional user estimate, off by default

    @model_validator(mode="after")
    def _one_of(self) -> SearchIn:
        if (self.query is None) == (self.request is None):
            raise ValueError("send exactly one of 'query' (free text) or 'request' (structured)")
        return self


class SearchOut(BaseModel):
    search_id: str
    status: str


def public_results(results: list[ItemResult]) -> list[dict[str, Any]]:
    """Results without order links: those appear only after approval (rule 4)."""
    out = []
    for r in results:
        d = r.model_dump(mode="json")
        for o in d["offers"]:
            o["record"]["product_url"] = None
        out.append(d)
    return out


def order_links(selected: list[SelectedOffer]) -> list[dict[str, Any]]:
    return [
        {
            "item_index": s.item_index,
            "mpn": s.offer.record.mpn,
            "supplier": s.offer.record.supplier_name,
            "supplier_part_number": s.offer.record.supplier_part_number,
            "order_qty": s.offer.order_qty,
            "total_inr": str(s.offer.record.total_inr_at_qty),
            "price_basis": s.offer.price_basis,
            "import_duty_badge": s.offer.import_duty_badge,
            "est_landed_inr": str(s.offer.est_landed_inr) if s.offer.est_landed_inr is not None else None,
            "est_landed_label": s.offer.est_landed_label,
            "delivery": s.offer.delivery_label,
            "latest_arrival": s.offer.latest_arrival.isoformat() if s.offer.latest_arrival else None,
            "url": s.offer.record.product_url,
        }
        for s in selected
    ]


# ---------------------------------------------------------------- app


RuntimeFactory = Callable[[], AbstractAsyncContextManager[Runtime]]


@asynccontextmanager
async def default_runtime() -> AsyncIterator[Runtime]:
    from supplier_agent.api.repo import SupabaseSearchRepo
    from supplier_agent.config import get_settings
    from supplier_agent.db import SupabaseApiCache
    from supplier_agent.fx import FxRates
    from supplier_agent.graph import build_graph
    from supplier_agent.graph.checkpoint import postgres_pool_checkpointer
    from supplier_agent.llm import LLMGateway
    from supplier_agent.sources.digikey import DigiKeyClient
    from supplier_agent.sources.element14 import Element14Client
    from supplier_agent.sources.mouser import MouserClient

    get_settings().apply_langsmith_env()
    cache = SupabaseApiCache()
    providers = {
        "mouser": MouserClient.from_settings(cache),
        "digikey": DigiKeyClient.from_settings(cache),
        "element14": Element14Client.from_settings(cache),
    }
    fx = FxRates(cache)
    try:
        async with postgres_pool_checkpointer() as saver:
            graph = build_graph(providers, fx, llm=LLMGateway(), checkpointer=saver)
            runtime = Runtime(graph, SupabaseSearchRepo())
            try:
                yield runtime
            finally:
                await runtime.wait_all()
    finally:
        for p in providers.values():
            await p.aclose()
        await fx.aclose()


def create_app(runtime_factory: RuntimeFactory = default_runtime) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with runtime_factory() as runtime:
            app.state.runtime = runtime
            yield

    app = FastAPI(title="Supplier Discovery Agent", version="0.4.0", lifespan=lifespan)

    def rt(request: Request) -> Runtime:
        return request.app.state.runtime

    async def owned(search_id: str, user_id: str, runtime: Runtime) -> dict[str, Any]:
        row = await runtime.repo.get(search_id)
        if row is None or row["user_id"] != user_id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "search not found")  # same answer for "not yours"
        return row

    @app.get("/health")
    async def health() -> dict[str, bool]:
        return {"ok": True}

    @app.post("/search", response_model=SearchOut, status_code=status.HTTP_202_ACCEPTED)
    async def search(body: SearchIn, user_id: str = Depends(current_user_id), runtime: Runtime = Depends(rt)):
        graph_input: dict[str, Any] = {"query": body.query} if body.query is not None else {"request": body.request}
        if body.import_duty_pct is not None:
            graph_input["import_duty_pct"] = body.import_duty_pct
        try:
            sid = await runtime.start(user_id, graph_input, body.model_dump(mode="json", exclude_none=True))
        except TooManySearchesError as e:
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, str(e)) from None
        return SearchOut(search_id=sid, status="queued")

    @app.get("/search/{search_id}")
    async def get_search(search_id: str, user_id: str = Depends(current_user_id), runtime: Runtime = Depends(rt)):
        row = await owned(search_id, user_id, runtime)
        values, nxt = await runtime.state(search_id)
        approved = row["status"] == "approved"
        selected: list[SelectedOffer] = values.get("selected", []) if approved else []
        return {
            "search_id": search_id,
            "status": row["status"],
            "awaiting_review": nxt == ("human_review",),
            "notes": values.get("parse_notes", []),
            "violations": values.get("violations", []),
            "deadline": values["request"].deadline if values.get("request") else None,
            "results": public_results(values.get("results", [])),
            "order_links": order_links(selected),
        }

    @app.post("/review/{search_id}")
    async def review(
        search_id: str, decision: ReviewDecision, user_id: str = Depends(current_user_id), runtime: Runtime = Depends(rt)
    ):
        row = await owned(search_id, user_id, runtime)
        values, nxt = await runtime.state(search_id)
        if row["status"] != "awaiting_review" or nxt != ("human_review",):
            raise HTTPException(status.HTTP_409_CONFLICT, f"search is '{row['status']}', not awaiting review")
        errors = decision_errors(values.get("results", []), decision)
        if errors:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, errors)
        try:
            values = await runtime.resume(search_id, decision)
        except TooManySearchesError as e:
            raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from None
        selected = values.get("selected", [])
        return {"search_id": search_id, "status": values.get("status"), "order_links": order_links(selected)}

    return app


app = create_app()
