"""Datasheet chunks -> checked, page-cited spec sheets in `part_specs` (P5 step 3).

    uv run python scripts/extract_specs.py [--mpn TLV1117-33IDCYR ...] [--only vout dropout_v] [--manifest ...]

Category per part comes from the manifest's `category` column (see rag/specs.py CATEGORIES).
Only parts whose datasheet is `ingested` (scripts/chunk_datasheets.py) are read. Writes a review list
evals/results/specs_<stamp>.md: every kept value with page + quote, to check against the PDF by hand.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import sys
from datetime import datetime
from pathlib import Path

from supplier_agent.config import PROJECT_ROOT
from supplier_agent.llm import LLMGateway
from supplier_agent.rag.chunks import FastEmbedder, SupabaseChunkStore
from supplier_agent.rag.specs import PartSpec, extract_part, params_for

DEFAULT_MANIFEST = PROJECT_ROOT / "evals" / "datasets" / "datasheets_p5.csv"
RESULTS = PROJECT_ROOT / "evals" / "results"


def report(specs: list[PartSpec], spent: float) -> str:
    lines = [f"# Spec extraction {datetime.now():%Y-%m-%d %H:%M}", "",
             "Every kept value and quote is printed in the cited chunk (checked in code). The LLM note (max/typ, condition) is NOT checked. Check each row against the PDF page.",
             f"LLM cost: ${spent:.4f}", ""]
    for s in specs:
        lines += [(f"## {s.mpn} ({s.category}) — {len(s.values)} kept, {len(s.rejected)} rejected, "
                   f"{len(s.missing)} not found, {s.chunks_read} chunks read"), "",
                  "| param | value | as printed | page | quote | variant | LLM note (unchecked) | checked |",
                  "|---|---|---|---|---|---|---|---|"]
        for key in [p.key for p in params_for(s.category)]:
            v = s.values.get(key)
            if v:
                shown = v.text if v.unit == "text" else f"{v.value:g} {v.unit}".strip()
                quote = " ".join(v.quote.split()).replace("|", "/")[:120]
                flag = {True: "row names part", False: "⚠ not tied to this part number", None: ""}[v.variant_ok]
                lines.append(f"| {key} | {shown} | {v.as_printed} | {v.page} | {quote} | {flag} | "
                             f"{v.condition or ''} | |")
            elif key in s.rejected:
                lines.append(f"| {key} | REJECTED: {s.rejected[key]} | | | | | | |")
            else:
                lines.append(f"| {key} | not found | | | | | | |")
        lines.append("")
    return "\n".join(lines)


def merge_only(client, mpn: str, category: str, new: PartSpec) -> PartSpec:
    """Targeted re-run: new checked values replace stored ones; keys not found again keep the stored value."""
    rows = client.table("part_specs").select("spec").eq("mpn", mpn).execute().data
    if not rows:
        return new
    old = PartSpec.model_validate(rows[0]["spec"])
    for key, value in new.values.items():
        old.values[key] = value
        old.rejected.pop(key, None)
        old.missing = [m for m in old.missing if m != key]
    for key, why in new.rejected.items():
        if key not in old.values:
            old.rejected[key] = why
    old.chunks_read += new.chunks_read
    old.extracted_at = new.extracted_at
    return old


async def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    ap.add_argument("--mpn", nargs="*")
    ap.add_argument("--only", nargs="*", help="re-extract just these parameters and merge them into the stored spec "
                                              "(other stored values stay; a value not found again is kept)")
    args = ap.parse_args()

    rows = list(csv.DictReader(args.manifest.read_text(encoding="utf-8").splitlines()))
    if args.mpn:
        rows = [r for r in rows if r["mpn"] in args.mpn]
    store, embedder, llm = SupabaseChunkStore(), FastEmbedder(), LLMGateway()
    client = store.client
    specs: list[PartSpec] = []
    for row in rows:
        mpn, category = row["mpn"].strip(), row["category"].strip()
        ds = client.table("datasheets").select("id,status").eq("mpn", mpn).execute().data
        if not ds or ds[0]["status"] != "ingested":
            print(f"SKIP      {mpn:18} datasheet not ingested")
            continue
        try:
            spec = await extract_part(mpn, category, store, embedder, llm, only=args.only)
            if args.only:
                spec = merge_only(client, mpn, category, spec)
        except Exception as e:
            print(f"FAILED    {mpn:18} {type(e).__name__}: {e}")
            continue
        spec.datasheet_id = ds[0]["id"]
        client.table("part_specs").upsert({"mpn": mpn, "spec": spec.model_dump(mode="json"),
                                           "datasheet_id": spec.datasheet_id}, on_conflict="mpn").execute()
        specs.append(spec)
        print(f"EXTRACTED {mpn:18} {len(spec.values):>2} kept  {len(spec.rejected):>2} rejected  "
              f"{len(spec.missing):>2} not found  ({spec.chunks_read} chunks read)")
        for k, why in spec.rejected.items():
            print(f"          rejected {k}: {why}")

    if specs:
        RESULTS.mkdir(parents=True, exist_ok=True)
        path = RESULTS / f"specs_{datetime.now():%Y%m%d_%H%M}.md"
        path.write_text(report(specs, llm.budget.spent_usd), encoding="utf-8")
        print(f"\nreview list: {path.relative_to(PROJECT_ROOT)}  (LLM ${llm.budget.spent_usd:.4f})")


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)
    else:
        asyncio.run(main())
