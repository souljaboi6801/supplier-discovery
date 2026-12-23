"""Download datasheets into the private Supabase bucket (P5 step 1).

    uv run python scripts/ingest_datasheets.py [--manifest evals/datasets/datasheets_p5.csv] [--force]

Manifest columns: mpn, manufacturer, manual_url (optional), local_file (optional), why.
local_file: a PDF you saved in a browser because the site refuses automated downloads (relative to the
project root; keep it under datasheets/, which Git ignores). manual_url then says where it came from.
Links come from the Tier 1 distributor records (api_cache first, so usually no API calls) for that
manufacturer; a manual_url is tried first and recorded with url_source = "manual".
Already-downloaded parts are skipped unless --force.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import sys
from pathlib import Path

from supplier_agent.config import PROJECT_ROOT
from supplier_agent.db import SupabaseApiCache
from supplier_agent.rag.ingest import (
    Candidate,
    Fetcher,
    SupabaseDatasheetStore,
    candidates_from_records,
    fetch_datasheet,
)
from supplier_agent.ranking import same_manufacturer
from supplier_agent.sources.digikey import DigiKeyClient
from supplier_agent.sources.element14 import Element14Client
from supplier_agent.sources.http import ProviderError
from supplier_agent.sources.mouser import MouserClient

DEFAULT_MANIFEST = PROJECT_ROOT / "evals" / "datasets" / "datasheets_p5.csv"


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    ap.add_argument("--force", action="store_true", help="download again even if already stored")
    args = ap.parse_args()

    rows = list(csv.DictReader(args.manifest.read_text(encoding="utf-8").splitlines()))
    cache = SupabaseApiCache()
    providers = [MouserClient.from_settings(cache), DigiKeyClient.from_settings(cache),
                 Element14Client.from_settings(cache)]
    fetcher, store = Fetcher(), SupabaseDatasheetStore()
    ok = 0
    try:
        for row in rows:
            mpn, mfr = row["mpn"].strip(), (row.get("manufacturer") or "").strip() or None
            records = []
            for p in providers:
                try:
                    records += await p.search_mpn(mpn)
                except ProviderError as e:
                    print(f"  {mpn}: {e}")
            if mfr:
                records = [r for r in records if same_manufacturer(mfr, r.manufacturer)]
            cands = candidates_from_records(records)
            if (row.get("manual_url") or "").strip():
                cands.insert(0, Candidate(row["manual_url"].strip(), "manual"))

            local = None
            if (row.get("local_file") or "").strip():
                path = PROJECT_ROOT / row["local_file"].strip()
                if not path.is_file():
                    print(f"MISSING    {mpn:18} local_file {row['local_file']} not found")
                    continue
                local = (path.read_bytes(), (row.get("manual_url") or "").strip() or None)
            out = await fetch_datasheet(mpn, mfr, cands, fetcher, store, force=args.force, local_pdf=local)
            if out.status in ("downloaded", "skipped"):
                ok += 1
                shared = " (same PDF as another part)" if out.reused_pdf else ""
                size = f"{(out.byte_size or 0) / 1e6:.1f} MB"
                print(f"{out.status.upper():10} {mpn:18} {size:>8}  {out.url_source:9} {out.source_url}{shared}")
            else:
                print(f"FAILED     {mpn:18} {out.error}")
            for t in out.tried:
                print(f"           tried {t}")
    finally:
        for p in providers:
            await p.aclose()
        await fetcher.aclose()
    print(f"\n{ok}/{len(rows)} datasheets stored in the private '{'datasheets'}' bucket")


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)
    else:
        asyncio.run(main())
