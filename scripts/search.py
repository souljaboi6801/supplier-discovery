"""Run one search end-to-end from the command line (P3 demo).

    uv run python scripts/search.py "need 100 STM32F103C8T6 and 500 NE555P by 2027-01-31"
    uv run python scripts/search.py --resume <thread_id>      # reload a saved run
    uv run python scripts/search.py --approve <thread_id> [--pick 0=digikey:497-6063-ND]
    uv run python scripts/search.py --reject <thread_id>
    uv run python scripts/search.py --bom my_bom.csv --deadline 2027-01-31     # CSV or .xlsx
    uv run python scripts/search.py --approve <thread_id> --export order.xlsx    # export only after approval
    uv run python scripts/search.py --resume <thread_id> --export order.csv      # re-export an approved run
    uv run python scripts/search.py "need 10 X by ..." --no-alternatives        # skip the alternatives branch
    uv run python scripts/search.py "..." --no-research     # skip web research (Tier 2/4) for items Tier 1 leaves short
    uv run python scripts/search.py --bom bom.csv --quote acme.pdf --quote b.xlsx [--quote-currency USD]

Items no supplier can deliver get checked alternative parts (P6): shown with their code verdict; one is used only
if you pick its offer: --pick 1=alt:MPN:digikey:...

Uses the real providers, Groq for parsing, and the Supabase Postgres checkpointer.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path

from langgraph.types import Command

from supplier_agent.config import get_settings
from supplier_agent.db import SupabaseApiCache
from supplier_agent.fx import FxRates
from supplier_agent.graph import build_graph
from supplier_agent.graph.checkpoint import postgres_checkpointer
from supplier_agent.graph.nodes.review import VERDICT_LABEL, decision_errors
from supplier_agent.llm import LLMGateway
from supplier_agent.models import (
    AlternativeOption,
    ItemResult,
    ReviewDecision,
    SearchRequest,
)
from supplier_agent.order import (
    OrderSummary,
    build_summary,
    not_before,
    to_csv,
    to_xlsx,
)
from supplier_agent.rag.finder import rag_finder
from supplier_agent.sources.digikey import DigiKeyClient
from supplier_agent.sources.element14 import Element14Client
from supplier_agent.sources.files import BomError, parse_bom
from supplier_agent.sources.mouser import MouserClient
from supplier_agent.sources.quotes import QuoteError, parse_quote
from supplier_agent.sources.research import web_researcher
from supplier_agent.terms import LIST_PRICE_NOTE


def show(results: list[ItemResult], notes: list[str]) -> None:
    for n in notes:
        print(f"  note: {n}")
    print(f"  note: {LIST_PRICE_NOTE}")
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


def show_alternatives(alts: list[AlternativeOption], notes: list[str]) -> None:
    if not (alts or notes):
        return
    print("\nAlternatives for items no supplier can deliver (used only if you --pick one of their offers):")
    for n in notes:
        print(f"  note: {n}")
    for a in alts:
        c = a.candidate
        print(f"\n  line {a.item_index + 1} {a.for_mpn} -> {c.mpn} ({c.manufacturer or '?'}): {VERDICT_LABEL[c.verdict]}")
        print(f"     {c.headline}")
        for d in c.differences[:4]:
            print(f"     - {d}")
        for p in c.explanation:
            print(f"     * {p}")
        best = a.best
        if best is None:
            print("     no eligible offer for this alternative either")
        for o in a.result.offers:
            if o.eligible:
                r = o.record
                print(f"     #{o.rank} {r.supplier_name[:24]:<24} INR {r.total_inr_at_qty:>11,.2f}  stock {r.stock_qty!s:>6}"
                      f"  [{o.offer_id}]")


def show_summary(summary: OrderSummary) -> None:
    print("\nOrder summary (one order per distributor; order on their own sites)")
    for o in summary.orders:
        charge = f"INR {o.delivery_charge_inr:,.2f}" if o.delivery_charge_inr is not None else "?"
        total = f"INR {o.total_inr:,.2f}" if o.total_inr is not None else "INR ? (charge not verified)"
        badge = f" [{o.import_duty_badge}]" if o.import_duty_badge else ""
        print(f"  {o.supplier}: {len(o.lines)} lines, goods INR {o.subtotal_inr:,.2f} ({o.price_basis}){badge}")
        print(f"     delivery charge {charge} ({o.delivery_charge_label}) -> {total}; "
              f"latest arrival {o.latest_arrival or not_before(o.earliest_arrival)}")
    for u in summary.unfilled:
        print(f"  NOT FILLED line {u.item_index + 1} {u.mpn} x {u.qty}: {u.reason[:150]}")
    print(f"  Grand total INR {summary.grand_total_inr:,.2f} ({summary.grand_total_label})")
    print(f"  {LIST_PRICE_NOTE}")


def export(summary: OrderSummary, thread: str, path: str) -> None:
    out = Path(path)
    if out.suffix.lower() not in (".csv", ".xlsx"):
        sys.exit("--export file must end in .csv or .xlsx")
    out.write_bytes(to_csv(summary, thread) if out.suffix.lower() == ".csv" else to_xlsx(summary, thread))
    print(f"  exported to {out.resolve()}")


async def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # datasheet text has non-ASCII (Windows console)
    ap = argparse.ArgumentParser()
    ap.add_argument("query", nargs="?")
    ap.add_argument("--resume")
    ap.add_argument("--approve")
    ap.add_argument("--reject")
    ap.add_argument("--pick", action="append", default=[], help="ITEM_INDEX=OFFER_ID (with --approve)")
    ap.add_argument("--bom", help="BOM file (.csv or .xlsx) with MPN and Qty columns")
    ap.add_argument("--deadline", type=date.fromisoformat, help="YYYY-MM-DD (with --bom)")
    ap.add_argument("--export", help="write the approved order to .csv or .xlsx")
    ap.add_argument("--quote", action="append", default=[], help="supplier quote file (.csv/.xlsx/.pdf), Tier 3")
    ap.add_argument("--quote-currency", help="currency for quote rows that do not state one (never guessed)")
    ap.add_argument("--quotes-authorized", action="store_true", help="you vouch the quoting sellers are authorized")
    ap.add_argument("--no-research", action="store_true", help="skip web research (Tier 2/4) for short items")
    ap.add_argument("--no-alternatives", action="store_true", help="skip the alternatives branch (faster, no LLM)")
    ap.add_argument("--duty-pct", type=float, help="your own import duty estimate in %% (adds an estimate column)")
    args = ap.parse_args()
    if not (args.query or args.bom or args.resume or args.approve or args.reject):
        ap.error("give a query or --bom FILE, or --resume / --approve / --reject THREAD_ID")
    if args.export and not (args.approve or args.resume):
        ap.error("--export needs --approve (or --resume of an approved run): export only after approval")
    request = None
    if args.bom:
        try:
            bom = parse_bom(Path(args.bom).read_bytes(), args.bom)
            request = SearchRequest(items=bom.items, deadline=args.deadline)
        except (BomError, OSError, ValueError) as e:
            sys.exit(f"BOM not usable: {e}")
        print(f"BOM: {len(bom.items)} lines read" + (f", {len(bom.problems)} rows skipped" if bom.problems else ""))
        for prob in bom.problems:
            print(f"  skipped {prob}")

    quote_records = []
    for qf in args.quote:
        try:
            parsed = parse_quote(Path(qf).read_bytes(), qf, currency=args.quote_currency,
                                 authorized=args.quotes_authorized)
        except (QuoteError, OSError) as e:
            sys.exit(f"quote {qf} not usable: {e}")
        print(f"Quote {qf}: {parsed.supplier}, {len(parsed.records)} parts"
              + (f", valid until {parsed.valid_until}" if parsed.valid_until else ""))
        for prob in parsed.problems:
            print(f"  skipped {prob}")
        quote_records += parsed.records

    get_settings().apply_langsmith_env()  # trace runs to LangSmith project 'supplier-discovery'
    cache = SupabaseApiCache()
    providers = {
        "mouser": MouserClient.from_settings(cache),
        "digikey": DigiKeyClient.from_settings(cache),
        "element14": Element14Client.from_settings(cache),
    }
    fx = FxRates(cache)
    try:
        async with (
            postgres_checkpointer() as saver,
            rag_finder(providers["digikey"]) as finder,
            web_researcher(cache) as researcher,
        ):
            graph = build_graph(providers, fx, llm=LLMGateway(), checkpointer=saver,
                                alternatives=None if args.no_alternatives else finder,
                                research=None if args.no_research else researcher)
            if researcher is None and not args.no_research and not (args.approve or args.reject or args.resume):
                print("  note: web research (Tier 2/4) is off: set TAVILY_API_KEY in .env to search other shops "
                      "when the distributor APIs come up short")
            thread = args.resume or args.approve or args.reject or str(uuid.uuid4())
            config = {"configurable": {"thread_id": thread}}
            if args.approve or args.reject:
                snap = await graph.aget_state(config)
                if snap.next != ("human_review",):
                    sys.exit(f"run {thread} is not waiting for review (status: {snap.values.get('status')})")
                picks = {int(k): v for k, v in (p.split("=", 1) for p in args.pick)}
                decision = ReviewDecision(action="approve" if args.approve else "reject", selections=picks)
                errors = decision_errors(snap.values["results"], decision, snap.values.get("alternatives", []))
                if errors:
                    sys.exit("; ".join(errors))
                values = await graph.ainvoke(Command(resume=decision.model_dump(mode="json")), config)
                print(f"Run {thread}: {values['status']}")
                for sel in values.get("selected", []):
                    r = sel.offer.record
                    if sel.alternative_for:
                        print(f"  ALTERNATIVE accepted for {sel.alternative_for} ({sel.verdict}); check the pinout")
                    print(f"  {r.mpn} x {sel.offer.order_qty} from {r.supplier_name}: INR {r.total_inr_at_qty:,.2f} "
                          f"({sel.offer.price_basis}); delivery {sel.offer.delivery_label or 'not stated'}")
                    print(f"    order here: {r.product_url}" if r.product_url else f"    order per the supplier's quote: {r.notes}")
                if values["status"] == "approved":
                    summary = build_summary(values["results"], values["selected"])
                    show_summary(summary)
                    if args.export:
                        export(summary, thread, args.export)
                return
            if args.resume:
                values = (await graph.aget_state(config)).values
                if not values:
                    sys.exit(f"no saved run {thread}")
                print(f"Reloaded run {thread} from the Supabase checkpointer")
                if args.export:
                    if values.get("status") != "approved":
                        sys.exit(f"run {thread} is '{values.get('status')}': approve it before exporting")
                    summary = build_summary(values["results"], values.get("selected", []))
                    show_summary(summary)
                    export(summary, thread, args.export)
                    return
            else:
                graph_input = {"request": request} if request is not None else {"query": args.query}
                if quote_records:
                    graph_input["quotes"] = quote_records
                if args.duty_pct is not None:
                    graph_input["import_duty_pct"] = Decimal(str(args.duty_pct))
                values = await graph.ainvoke(graph_input, config)
                print(f"Run {thread}: {values.get('status')}")
                if values.get("status") == "awaiting_review":
                    print(f"  approve: uv run python scripts/search.py --approve {thread} [--pick 0=OFFER_ID]")
            show(values.get("results", []), [*values.get("parse_notes", []), *values.get("research_notes", [])])
            show_alternatives(values.get("alternatives", []), values.get("alt_notes", []))
    finally:
        for p in providers.values():
            await p.aclose()
        await fx.aclose()


if __name__ == "__main__":
    asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)
