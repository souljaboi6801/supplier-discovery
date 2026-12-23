"""Compare stored spec sheets (part_specs) in code, no LLM (P6 step 1).

    uv run python scripts/compare_parts.py STM32F103C8T6 GD32F103C8T6 STM32F103CBT6 ...
    uv run python scripts/compare_parts.py STM32F103C8T6 --all     (every stored part of the same category)
"""

from __future__ import annotations

import argparse
import sys

from supplier_agent.db import get_service_client
from supplier_agent.rag.compare import compare_specs
from supplier_agent.rag.specs import PartSpec


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("target")
    ap.add_argument("candidates", nargs="*")
    ap.add_argument("--all", action="store_true")
    args = ap.parse_args()

    rows = get_service_client().table("part_specs").select("mpn,spec").execute().data
    specs = {r["mpn"]: PartSpec.model_validate(r["spec"]) for r in rows}
    if args.target not in specs:
        sys.exit(f"no stored spec for {args.target}")
    target = specs[args.target]
    names = args.candidates or ([m for m, s in specs.items() if s.category == target.category and m != target.mpn]
                                if args.all else [])
    results = []
    for name in names:
        if name not in specs:
            print(f"{name}: no stored spec")
            continue
        results.append(compare_specs(target, specs[name]))
    for c in sorted(results, key=lambda c: (c.verdict != "drop_in", c.verdict == "not_compatible", -c.score)):
        print(f"\n{c.candidate_mpn}: {c.verdict.upper()} (score {c.score})")
        for d in c.differences:
            print(f"  - {d}")
        for n in c.not_checked:
            print(f"  ? {n}")


if __name__ == "__main__":
    main()
