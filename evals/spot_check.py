"""Price/stock spot-check list (docs/EVALS.md: "spot-check 20 offers vs the distributor page").

    uv run python evals/spot_check.py [--n 20]

Fetches FRESH offers (in-memory cache, so nothing older than this run), ranks them like the app,
and picks up to --n of them spread across Mouser, Digi-Key and element14 (the best eligible offer
per part per distributor, in BOM order). Writes evals/results/spot_check_<timestamp>.md with what
our output says, in the distributor's own currency, so a person can open each link and compare.
Check the pages soon after running: stock moves.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import sys
from datetime import UTC, datetime

from supplier_agent.config import PROJECT_ROOT
from supplier_agent.db import InMemoryApiCache
from supplier_agent.fx import FxRates
from supplier_agent.models import RequestItem
from supplier_agent.pricing import unit_price_at
from supplier_agent.ranking import rank_offers
from supplier_agent.sources.digikey import DigiKeyClient
from supplier_agent.sources.element14 import Element14Client
from supplier_agent.sources.files import parse_bom
from supplier_agent.sources.mouser import MouserClient

BOM = PROJECT_ROOT / "evals" / "datasets" / "bom_20.csv"
RESULTS = PROJECT_ROOT / "evals" / "results"


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=20)
    args = ap.parse_args()

    items = parse_bom(BOM.read_bytes(), BOM.name).items
    cache = InMemoryApiCache()
    providers = {
        "mouser": MouserClient.from_settings(cache),
        "digikey": DigiKeyClient.from_settings(cache),
        "element14": Element14Client.from_settings(cache),
    }
    fx = FxRates(cache)
    per_provider: dict[str, list[tuple[RequestItem, object]]] = {p: [] for p in providers}
    try:
        for item in items:
            for name, client in providers.items():
                try:
                    records = await client.search_mpn(item.mpn)
                except Exception as e:  # noqa: BLE001 - a failed provider just yields no rows
                    print(f"{name} {item.mpn}: {type(e).__name__}")
                    continue
                rates = await fx.to_inr({b.currency for r in records for b in r.price_breaks})
                ranked = [o for o in rank_offers(records, RequestItem(mpn=item.mpn, qty=item.qty,
                                                                       manufacturer=item.manufacturer), rates)
                          if o.eligible and o.record.distributor_type == "authorized"]
                if ranked:
                    per_provider[name].append((item, ranked[0]))
    finally:
        for c in providers.values():
            await c.aclose()
        await fx.aclose()

    picked = []  # round-robin across distributors so all three are covered
    while len(picked) < args.n and any(per_provider.values()):
        for name in providers:
            if per_provider[name] and len(picked) < args.n:
                picked.append(per_provider[name].pop(0))

    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M")
    lines = [
        f"# Price/stock spot-check list — {datetime.now(UTC):%Y-%m-%d %H:%M} UTC", "",
        "Our output in the distributor's own currency, fetched fresh (no cache). Open each page and compare.", "",
        "| # | Distributor | MPN | Distributor part no. | Order qty | Our unit price at qty | Our stock | Page |",
        "|---|---|---|---|---|---|---|---|",
    ]
    rows = []
    for i, (item, o) in enumerate(picked, 1):
        r = o.record
        brk = unit_price_at(r.price_breaks, o.order_qty or item.qty)
        price = f"{brk.unit_price} {brk.currency} (break {brk.qty}+)" if brk else "—"
        lines.append(f"| {i} | {r.supplier_name} | {r.mpn} | {r.supplier_part_number} | {o.order_qty} | "
                     f"{price} | {r.stock_qty} | {r.product_url} |")
        rows.append([i, r.source_name, r.mpn, r.supplier_part_number, o.order_qty,
                     brk.unit_price if brk else "", brk.currency if brk else "", brk.qty if brk else "",
                     r.stock_qty, r.product_url, r.fetched_at.isoformat()])
    RESULTS.mkdir(parents=True, exist_ok=True)
    md = RESULTS / f"spot_check_{stamp}.md"
    md.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with (RESULTS / f"spot_check_{stamp}.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["n", "source", "mpn", "sku", "order_qty", "unit_price", "currency", "break_qty", "stock", "url",
                    "fetched_at"])
        w.writerows(rows)
    print("\n".join(lines))
    print(f"\nWrote {md.relative_to(PROJECT_ROOT)} ({len(picked)} offers)")


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)
    else:
        asyncio.run(main())
