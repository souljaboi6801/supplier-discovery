"""Prove variant-specific specs by decoding part numbers with each datasheet's ordering-information scheme (P6 step 2).

    uv run python scripts/decode_part_numbers.py [--mpn STM32F103C8T6 ...]          (dry run: shows what changes)
    uv run python scripts/decode_part_numbers.py --write                              (updates part_specs)

No LLM. Parts whose datasheet has no "Example: ..." scheme (e.g. GigaDevice lists full part numbers in a table) are
skipped; their values were already tied to the part number by the extraction's row check.
"""

from __future__ import annotations

import argparse
import sys
from typing import Any

from supplier_agent.db import get_service_client
from supplier_agent.rag.partnumber import Scheme, decode, merge_decoded, parse_scheme
from supplier_agent.rag.specs import PartSpec


def find_scheme(client: Any, mpn: str) -> Scheme | None:
    hits = (client.table("datasheet_chunks").select("id,page").eq("mpn", mpn)
            .ilike("content", "%Example:%").execute().data)
    for page in sorted({h["page"] for h in hits}):
        chunks = (client.table("datasheet_chunks").select("id,mpn,page,kind,content").eq("mpn", mpn)
                  .in_("page", [page, page + 1]).execute().data)
        scheme = parse_scheme([c for c in chunks if c.get("kind") != "table"])
        if scheme is not None and decode(mpn, scheme):
            return scheme
    return None


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("--mpn", nargs="*")
    ap.add_argument("--write", action="store_true")
    args = ap.parse_args()

    client = get_service_client()
    q = client.table("part_specs").select("mpn,spec,datasheet_id")
    if args.mpn:
        q = q.in_("mpn", args.mpn)
    for row in sorted(q.execute().data, key=lambda r: r["mpn"]):
        spec = PartSpec.model_validate(row["spec"])
        scheme = find_scheme(client, spec.mpn)
        if scheme is None:
            print(f"SKIP     {spec.mpn:16} no ordering-information scheme that fits this part number")
            continue
        decoded = decode(spec.mpn, scheme)
        m = merge_decoded(spec, decoded)
        shown = ", ".join(f"{k}={v.text if v.unit == 'text' else f'{v.value:g}{v.unit}'}" for k, v in decoded.items())
        print(f"DECODED  {spec.mpn:16} p.{scheme.page}: {shown}")
        print(f"         added/proven: {', '.join(m.added) or '-'} | confirmed: {', '.join(m.confirmed) or '-'}"
              f" | conflicts: {', '.join(m.conflicts) or '-'}")
        for k in m.conflicts:
            print(f"         {k}: {m.spec.rejected[k]}")
        if args.write and (m.added or m.conflicts):
            client.table("part_specs").update({"spec": m.spec.model_dump(mode="json")}).eq("mpn", spec.mpn).execute()
    if not args.write:
        print("\n(dry run: add --write to update part_specs)")


if __name__ == "__main__":
    main()
