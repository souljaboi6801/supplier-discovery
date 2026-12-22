"""Search eval as a LangSmith experiment (docs/EVALS.md, dataset 1, "Tooling").

    uv run python evals/langsmith_search.py --label "what changed" [--only c01,c02]

1. Syncs evals/datasets/search_30.jsonl to the LangSmith dataset DATASET_NAME (one example per case,
   matched by case id; changed cases are updated, removed ones deleted; LangSmith versions the dataset).
2. Runs every example through the real graph with the SAME scoring as run_search_eval.py
   (EvalRuntime.run_case), one case at a time, as an experiment named "search_30-<label>".
3. Each case gets feedback scores, so experiments can be compared side by side in LangSmith:
   part_match, usable_offer (buyable cases only), no_invented_values, no_guardrail_violations,
   tier1_share, latency_s, llm_usd.

The JSONL file stays the source of truth; this script never edits it or docs/EVALS.md.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from typing import Any

from langsmith import Client
from langsmith.schemas import Example, Run
from run_search_eval import (  # evals/ is on sys.path when run as a script
    EvalRuntime,
    load_cases,
)

DATASET_NAME = "supplier-discovery/search_30"
INPUT_KEYS = ("id", "category", "mpn", "qty", "deadline", "query")
OUTPUT_KEYS = ("expected_mpn", "expected_qty", "expect_suggestion", "allow_not_found")


def split_case(case: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    inputs = {k: case[k] for k in INPUT_KEYS if k in case}
    outputs = {k: case[k] for k in OUTPUT_KEYS if k in case}
    return inputs, outputs


def sync_dataset(client: Client, cases: list[dict[str, Any]], prune: bool) -> str:
    """Make the LangSmith dataset match the cases. Returns the dataset id."""
    if client.has_dataset(dataset_name=DATASET_NAME):
        ds = client.read_dataset(dataset_name=DATASET_NAME)
    else:
        ds = client.create_dataset(
            DATASET_NAME, description="Supplier search eval: 30 parts (common, rare, obsolete, typo, natural language)"
        )
    existing = {ex.metadata.get("case_id"): ex for ex in client.list_examples(dataset_id=ds.id) if ex.metadata}
    new, changed = [], 0
    for case in cases:
        inputs, outputs = split_case(case)
        meta = {"case_id": case["id"], "category": case["category"], "notes": case.get("notes", "")}
        ex = existing.pop(case["id"], None)
        if ex is None:
            new.append({"inputs": inputs, "outputs": outputs, "metadata": meta})
        elif ex.inputs != inputs or (ex.outputs or {}) != outputs:
            client.update_example(ex.id, inputs=inputs, outputs=outputs, metadata=meta)
            changed += 1
    if new:
        client.create_examples(dataset_id=ds.id, examples=new)
    removed = 0
    if prune and existing:  # only on a full run: a partial run must not delete the other cases
        client.delete_examples([ex.id for ex in existing.values()])
        removed = len(existing)
    print(f"Dataset {DATASET_NAME}: {len(new)} added, {changed} updated, {removed} removed")
    return str(ds.id)


# ---------------------------------------------------------------- evaluators (read the scored row)


def _row(run: Run) -> dict[str, Any]:
    return run.outputs or {}


def part_match(run: Run, example: Example) -> dict:
    return {"key": "part_match", "score": int(bool(_row(run).get("pass")))}


def usable_offer(run: Run, example: Example) -> dict:
    row = _row(run)
    if not row.get("usable_expected"):
        return {"key": "usable_offer", "score": None, "comment": "not a buyable case (obsolete/typo)"}
    return {"key": "usable_offer", "score": int(bool(row.get("usable")))}


def no_invented_values(run: Run, example: Example) -> dict:
    invented = _row(run).get("invented") or []
    return {"key": "no_invented_values", "score": int(not invented), "comment": "; ".join(invented)[:500] or None}


def no_guardrail_violations(run: Run, example: Example) -> dict:
    v = _row(run).get("guardrail_violations") or []
    return {"key": "no_guardrail_violations", "score": int(not v), "comment": "; ".join(map(str, v))[:500] or None}


def tier1_share(run: Run, example: Example) -> dict:
    row = _row(run)
    n = row.get("n_offers") or 0
    return {"key": "tier1_share", "score": (row.get("tier1_offers", 0) / n) if n else None}


def latency_s(run: Run, example: Example) -> dict:
    return {"key": "latency_s", "score": _row(run).get("latency_s")}


def llm_usd(run: Run, example: Example) -> dict:
    return {"key": "llm_usd", "score": _row(run).get("llm_usd")}


EVALUATORS = [part_match, usable_offer, no_invented_values, no_guardrail_violations, tier1_share, latency_s, llm_usd]


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", default="run")
    ap.add_argument("--only", help="comma-separated case ids (dataset is synced but not pruned)")
    args = ap.parse_args()

    rt = EvalRuntime()  # also copies the LangSmith settings from .env into os.environ
    client = Client()
    all_cases = load_cases()
    sync_dataset(client, all_cases, prune=not args.only)
    cases_by_id = {c["id"]: c for c in all_cases}
    wanted = set(args.only.split(",")) if args.only else None

    examples = [
        ex for ex in client.list_examples(dataset_name=DATASET_NAME)
        if ex.metadata and ex.metadata.get("case_id") in cases_by_id
        and (wanted is None or ex.metadata["case_id"] in wanted)
    ]

    async def target(inputs: dict[str, Any]) -> dict[str, Any]:
        row = await rt.run_case(cases_by_id[inputs["id"]])
        print(f"{'PASS' if row['pass'] else 'FAIL'} {row['id']:<4} top={row['top_mpn']} ({row['top_supplier']}) "
              f"invented={len(row['invented'])} {row['latency_s']:.1f}s", flush=True)
        return row

    try:
        results = await client.aevaluate(
            target,
            data=examples,
            evaluators=EVALUATORS,
            experiment_prefix=f"search_30-{args.label}",
            description=args.label,
            metadata={"label": args.label, "cases": len(examples)},
            max_concurrency=1,  # one at a time: cost/cache counters are before/after differences
        )
    finally:
        await rt.aclose()
    print(f"\nExperiment: {results.experiment_name} ({len(examples)} cases). Compare runs in LangSmith > Datasets > {DATASET_NAME}.")


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)
    else:
        asyncio.run(main())
