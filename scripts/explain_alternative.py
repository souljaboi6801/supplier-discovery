"""Cited explanation for target -> candidate (P6 step 4c), from stored specs + datasheet chunks.

    uv run python scripts/explain_alternative.py STM32F103C8T6 GD32F103C8T6 [MCP2551-I/SN "TJA1050T/CM,118" ...]

Arguments are pairs (target candidate). Writes evals/results/explain_<stamp>.md: every kept point with the full
text of the excerpts it cites, to check citation support by hand (EVALS: >= 90%), plus the refused points.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime

from supplier_agent.config import PROJECT_ROOT
from supplier_agent.db import get_service_client
from supplier_agent.llm import LLMGateway
from supplier_agent.rag.chunks import FastEmbedder, SupabaseChunkStore
from supplier_agent.rag.compare import compare_specs
from supplier_agent.rag.explain import Explanation, explain
from supplier_agent.rag.pipeline import stored_spec

RESULTS = PROJECT_ROOT / "evals" / "results"


def review(items: list[Explanation], spent: float) -> str:
    lines = [f"# Explanations {datetime.now():%Y-%m-%d %H:%M}", "",
             ("Each kept point passed the code checks (cites shown excerpts; numbers printed there with their units; "
              "no compatibility words unless drop_in). Check by hand: does the cited text support the sentence?"),
             f"LLM cost: ${spent:.4f}", ""]
    for e in items:
        lines += [f"## {e.target_mpn} -> {e.candidate_mpn} ({e.verdict})", "", f"**{e.headline}**", "",
                  f"Searches: {'; '.join(e.searches) or 'none'}", "",
                  "| # | point | cites (part p.page #id) | supported? |", "|---|---|---|---|"]
        for i, p in enumerate(e.points, 1):
            cites = ", ".join(f"{c.mpn} p.{c.page} #{c.chunk_id}" for c in p.citations)
            lines.append(f"| {i} | {p.text.replace('|', '/')} | {cites} | |")
        if e.dropped:
            lines += ["", "Refused by code:"] + [f"- {t} — *{why}*" for t, why in e.dropped]
        lines += ["", "<details><summary>Cited excerpts</summary>", ""]
        for cid in dict.fromkeys(c.chunk_id for p in e.points for c in p.citations):
            ch = e.shown.get(cid, {})
            lines.append(f"- #{cid} {ch.get('mpn')} p.{ch.get('page')}: {' '.join(str(ch.get('content', '')).split())[:900]}")
        lines += ["", "</details>", ""]
    return "\n".join(lines)


async def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("parts", nargs="+", help="target candidate [target candidate ...]")
    args = ap.parse_args()
    if len(args.parts) % 2:
        sys.exit("give pairs: target candidate")
    client, store, embedder, llm = get_service_client(), SupabaseChunkStore(), FastEmbedder(), LLMGateway()
    items = []
    for t_mpn, c_mpn in zip(args.parts[::2], args.parts[1::2], strict=True):
        t, c = stored_spec(client, t_mpn), stored_spec(client, c_mpn)
        if t is None or c is None:
            print(f"{t_mpn} -> {c_mpn}: no stored spec for {t_mpn if t is None else c_mpn}")
            continue
        e = await explain(compare_specs(t, c), t, c, store, embedder, llm)
        items.append(e)
        print(f"\n{e.headline}")
        for p in e.points:
            print(f"  - {p.text}  [{', '.join(f'{x.mpn} p.{x.page}' for x in p.citations)}]")
        for text, why in e.dropped:
            print(f"  x refused: {text}  ({why})")
    if items:
        RESULTS.mkdir(parents=True, exist_ok=True)
        path = RESULTS / f"explain_{datetime.now():%Y%m%d-%H%M%S}.md"
        path.write_text(review(items, llm.budget.spent_usd), encoding="utf-8")
        print(f"\nreview list: {path.relative_to(PROJECT_ROOT)}  (LLM ${llm.budget.spent_usd:.4f})")


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)
    else:
        asyncio.run(main())
