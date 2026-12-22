"""Datasheets -> page-cited chunks + MiniLM vectors in `datasheet_chunks` (P5 step 2).

    uv run python scripts/chunk_datasheets.py [--mpn TLV1117-33IDCYR ...] [--force]
    uv run python scripts/chunk_datasheets.py --ask "dropout voltage at 800 mA" [--mpn TLV1117-33IDCYR] [-k 5]

Without --ask: chunks every datasheet with status `downloaded` (from scripts/ingest_datasheets.py);
--force redoes `ingested` ones too (their old chunks are replaced). With --ask: only searches.
The first run downloads the ~90 MB embedding model once (Hugging Face, user cache folder).
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from supplier_agent.rag.chunks import (
    FastEmbedder,
    SupabaseChunkStore,
    ingest_row,
    search_chunks,
)


async def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # datasheets use −, µ, Ω; Windows console is cp1252
    ap = argparse.ArgumentParser()
    ap.add_argument("--mpn", nargs="*", help="only these parts")
    ap.add_argument("--force", action="store_true", help="re-chunk datasheets already ingested")
    ap.add_argument("--ask", help="search the chunks instead of ingesting")
    ap.add_argument("-k", type=int, default=5)
    ap.add_argument("--vector-only", action="store_true", help="--ask without the keyword list")
    args = ap.parse_args()

    store, embedder = SupabaseChunkStore(), FastEmbedder()
    if args.ask:
        mpn = args.mpn[0] if args.mpn else None
        for hit in await search_chunks(args.ask, store, embedder, mpn=mpn, k=args.k,
                                         hybrid=not args.vector_only):
            text = " ".join(hit["content"].split())
            kind = hit.get("kind", "text")
            print(f"{hit['similarity']:.3f}  {hit['mpn']:16} p.{hit['page']:<4} {kind:5} {text[:150]}")
        return

    rows = await store.rows_to_ingest(args.mpn, args.force)
    if not rows:
        print("nothing to chunk (run scripts/ingest_datasheets.py first, or pass --force)")
        return
    ok = 0
    for row in rows:
        out = await ingest_row(row, store, embedder)
        if out.status == "ingested":
            ok += 1
            extra = f"  ({'; '.join(out.notes)})" if out.notes else ""
            print(f"INGESTED  {out.mpn:18} {out.pages:>4} pages  {out.chunks:>5} chunks ({out.table_chunks} from tables){extra}")
        else:
            print(f"FAILED    {out.mpn:18} {out.error}")
    print(f"\n{ok}/{len(rows)} datasheets chunked and embedded")


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)
    else:
        asyncio.run(main())
