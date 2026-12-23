"""Find and check alternatives for one part, end to end (P6 step 4b).

    uv run python scripts/find_alternatives.py TLV1117-33IDCYR [--category ldo] [-n 5]

Digi-Key shortlist -> each candidate's datasheet (fetched once, private bucket) -> checked spec (LLM points, code
checks; new parts cost a few LLM calls) -> part-number proof -> compare_specs verdicts. Nothing is accepted here:
accepting an alternative needs human approval (rule 4).
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from find_candidates import category_of  # same folder

from supplier_agent.db import SupabaseApiCache, get_service_client
from supplier_agent.llm import LLMGateway
from supplier_agent.rag.chunks import FastEmbedder, SupabaseChunkStore
from supplier_agent.rag.ingest import Fetcher, SupabaseDatasheetStore
from supplier_agent.rag.pipeline import Deps, find_alternatives
from supplier_agent.sources.digikey import DigiKeyClient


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

    dk, fetcher, llm = DigiKeyClient.from_settings(SupabaseApiCache()), Fetcher(), LLMGateway()
    deps = Deps(client=get_service_client(), source=dk, fetcher=fetcher, datasheets=SupabaseDatasheetStore(),
                chunks=SupabaseChunkStore(), embedder=FastEmbedder(), llm=llm)
    try:
        res = await find_alternatives(args.mpn, category, deps, n=args.n)
    finally:
        await dk.aclose()
        await fetcher.aclose()

    d = res.discovery
    print(f"{res.target_mpn} ({category})")
    if d:
        print(f"shortlist: {len(d.candidates)} of {d.found} in-stock Digi-Key parts with {' AND '.join(d.filters) or '-'}"
              f"{'; ' + d.note if d.note else ''}")
    for p in res.prepared:
        print(f"  {p.status.upper():9} {p.mpn:22} {p.detail}")
    if res.note:
        print(f"note: {res.note}")
    print("\nverdicts (code-only comparison of datasheet values):")
    for c in res.ranked:
        tag = " [proven downgrade]" if c.downgraded else ""
        print(f"  {c.candidate_mpn:22} {c.verdict.upper():15} score {c.score}{tag}")
        for line in c.differences[:3]:
            print(f"      - {line}")
        unknown = [n for n in c.not_checked if not n.startswith("pin functions")]
        if unknown:
            print(f"      ? {len(unknown)} not proven: {'; '.join(unknown[:2])}{' ...' if len(unknown) > 2 else ''}")
    print(f"\nLLM cost this run: ${llm.budget.spent_usd:.4f}. Accepting an alternative needs your approval.")


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)
    else:
        asyncio.run(main())
