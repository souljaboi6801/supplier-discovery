"""Run one search end-to-end from the command line (P3 demo).

    uv run python scripts/search.py "need 100 STM32F103C8T6 and 500 NE555P by 2027-01-31"
    uv run python scripts/search.py --resume <thread_id>      # reload a saved run
    uv run python scripts/search.py --approve <thread_id> [--pick 0=digikey:497-6063-ND]
    uv run python scripts/search.py --reject <thread_id>

Uses the real providers, Groq for parsing, and the Supabase Postgres checkpointer.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid
from decimal import Decimal

from langgraph.types import Command

from supplier_agent.config import get_settings
from supplier_agent.db import SupabaseApiCache
from supplier_agent.fx import FxRates
from supplier_agent.graph import build_graph
from supplier_agent.graph.checkpoint import postgres_checkpointer
from supplier_agent.graph.nodes.review import decision_errors
from supplier_agent.llm import LLMGateway
from supplier_agent.models import ItemResult, ReviewDecision
from supplier_agent.sources.digikey import DigiKeyClient
from supplier_agent.sources.element14 import Element14Client
from supplier_agent.sources.mouser import MouserClient


def show(results: list[ItemResult], notes: list[str]) -> None:
    for n in notes:
        print(f"  note: {n}")
    for res in results:
        print(f"\n== {res.item.mpn} x {res.item.qty}" + (f" ({res.item.manufacturer})" if res.item.manufacturer else ""))
        for e in res.errors:
            print(f"  ! {e}")
        for o in res.offers:
            r = o.record
            total = f"INR {r.total_inr_at_qty:>11,.2f}" if r.total_inr_at_qty is not None else " " * 15
            head = f"#{o.rank}" if o.rank else " -"
            r_id = f"  [{o.offer_id}]" if o.eligible else ""
            print(
                f"  {head:>3} {r.supplier_name[:26]:<26} {total}  order {o.order_qty!s:>5}"
                f"  stock {r.stock_qty!s:>6}{r_id}"
            )
            badge = f" [{o.import_duty_badge}]" if o.import_duty_badge else ""
            landed = f"; est. landed INR {o.est_landed_inr:,.2f} ({o.est_landed_label})" if o.est_landed_inr else ""
            terms = f"price {o.price_basis}{badge}; delivery {o.delivery_label or 'not stated'}{landed}"
            print(f"       {terms}" + (f" | {'; '.join(o.reasons)}" if o.reasons else ""))


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("query", nargs="?")
    ap.add_argument("--resume")
    ap.add_argument("--approve")
    ap.add_argument("--reject")
    ap.add_argument("--pick", action="append", default=[], help="ITEM_INDEX=OFFER_ID (with --approve)")
    ap.add_argument("--duty-pct", type=float, help="your own import duty estimate in %% (adds an estimate column)")
    args = ap.parse_args()
    if not (args.query or args.resume or args.approve or args.reject):
        ap.error("give a query, or --resume / --approve / --reject THREAD_ID")

    get_settings().apply_langsmith_env()  # trace runs to LangSmith project 'supplier-discovery'
    cache = SupabaseApiCache()
    providers = {
        "mouser": MouserClient.from_settings(cache),
        "digikey": DigiKeyClient.from_settings(cache),
        "element14": Element14Client.from_settings(cache),
    }
    fx = FxRates(cache)
    try:
        async with postgres_checkpointer() as saver:
            graph = build_graph(providers, fx, llm=LLMGateway(), checkpointer=saver)
            thread = args.resume or args.approve or args.reject or str(uuid.uuid4())
            config = {"configurable": {"thread_id": thread}}
            if args.approve or args.reject:
                snap = await graph.aget_state(config)
                if snap.next != ("human_review",):
                    sys.exit(f"run {thread} is not waiting for review (status: {snap.values.get('status')})")
                picks = {int(k): v for k, v in (p.split("=", 1) for p in args.pick)}
                decision = ReviewDecision(action="approve" if args.approve else "reject", selections=picks)
                errors = decision_errors(snap.values["results"], decision)
                if errors:
                    sys.exit("; ".join(errors))
                values = await graph.ainvoke(Command(resume=decision.model_dump(mode="json")), config)
                print(f"Run {thread}: {values['status']}")
                for sel in values.get("selected", []):
                    r = sel.offer.record
                    print(f"  {r.mpn} x {sel.offer.order_qty} from {r.supplier_name}: INR {r.total_inr_at_qty:,.2f} "
                          f"({sel.offer.price_basis}); delivery {sel.offer.delivery_label or 'not stated'}")
                    print(f"    order here: {r.product_url}")
                return
            if args.resume:
                values = (await graph.aget_state(config)).values
                if not values:
                    sys.exit(f"no saved run {thread}")
                print(f"Reloaded run {thread} from the Supabase checkpointer")
            else:
                graph_input = {"query": args.query}
                if args.duty_pct is not None:
                    graph_input["import_duty_pct"] = Decimal(str(args.duty_pct))
                values = await graph.ainvoke(graph_input, config)
                print(f"Run {thread}: {values.get('status')}")
                if values.get("status") == "awaiting_review":
                    print(f"  approve: uv run python scripts/search.py --approve {thread} [--pick 0=OFFER_ID]")
            show(values.get("results", []), values.get("parse_notes", []))
    finally:
        for p in providers.values():
            await p.aclose()
        await fx.aclose()


if __name__ == "__main__":
    asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)
