"""Prove variant-specific specs from the part number (P6 step 2): the datasheet's ordering-information scheme
(pins, flash, package, temperature) and, for MCUs, the device table column for the part (SRAM).

    uv run python scripts/decode_part_numbers.py [--mpn STM32F103C8T6 ...]          (dry run: shows what changes)
    uv run python scripts/decode_part_numbers.py --write                              (updates part_specs)

No LLM. GigaDevice has no "Example: ..." scheme (its tables name each part's suffix, C8/CB/...), so only SRAM is
read for it; its other values were tied to the part number by the extraction's row check.
"""

from __future__ import annotations

import argparse
import sys

from supplier_agent.db import get_service_client
from supplier_agent.rag.pipeline import prove_variants
from supplier_agent.rag.specs import PartSpec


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
        proven = prove_variants(client, spec)
        if proven is None:
            print(f"SKIP     {spec.mpn:16} no ordering-information scheme or device table that fits this part number")
            continue
        decoded, m = proven
        shown = ", ".join(f"{k}={v.text if v.unit == 'text' else f'{v.value:g}{v.unit}'}" for k, v in decoded.items())
        pages = sorted({v.page for v in decoded.values()})
        print(f"DECODED  {spec.mpn:16} p.{','.join(map(str, pages))}: {shown}")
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
