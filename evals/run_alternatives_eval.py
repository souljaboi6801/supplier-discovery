"""Alternatives eval (docs/EVALS.md, dataset 2): 15 target parts, code-only comparison over the stored spec pool.

    uv run python evals/run_alternatives_eval.py --label "what changed" [--no-record]

For each target: compare with every stored part of the same category (part_specs), rank, and score.
- known alternative offered in top 3: a known alternative is among the top 3 parts that are not ruled out
- known alternative ranked 1st: stricter, since some categories have a small pool
- wrong "compatible" claims: a must_not_suggest part called drop_in, or a drop_in with a proven must-match miss
  (target 0)
This measures compare + rank on a fixed pool; finding candidates (distributor parametric search) is measured later.
Writes evals/results/alternatives_<stamp>.md and adds a row to the docs/EVALS.md results table.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from run_search_eval import insert_result_row  # same folder

from supplier_agent.config import PROJECT_ROOT
from supplier_agent.db import get_service_client
from supplier_agent.rag.alternatives import offered, rank_candidates
from supplier_agent.rag.compare import Comparison
from supplier_agent.rag.specs import PartSpec

DATASET = PROJECT_ROOT / "evals" / "datasets" / "alternatives_15.jsonl"
RESULTS = PROJECT_ROOT / "evals" / "results"
EVALS_MD = PROJECT_ROOT / "docs" / "EVALS.md"


def score_case(case: dict[str, Any], ranked: list[Comparison]) -> dict[str, Any]:
    known, bad = set(case["known_alternatives"]), set(case["must_not_suggest"])
    shown = offered(ranked, 3)
    wrong = [c.candidate_mpn for c in ranked if c.verdict == "drop_in" and
             (c.candidate_mpn in bad or any(ch.must and ch.status in ("fail", "worse") for ch in c.checks))]
    best = next((i + 1 for i, c in enumerate(ranked) if c.candidate_mpn in known and c.verdict != "not_compatible"),
                None)
    return {
        "id": case["id"], "target": case["target_mpn"], "pool": len(ranked),
        "checked_by": case.get("checked_by", "unchecked"),
        "known_in_top3": any(c.candidate_mpn in known for c in shown),
        "known_first": bool(shown) and shown[0].candidate_mpn in known,
        "best_known_rank": best, "wrong_compatible": wrong,
        "must_not_ruled_out": sorted(c.candidate_mpn for c in ranked if c.candidate_mpn in bad and
                                     c.verdict == "not_compatible"),
        "must_not_total": len(bad & {c.candidate_mpn for c in ranked}),
        "missing_known": sorted(known - {c.candidate_mpn for c in ranked}),
        "drop_in_claims": [c.candidate_mpn for c in ranked if c.verdict == "drop_in"],
        "ranked": [(c.candidate_mpn, c.verdict, c.score, c.differences[:2]) for c in ranked],
    }


def report(rows: list[dict[str, Any]], label: str) -> tuple[str, str]:
    n = len(rows)
    top3 = sum(r["known_in_top3"] for r in rows)
    first = sum(r["known_first"] for r in rows)
    wrong = sum(len(r["wrong_compatible"]) for r in rows)
    ruled = sum(len(r["must_not_ruled_out"]) for r in rows)
    must_not = sum(r["must_not_total"] for r in rows)
    drop_ins = sum(len(r["drop_in_claims"]) for r in rows)
    big = [r for r in rows if r["pool"] > 3]  # with 3 or fewer candidates, "in the top 3" is automatic
    checked = {}
    for r in rows:
        checked[r["checked_by"]] = checked.get(r["checked_by"], 0) + 1
    rows_by = ", ".join(f"{who} {k}" for who, k in sorted(checked.items()))
    summary = (f"dataset rows checked by: {rows_by} · known alt offered in top 3: {top3}/{n} (pool > 3: {sum(r['known_in_top3'] for r in big)}/{len(big)})"
               f" · ranked 1st: {first}/{n} (pool > 3: {sum(r['known_first'] for r in big)}/{len(big)})"
               f" · wrong compatible claims: {wrong}"
               f" · must-not parts ruled out: {ruled}/{must_not} · drop-in claims: {drop_ins}")
    lines = [f"# Alternatives eval {datetime.now():%Y-%m-%d %H:%M} — {label}", "", summary, "",
             "| id | target | checked by | pool | top 3 | 1st | best known rank | wrong claims | must-not ruled out | drop-in claims |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        lines.append(f"| {r['id']} | {r['target']} | {r['checked_by']} | {r['pool']} | {'✓' if r['known_in_top3'] else '✗'} | "
                     f"{'✓' if r['known_first'] else '✗'} | {r['best_known_rank'] or '—'} | "
                     f"{', '.join(r['wrong_compatible']) or '0'} | {len(r['must_not_ruled_out'])}/{r['must_not_total']} | "
                     f"{', '.join(r['drop_in_claims']) or '—'} |")
    for r in rows:
        lines += ["", f"## {r['id']} {r['target']}"]
        if r["missing_known"]:
            lines.append(f"known alternatives without a stored spec: {', '.join(r['missing_known'])}")
        for mpn, verdict, sc, diffs in r["ranked"]:
            lines.append(f"- {mpn}: **{verdict}** ({sc}) {'; '.join(diffs)}")
    return summary, "\n".join(lines) + "\n"


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", required=True)
    ap.add_argument("--no-record", action="store_true", help="do not add a row to docs/EVALS.md")
    args = ap.parse_args()

    cases = [json.loads(line) for line in DATASET.read_text(encoding="utf-8").splitlines() if line.strip()]
    rows_db = get_service_client().table("part_specs").select("mpn,spec").execute().data
    pool = {r["mpn"]: PartSpec.model_validate(r["spec"]) for r in rows_db}
    rows = []
    for case in cases:
        target = pool.get(case["target_mpn"])
        if target is None:
            print(f"{case['id']}: no stored spec for {case['target_mpn']}")
            continue
        rows.append(score_case(case, rank_candidates(target, pool.values())))

    summary, md = report(rows, args.label)
    RESULTS.mkdir(parents=True, exist_ok=True)
    path: Path = RESULTS / f"alternatives_{datetime.now():%Y%m%d-%H%M%S}.md"
    path.write_text(md, encoding="utf-8")
    print(summary)
    print(f"report: {path.relative_to(PROJECT_ROOT)}")
    if not args.no_record:
        n = len(rows)
        wrong = sum(len(r["wrong_compatible"]) for r in rows)
        big = [r for r in rows if r["pool"] > 3]
        row = (f"| {datetime.now():%Y-%m-%d} | {args.label} | — | {wrong} wrong compatible | "
               f"{sum(r['known_in_top3'] for r in rows)}/{n} | alternatives eval; ranked 1st "
               f"{sum(r['known_first'] for r in rows)}/{n}; cases with > 3 candidates: top 3 "
               f"{sum(r['known_in_top3'] for r in big)}/{len(big)}, 1st {sum(r['known_first'] for r in big)}/{len(big)}; "
               f"report `{path.relative_to(PROJECT_ROOT).as_posix()}` |")
        EVALS_MD.write_text(insert_result_row(EVALS_MD.read_text(encoding="utf-8"), row), encoding="utf-8")


if __name__ == "__main__":
    main()
