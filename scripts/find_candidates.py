"""Find possible alternatives with Digi-Key parametric search (P6 step 4a). Shortlist only: no verdicts.

    uv run python scripts/find_candidates.py TLV1117-33IDCYR [--category ldo] [-n 5]

Category defaults to the datasheet manifest's. Distributor parameters only choose which datasheets to read next.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import sys

from supplier_agent.config import PROJECT_ROOT
from supplier_agent.rag.discovery import find_candidates
from supplier_agent.sources.digikey import DigiKeyClient

MANIFEST = PROJECT_ROOT / "evals" / "datasets" / "datasheets_p5.csv"


def category_of(mpn: str) -> str | None:
    rows = csv.DictReader(MANIFEST.read_text(encoding="utf-8").splitlines())
    return next((r["category"] for r in rows if r["mpn"] == mpn), None)


async def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("mpn")
    ap.add_argument("--category")
    ap.add_argument("-n", type=int, default=5)
    args = ap.parse_args()
    category = args.category or category_of(args.mpn)
    if not category:
        sys.exit("no category: pass --category (mcu, ldo, diode, can_transceiver, ...)")
    dk = DigiKeyClient.from_settings()
    try:
        d = await find_candidates(args.mpn, category, dk, n=args.n)
    finally:
        await dk.aclose()
    print(f"{d.target_mpn} ({category}) — Digi-Key category: {d.dk_category or '-'}; {d.found} in stock with "
          f"{' AND '.join(d.filters) or 'no filters'}")
    if d.note:
        print(f"note: {d.note}")
    for c in d.candidates:
        print(f"  {c.mpn:22} {c.manufacturer:24} stock {c.stock:>7}  family {c.family_match:>2}"
              f"{'  same series' if c.same_series else ''}")
    downgrades = {m: why for m, why in d.skipped.items() if "distributor listing" in why}
    print(f"skipped as listed downgrades: {len(downgrades)}; below top {args.n}: "
          f"{sum('below the top' in w for w in d.skipped.values())}")


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)
    else:
        asyncio.run(main())
