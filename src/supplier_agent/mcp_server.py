"""MCP server (P9): read-only tools so Claude Desktop (or any MCP client) can search parts.

    uv run python -m supplier_agent.mcp_server          # stdio; see docs/MCP.md for the Claude Desktop config

Like a shop window with no till: you can look up offers, spec sheets and verdicts, but nothing is approved,
accepted, exported or ordered here (rule 4/5). So:

- search_offers runs the same graph as the app (live APIs, same ranking and number guardrail) but stops before
  human review, and returns NO order links (links appear only after approval in the app);
- spec, comparison and alternatives tools read stored, page-cited data and use code only (no LLM, no downloads,
  no writes);
- every number comes from an API response or a stored datasheet quote, with its source (rule 1/3).

This is a local backend process (stdio) that reads .env like the CLI scripts; never expose it over HTTP.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import date
from functools import cached_property
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations
from pydantic import ValidationError

from supplier_agent.models import RankedOffer, RequestItem, SearchRequest
from supplier_agent.rag.alternatives import offered, rank_candidates
from supplier_agent.rag.compare import compare_specs
from supplier_agent.rag.pipeline import stored_spec
from supplier_agent.terms import LIST_PRICE_NOTE

log = logging.getLogger(__name__)
MAX_OFFERS = 8
APPROVAL_NOTE = ("Read-only: nothing is approved or ordered here. Order links are shown only after you approve a "
                 "search in the Supplier Discovery app (scripts/search.py or the API).")


def offer_view(o: RankedOffer) -> dict[str, Any]:
    r = o.record
    return {
        "rank": o.rank,
        "eligible": o.eligible,
        "supplier": r.supplier_name,
        "authorized": r.distributor_type == "authorized",
        "source": r.source_name,
        "source_tier": r.source_tier,
        "fetched_at": r.fetched_at.isoformat(),
        "order_qty": o.order_qty,
        "unit_price": str(r.unit_price_at_qty) if r.unit_price_at_qty is not None else None,
        "currency": r.price_breaks[0].currency if r.price_breaks else None,
        "total_inr": str(r.total_inr_at_qty) if r.total_inr_at_qty is not None else None,
        "price_basis": o.price_basis,
        "import_duty": o.import_duty_badge,
        "stock": r.stock_qty,
        "lead_time_days": r.lead_time_days,
        "delivery": o.delivery_label,
        "latest_arrival": o.latest_arrival.isoformat() if o.latest_arrival else None,
        "earliest_arrival": o.earliest_arrival.isoformat() if o.earliest_arrival else None,
        "reasons": o.reasons,
    }


class Tools:
    """The tool logic, with dependencies passed in (tests use fakes). Real dependencies load lazily."""

    def __init__(self, graph_factory: Callable[[], Any] | None = None, client: Any = None, chunks: Any = None,
                 embedder: Any = None) -> None:
        self._graph_factory, self._client, self._chunks, self._embedder = graph_factory, client, chunks, embedder

    # ---- lazy real deps (only built when a tool needs them)
    @cached_property
    def graph(self) -> Any:
        if self._graph_factory is not None:
            return self._graph_factory()
        from supplier_agent.db import SupabaseApiCache
        from supplier_agent.fx import FxRates
        from supplier_agent.graph import build_graph
        from supplier_agent.sources.digikey import DigiKeyClient
        from supplier_agent.sources.element14 import Element14Client
        from supplier_agent.sources.mouser import MouserClient

        cache = SupabaseApiCache()
        providers = {"mouser": MouserClient.from_settings(cache), "digikey": DigiKeyClient.from_settings(cache),
                     "element14": Element14Client.from_settings(cache)}
        return build_graph(providers, FxRates(cache), human_review=False)  # no LLM, no research, no alternatives

    @cached_property
    def client(self) -> Any:
        if self._client is None:
            from supplier_agent.db import get_service_client

            self._client = get_service_client()
        return self._client

    @cached_property
    def chunk_store(self) -> Any:
        if self._chunks is None:
            from supplier_agent.rag.chunks import SupabaseChunkStore

            self._chunks = SupabaseChunkStore()
        return self._chunks

    @cached_property
    def embed(self) -> Any:
        if self._embedder is None:
            from supplier_agent.rag.chunks import FastEmbedder

            self._embedder = FastEmbedder()
        return self._embedder

    # ---- tools
    async def search_offers(self, mpn: str, qty: int, deadline: str | None = None,
                            manufacturer: str | None = None) -> dict[str, Any]:
        try:
            item = RequestItem(mpn=mpn, qty=qty, manufacturer=manufacturer or None)
            request = SearchRequest(items=[item], deadline=date.fromisoformat(deadline) if deadline else None)
        except (ValidationError, ValueError) as e:
            return {"error": f"invalid request: {str(e).splitlines()[0][:200]}"}
        out = await self.graph.ainvoke({"request": request})
        if out.get("status") == "failed" or not out.get("results"):
            return {"error": "; ".join(out.get("parse_notes", [])) or "search failed"}
        res, used = out["results"][0], out.get("request")
        eligible = [o for o in res.offers if o.eligible]
        return {
            "mpn": res.item.mpn,
            "qty": res.item.qty,
            "deadline": used.deadline.isoformat() if used and used.deadline else None,  # after the guardrail
            "best": offer_view(eligible[0]) if eligible else None,
            "offers": [offer_view(o) for o in res.offers[:MAX_OFFERS]],
            "offers_total": len(res.offers),
            "provider_errors": res.errors,
            "notes": [*out.get("parse_notes", []), *out.get("violations", [])],
            "price_note": LIST_PRICE_NOTE,
            "approval_note": APPROVAL_NOTE,
        }

    def part_specs(self, mpn: str) -> dict[str, Any]:
        spec = stored_spec(self.client, mpn.strip())
        if spec is None:
            return {"error": f"no stored spec sheet for {mpn} (run the datasheet pipeline for it first)"}
        rows = self.client.table("datasheets").select("source_url").eq("mpn", spec.mpn).execute().data
        return {
            "mpn": spec.mpn,
            "category": spec.category,
            "datasheet_url": rows[0].get("source_url") if rows else None,
            "values": {k: {"value": v.value, "text": v.text, "unit": v.unit, "as_printed": v.as_printed,
                           "page": v.page, "quote": v.quote, "condition": v.condition,
                           "proven_for_this_part_number": v.variant_ok is not False}
                       for k, v in spec.values.items()},
            "not_found": spec.missing,
            "refused_by_code": spec.rejected,
        }

    def compare_parts(self, target: str, candidate: str) -> dict[str, Any]:
        t, c = stored_spec(self.client, target.strip()), stored_spec(self.client, candidate.strip())
        if t is None or c is None:
            return {"error": f"no stored spec sheet for {target if t is None else candidate}"}
        if t.category != c.category:
            return {"error": f"different categories: {t.category} vs {c.category}"}
        cmp = compare_specs(t, c)
        return {**cmp.model_dump(mode="json"),
                "verdict_meaning": {"drop_in": "every must-match check passes with proven values; pin functions "
                                               "still not checked",
                                    "similar": "NOT drop-in: see differences and not_checked",
                                    "not_compatible": "a must-match check fails"}[cmp.verdict]}

    def checked_alternatives(self, mpn: str, k: int = 3) -> dict[str, Any]:
        target = stored_spec(self.client, mpn.strip())
        if target is None:
            return {"error": f"no stored spec sheet for {mpn}"}
        rows = self.client.table("part_specs").select("mpn").execute().data
        pool = [s for s in (stored_spec(self.client, r["mpn"]) for r in rows if r["mpn"] != target.mpn)
                if s is not None and s.category == target.category]
        ranked = rank_candidates(target, pool)
        top = offered(ranked, k=max(1, min(k, 10)))
        return {
            "target": target.mpn,
            "category": target.category,
            "pool": len(pool),
            "ruled_out": sum(c.verdict == "not_compatible" for c in ranked),
            "alternatives": [{"mpn": c.candidate_mpn, "verdict": c.verdict, "score": c.score,
                              "proven_downgrade": c.downgraded, "differences": c.differences,
                              "not_checked": c.not_checked} for c in top],
            "note": ("From stored, page-cited spec sheets only (code verdicts; no new downloads). Accepting an "
                     "alternative needs your approval in the app."),
        }

    async def search_datasheet(self, query: str, mpn: str | None = None, k: int = 5) -> dict[str, Any]:
        from supplier_agent.rag.chunks import search_chunks

        hits = await search_chunks(query, self.chunk_store, self.embed, mpn=mpn.strip() if mpn else None,
                                   k=max(1, min(k, 10)))
        return {"query": query, "mpn": mpn,
                "results": [{"mpn": h["mpn"], "page": h["page"], "kind": h.get("kind"),
                             "text": " ".join(str(h["content"]).split())[:900]} for h in hits],
                "note": "Datasheet excerpts with page numbers (copyrighted text: quote briefly)."}


def build_server(tools: Tools | None = None) -> MCPServer:
    t = tools or Tools()
    server = MCPServer(
        name="supplier-discovery",
        instructions=("Read-only electronic-component procurement tools. Prices, stock and lead times come only "
                      "from distributor APIs; spec values come from datasheets with page numbers; verdicts are made "
                      "by code. Never call a part drop-in unless compare_parts says drop_in. Nothing can be "
                      "approved or ordered through these tools."),
    )
    live = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=True)
    local = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)

    @server.tool(annotations=live, description=(
        "Live offers for one part from Mouser, Digi-Key and element14 (India, INR), ranked by code for the "
        "quantity and optional deadline (YYYY-MM-DD). No order links (those need approval in the app)."))
    async def search_offers(mpn: str, qty: int, deadline: str | None = None, manufacturer: str | None = None) -> dict:
        return await t.search_offers(mpn, qty, deadline, manufacturer)

    @server.tool(annotations=local, description=(
        "Stored datasheet spec sheet for a part: each value with its page and verbatim quote."))
    def part_specs(mpn: str) -> dict:
        return t.part_specs(mpn)

    @server.tool(annotations=local, description=(
        "Code-only comparison of two parts' stored spec sheets: verdict (drop_in / similar / not_compatible), "
        "every check, proven differences and what was not checked."))
    def compare_parts(target: str, candidate: str) -> dict:
        return t.compare_parts(target, candidate)

    @server.tool(annotations=local, description=(
        "Checked alternatives for a part from the stored spec sheets (code verdicts, top k, not_compatible never "
        "offered). Read-only: no new datasheets are fetched."))
    def checked_alternatives(mpn: str, k: int = 3) -> dict:
        return t.checked_alternatives(mpn, k)

    @server.tool(annotations=local, description=(
        "Search stored datasheet text (vector + keyword) and return excerpts with page numbers, optionally for one "
        "part number."))
    async def search_datasheet(query: str, mpn: str | None = None, k: int = 5) -> dict:
        return await t.search_datasheet(query, mpn, k)

    return server


def main() -> None:
    import sys

    logging.basicConfig(level=logging.WARNING, stream=sys.stderr)  # stdout carries the MCP protocol
    build_server().run("stdio")


if __name__ == "__main__":
    main()
