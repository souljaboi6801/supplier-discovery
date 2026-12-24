"""FastAPI (thin): agent endpoints only. Holds all secret keys; Streamlit never does.

Run (Windows needs the selector loop for async Postgres):
    uv run uvicorn supplier_agent.api.main:app --loop asyncio:SelectorEventLoop
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import date
from decimal import Decimal
from typing import Any

from fastapi import (
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    Request,
    Response,
    UploadFile,
    status,
)
from pydantic import BaseModel, Field, ValidationError, model_validator

from supplier_agent.api.auth import current_user_id
from supplier_agent.api.runtime import Runtime, TooManySearchesError
from supplier_agent.graph.nodes.review import VERDICT_LABEL, decision_errors
from supplier_agent.models import (
    AlternativeOption,
    ItemResult,
    ReviewDecision,
    SearchRequest,
    SelectedOffer,
)
from supplier_agent.order import build_summary, to_csv, to_xlsx
from supplier_agent.sources.files import MAX_BYTES, BomError, parse_bom
from supplier_agent.sources.quotes import QuoteError, parse_quote
from supplier_agent.terms import LIST_PRICE_NOTE

MAX_QUOTE_FILES = 10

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


def public_alternatives(alts: list[AlternativeOption]) -> list[dict[str, Any]]:
    """Alternatives without order links (rule 4), with the verdict label that says what 'similar' means."""
    out = []
    for a in alts:
        d = a.model_dump(mode="json")
        d["verdict_label"] = VERDICT_LABEL[a.candidate.verdict]
        for o in d["result"]["offers"]:
            o["record"]["product_url"] = None
        out.append(d)
    return out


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
            "alternative_for": s.alternative_for,
            "alternative_verdict": s.verdict,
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
            "earliest_arrival": s.offer.earliest_arrival.isoformat() if s.offer.earliest_arrival else None,
            "url": s.offer.record.product_url,  # None for quote-file offers: order as the supplier's quote says
            "source": s.offer.record.notes if s.offer.record.source_tier == 3 else s.offer.record.source_name,
        }
        for s in selected
    ]


def summary_json(results: list[ItemResult], selected: list[SelectedOffer]) -> dict[str, Any]:
    return build_summary(results, selected).model_dump(mode="json")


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
    from supplier_agent.rag.finder import rag_finder
    from supplier_agent.sources.digikey import DigiKeyClient
    from supplier_agent.sources.element14 import Element14Client
    from supplier_agent.sources.mouser import MouserClient
    from supplier_agent.sources.research import web_researcher

    get_settings().apply_langsmith_env()
    cache = SupabaseApiCache()
    providers = {
        "mouser": MouserClient.from_settings(cache),
        "digikey": DigiKeyClient.from_settings(cache),
        "element14": Element14Client.from_settings(cache),
    }
    fx = FxRates(cache)
    try:
        async with (
            postgres_pool_checkpointer() as saver,
            rag_finder(providers["digikey"]) as finder,
            web_researcher(cache) as researcher,
        ):
            graph = build_graph(providers, fx, llm=LLMGateway(), checkpointer=saver, alternatives=finder,
                                research=researcher)
            runtime = Runtime(graph, SupabaseSearchRepo(), max_daily_per_user=get_settings().daily_searches_per_user)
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

    app = FastAPI(title="Supplier Discovery Agent", version="0.4.1", lifespan=lifespan)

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

    @app.post("/search/bom", status_code=status.HTTP_202_ACCEPTED)
    async def search_bom(
        file: UploadFile = File(...),
        deadline: date | None = Form(default=None),
        import_duty_pct: Decimal | None = Form(default=None, ge=0, le=100),
        quotes: list[UploadFile] = File(default=[]),  # optional supplier quotes (.csv/.xlsx/.pdf), Tier 3
        quote_currency: str | None = Form(default=None, max_length=3),  # only for rows that do not state one
        quotes_authorized: bool = Form(default=False),  # the user vouches the quoting sellers are authorized
        user_id: str = Depends(current_user_id),
        runtime: Runtime = Depends(rt),
    ):
        data = await file.read(MAX_BYTES + 1)
        try:
            bom = parse_bom(data, file.filename or "")
            request = SearchRequest(items=bom.items, deadline=deadline)
        except (BomError, ValidationError) as e:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(e)) from None
        if len(quotes) > MAX_QUOTE_FILES:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"at most {MAX_QUOTE_FILES} quote files")
        quote_records, quote_problems = [], []
        for q in quotes:
            try:
                parsed = parse_quote(await q.read(MAX_BYTES + 1), q.filename or "", currency=quote_currency,
                                     authorized=quotes_authorized)
            except QuoteError as e:
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"{(q.filename or '')[:80]}: {e}") from None
            quote_records += parsed.records
            quote_problems += [f"{(q.filename or '')[:80]}: {p}" for p in parsed.problems]
        graph_input: dict[str, Any] = {"request": request}
        if quote_records:
            graph_input["quotes"] = quote_records
        if import_duty_pct is not None:
            graph_input["import_duty_pct"] = import_duty_pct
        record = {"bom_file": (file.filename or "")[:200], "request": request.model_dump(mode="json"),
                  "quote_files": [(q.filename or "")[:200] for q in quotes]}
        try:
            sid = await runtime.start(user_id, graph_input, record)
        except TooManySearchesError as e:
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, str(e)) from None
        return {"search_id": sid, "status": "queued", "lines": len(bom.items), "skipped_rows": bom.problems,
                "quote_lines": len(quote_records), "quote_skipped_rows": quote_problems}

    @app.get("/search/{search_id}/export")
    async def export(
        search_id: str, format: str = "xlsx", user_id: str = Depends(current_user_id), runtime: Runtime = Depends(rt)
    ):
        if format not in ("csv", "xlsx"):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "format must be csv or xlsx")
        row = await owned(search_id, user_id, runtime)
        if row["status"] != "approved":  # rule 4: export only after human approval
            raise HTTPException(status.HTTP_409_CONFLICT, f"search is '{row['status']}'; approve it before exporting")
        values, _ = await runtime.state(search_id)
        summary = build_summary(values.get("results", []), values.get("selected", []))
        if format == "csv":
            body, media = to_csv(summary, search_id), "text/csv; charset=utf-8"
        else:
            body, media = to_xlsx(summary, search_id), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        name = f"order-{search_id[:8]}.{format}"
        return Response(body, media_type=media, headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @app.get("/searches")
    async def list_searches(user_id: str = Depends(current_user_id), runtime: Runtime = Depends(rt)):
        rows = await runtime.repo.list_for_user(user_id, 20)
        return [{"search_id": r["id"], "status": r["status"], "created_at": r.get("created_at"),
                 "items": [i.get("mpn") for i in ((r.get("request") or {}).get("request") or {}).get("items", [])][:5],
                 "query": (r.get("request") or {}).get("query"), "bom_file": (r.get("request") or {}).get("bom_file")}
                for r in rows]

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
            "progress": [e.get("message") or e.get("step") for e in await runtime.repo.get_events(search_id, 30)],
            "notes": values.get("parse_notes", []),
            "violations": values.get("violations", []),
            "deadline": values["request"].deadline if values.get("request") else None,
            "results": public_results(values.get("results", [])),
            "alternatives": public_alternatives(values.get("alternatives", [])),
            "alt_notes": values.get("alt_notes", []),
            "research_notes": values.get("research_notes", []),
            "order_links": order_links(selected),
            "order_summary": summary_json(values.get("results", []), selected) if approved else None,
            "price_note": LIST_PRICE_NOTE,
        }

    @app.post("/review/{search_id}")
    async def review(
        search_id: str, decision: ReviewDecision, user_id: str = Depends(current_user_id), runtime: Runtime = Depends(rt)
    ):
        row = await owned(search_id, user_id, runtime)
        values, nxt = await runtime.state(search_id)
        if row["status"] != "awaiting_review" or nxt != ("human_review",):
            raise HTTPException(status.HTTP_409_CONFLICT, f"search is '{row['status']}', not awaiting review")
        errors = decision_errors(values.get("results", []), decision, values.get("alternatives", []))
        if errors:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, errors)
        try:
            values = await runtime.resume(search_id, decision)
        except TooManySearchesError as e:
            raise HTTPException(status.HTTP_409_CONFLICT, str(e)) from None
        selected = values.get("selected", [])
        out = {"search_id": search_id, "status": values.get("status"), "order_links": order_links(selected),
               "price_note": LIST_PRICE_NOTE}
        if values.get("status") == "approved":
            out["order_summary"] = summary_json(values.get("results", []), selected)
        return out

    return app


app = create_app()
