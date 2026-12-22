"""Search eval (docs/EVALS.md, dataset 1).

    uv run python evals/run_search_eval.py [--label "what changed"]

Runs every case through the real graph (real APIs, cache, Groq for natural-language cases),
then scores it. "Invented values" is checked against the RAW provider responses, independently
of the parsers that produced the records.
Writes evals/results/search_30_<timestamp>.{json,md} and appends a row to docs/EVALS.md.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import statistics
import sys
import time
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from supplier_agent.config import PROJECT_ROOT, get_settings
from supplier_agent.db import SupabaseApiCache
from supplier_agent.fx import FxRates
from supplier_agent.graph import build_graph
from supplier_agent.llm import LLMGateway
from supplier_agent.models import ItemResult, RequestItem, SearchRequest
from supplier_agent.pricing import money, order_quantity, unit_price_at
from supplier_agent.sources.common import normalise_mpn
from supplier_agent.sources.digikey import DigiKeyClient
from supplier_agent.sources.element14 import Element14Client
from supplier_agent.sources.mouser import MouserClient

DATASET = PROJECT_ROOT / "evals" / "datasets" / "search_30.jsonl"
RESULTS = PROJECT_ROOT / "evals" / "results"


class RecordingCache:
    """Wraps the real cache; remembers each raw provider response by (provider, query)."""

    def __init__(self, inner: SupabaseApiCache) -> None:
        self.inner = inner
        self.raw: dict[tuple[str, str], Any] = {}
        self.hits = 0
        self.misses = 0

    def _remember(self, key: str, response: Any) -> None:
        provider, query = key.split(":")[0], key.rsplit(":", 1)[-1]
        self.raw[(provider, query)] = response

    async def get(self, key: str):
        hit = await self.inner.get(key)
        if hit is not None:
            self.hits += 1
            self._remember(key, hit.response)
        else:
            self.misses += 1
        return hit

    async def set(self, key, provider, response, ttl, fetched_at=None):
        self._remember(key, response)
        await self.inner.set(key, provider, response, ttl, fetched_at)


# ---------------------------------------------------------------- number tracing


def numbers_in(raw: Any) -> set[Decimal]:
    """Every number in a raw JSON response: numeric values and numbers inside strings."""
    found: set[Decimal] = set()

    def add(text: str) -> None:
        try:
            found.add(Decimal(text).normalize())
        except InvalidOperation:
            pass

    def walk(x: Any) -> None:
        if isinstance(x, bool) or x is None:
            return
        if isinstance(x, int | float):
            add(str(x))
        elif isinstance(x, str):
            for m in re.finditer(r"\d[\d,]*(?:\.\d+)?", x):
                add(m.group().replace(",", ""))
        elif isinstance(x, dict):
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)

    walk(raw)
    return found


def untraced_values(results: list[ItemResult], raw_by_provider: dict[str, Any], fx: dict[str, Decimal]) -> list[str]:
    problems = []
    for res in results:
        for o in res.offers:
            r = o.record
            nums = numbers_in(raw_by_provider.get(r.source_name))
            label = f"{r.source_name}:{r.supplier_part_number}"

            def check(name: str, value: Any, alt: Decimal | None = None, nums=nums, label=label) -> None:
                if value is None:
                    return
                d = Decimal(str(value)).normalize()
                if d not in nums and (alt is None or alt.normalize() not in nums):
                    problems.append(f"{label} {name}={value} not in raw response")

            for b in r.price_breaks:
                check("break_qty", b.qty)
                check("unit_price", b.unit_price)
            check("stock", r.stock_qty)
            check("moq", r.moq)
            check("order_multiple", r.order_multiple)
            if r.lead_time_days is not None:
                check("lead_time_days", r.lead_time_days, alt=Decimal(r.lead_time_days) / 7)  # Digi-Key gives weeks
            # computed values must recompute from traced inputs
            if r.total_inr_at_qty is not None:
                q = order_quantity(o.requested_qty, r.moq, r.order_multiple, r.price_breaks)
                brk = unit_price_at(r.price_breaks, q)
                rate = fx.get(brk.currency.upper()) if brk else None
                if brk is None or rate is None or money(brk.unit_price * q * rate) != r.total_inr_at_qty:
                    problems.append(f"{label} total {r.total_inr_at_qty} does not recompute")
    return problems


# ---------------------------------------------------------------- scoring


def score(case: dict[str, Any], out: dict[str, Any]) -> dict[str, Any]:
    results: list[ItemResult] = out.get("results") or []
    offers = [o for r in results for o in r.offers]
    eligible = [o for o in offers if o.eligible]
    top = eligible[0] if eligible else (offers[0] if offers else None)
    expected = case.get("expected_mpn")
    row: dict[str, Any] = {
        "n_offers": len(offers),
        "n_eligible": len(eligible),
        "top_mpn": top.record.mpn if top else None,
        "top_supplier": top.record.supplier_name if top else None,
        "top_eligible": bool(top and top.eligible),
        "top_total_inr": str(top.record.total_inr_at_qty) if top and top.record.total_inr_at_qty else None,
        "tier1_offers": sum(o.record.source_tier == 1 for o in offers),
        "found_any": bool(offers),
    }
    if expected is None:  # typo: must not confidently offer a different part
        row["pass"] = not eligible
        want = normalise_mpn(case["expect_suggestion"])
        row["suggestion_found"] = any(normalise_mpn(o.record.mpn) == want for o in offers)
    elif not offers and case.get("allow_not_found"):
        row["pass"] = True
        row["note"] = "not listed by any distributor (allowed for obsolete parts)"
    else:
        row["pass"] = bool(top) and normalise_mpn(top.record.mpn) == normalise_mpn(expected)
    # stricter: for parts that should be buyable, the top offer must also be ELIGIBLE
    row["usable_expected"] = case["category"] in ("common", "rare", "natural_language")
    row["usable"] = row["usable_expected"] and bool(top and top.eligible) and row["pass"]
    if "expected_qty" in case:
        got_qty = results[0].item.qty if results else None
        row["parsed_qty"] = got_qty
        row["pass"] = row["pass"] and got_qty == case["expected_qty"] and len(results) == 1
    return row


def pct(n: int, d: int) -> str:
    return f"{100 * n / d:.1f}%" if d else "n/a"


def load_cases(only: str | None = None) -> list[dict[str, Any]]:
    cases = [json.loads(line) for line in DATASET.read_text(encoding="utf-8").splitlines() if line.strip()]
    if only:
        wanted = set(only.split(","))
        cases = [c for c in cases if c["id"] in wanted]
    return cases


class EvalRuntime:
    """The real graph plus what scoring needs: the recording cache and the LLM budget counters.
    Shared by this runner and evals/langsmith_search.py so both score cases the same way."""

    def __init__(self) -> None:
        get_settings().apply_langsmith_env()
        self.cache = RecordingCache(SupabaseApiCache())
        self.providers = {
            "mouser": MouserClient.from_settings(self.cache),
            "digikey": DigiKeyClient.from_settings(self.cache),
            "element14": Element14Client.from_settings(self.cache),
        }
        self.fx = FxRates(self.cache.inner)
        self.llm = LLMGateway()
        self.graph = build_graph(self.providers, self.fx, llm=self.llm, human_review=False)

    async def aclose(self) -> None:
        for p in self.providers.values():
            await p.aclose()
        await self.fx.aclose()

    async def run_case(self, case: dict[str, Any]) -> dict[str, Any]:
        """Run one dataset case through the graph and score it. Run cases one at a time:
        cost and cache-hit counts are measured as before/after differences."""
        if "query" in case:
            graph_input: dict[str, Any] = {"query": case["query"]}
        else:
            deadline = date.fromisoformat(case["deadline"]) if case.get("deadline") else None
            graph_input = {
                "request": SearchRequest(items=[RequestItem(mpn=case["mpn"], qty=case["qty"])], deadline=deadline)
            }
        llm, cache = self.llm, self.cache
        usd0, tin0, tout0, hits0 = llm.budget.spent_usd, llm.budget.input_tokens, llm.budget.output_tokens, cache.hits
        t0 = time.perf_counter()
        config = {"run_name": f"eval-{case['id']}", "tags": ["eval", "search_30"], "metadata": {"case": case["id"]}}
        out = await self.graph.ainvoke(graph_input, config)
        latency = time.perf_counter() - t0

        row: dict[str, Any] = {"id": case["id"], "category": case["category"],
                               "input": case.get("query") or case["mpn"], "expected_mpn": case.get("expected_mpn")}
        row.update(score(case, out))
        mpns = [normalise_mpn(r.item.mpn) for r in out.get("results") or []]
        raw = {p: cache.raw.get((p, m)) for p in self.providers for m in mpns if (p, m) in cache.raw}
        row["invented"] = untraced_values(out.get("results") or [], raw, out.get("fx_rates") or {})
        row["guardrail_violations"] = out.get("violations") or []
        row["errors"] = [e for r in out.get("results") or [] for e in r.errors]
        row["notes"] = out.get("parse_notes") or []
        row["latency_s"] = round(latency, 2)
        row["cache_hits"] = cache.hits - hits0
        row["llm_usd"] = round(llm.budget.spent_usd - usd0, 6)
        row["llm_tokens"] = (llm.budget.input_tokens - tin0) + (llm.budget.output_tokens - tout0)
        return row


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--label", default="first run")
    ap.add_argument("--only", help="comma-separated case ids")
    args = ap.parse_args()

    cases = load_cases(args.only)
    rt = EvalRuntime()
    rows = []
    try:
        for case in cases:
            row = await rt.run_case(case)
            rows.append(row)
            mark = "PASS" if row["pass"] else "FAIL"
            print(f"{mark} {case['id']:<4} {row['input'][:40]:<40} top={row['top_mpn']} "
                  f"({row['top_supplier']}) offers={row['n_offers']} invented={len(row['invented'])} "
                  f"{row['latency_s']:.1f}s", flush=True)
    finally:
        await rt.aclose()

    write_report(rows, args.label, record=not args.only)


RESULTS_HEADING = "## Results table (fill in)"


def insert_result_row(text: str, row: str) -> str:
    """Put the row right after the last row of the results table, wherever that table sits in the file
    (sections added below it, e.g. manual spot-checks, stay where they are)."""
    lines = text.split("\n")
    start = lines.index(RESULTS_HEADING)  # ValueError if the heading was renamed: fail loudly
    i = start + 1
    while i < len(lines) and not lines[i].startswith("|"):
        i += 1
    while i < len(lines) and lines[i].startswith("|"):
        i += 1
    return "\n".join(lines[:i] + [row] + lines[i:])


def write_report(rows: list[dict[str, Any]], label: str, record: bool = True) -> None:
    n = len(rows)
    passed = sum(r["pass"] for r in rows)
    invented = sum(len(r["invented"]) for r in rows)
    violations = sum(len(r["guardrail_violations"]) for r in rows)
    offers = sum(r["n_offers"] for r in rows)
    tier1 = sum(r["tier1_offers"] for r in rows)
    lat = sorted(r["latency_s"] for r in rows)
    p95 = lat[min(len(lat) - 1, round(0.95 * (len(lat) - 1)))] if lat else 0
    nl = [r for r in rows if r["category"] == "natural_language"]
    typos = [r for r in rows if r["category"] == "typo"]
    buyable = [r for r in rows if r["usable_expected"]]
    usable = sum(r["usable"] for r in buyable)
    cats: dict[str, list] = {}
    for r in rows:
        cats.setdefault(r["category"], []).append(r)

    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M")
    summary = {
        "date": datetime.now(UTC).date().isoformat(), "label": label, "cases": n,
        "part_match": pct(passed, n), "passed": passed,
        "usable_offer": pct(usable, len(buyable)), "usable": usable, "buyable_cases": len(buyable),
        "invented_values": invented, "guardrail_violations": violations,
        "tier1_share": pct(tier1, offers), "offers": offers,
        "latency_p50_s": statistics.median(lat) if lat else 0, "latency_p95_s": p95,
        "cache_hit_requests": sum(r["cache_hits"] > 0 for r in rows),
        "llm_usd_per_nl_request": round(sum(r["llm_usd"] for r in nl) / len(nl), 6) if nl else 0,
        "llm_tokens_per_nl_request": round(sum(r["llm_tokens"] for r in nl) / len(nl)) if nl else 0,
        "typo_suggestion_recall": pct(sum(r.get("suggestion_found", False) for r in typos), len(typos)),
        "by_category": {c: f"{sum(x['pass'] for x in v)}/{len(v)}" for c, v in cats.items()},
    }
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / f"search_30_{stamp}.json").write_text(
        json.dumps({"summary": summary, "rows": rows}, indent=1, default=str), encoding="utf-8"
    )

    lines = [
        f"# Search eval — {summary['date']} ({label})", "",
        "| Metric | Result | Target |", "|---|---|---|",
        f"| Part-match accuracy | **{summary['part_match']}** ({passed}/{n}) | ≥ 90% |",
        (
            f"| Usable offer (top offer eligible; common, rare, NL cases) | **{summary['usable_offer']}** "
            f"({usable}/{len(buyable)}) | record |"
        ),
        f"| Invented values (traced to raw API responses) | **{invented}** | 0 |",
        f"| Output-guardrail violations | {violations} | 0 |",
        f"| Tier 1 share | {summary['tier1_share']} of {offers} offers | ≥ 90% |",
        f"| Latency p50 / p95 | {summary['latency_p50_s']:.2f} s / {p95:.2f} s | record |",
        (
            f"| LLM cost per natural-language request | ${summary['llm_usd_per_nl_request']:.6f} "
            f"({summary['llm_tokens_per_nl_request']} tokens) | record |"
        ),
        f"| Typo cases: correct part among suggestions | {summary['typo_suggestion_recall']} | record |",
        "", "By category: " + ", ".join(f"{c} {v}" for c, v in summary["by_category"].items()),
        f"Requests with cache hits: {summary['cache_hit_requests']}/{n} (cold calls are slower).", "",
        "| Case | Category | Input | Expected | Top offer | Eligible offers | Pass | Notes |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        note = "; ".join(filter(None, [r.get("note"), *r["errors"], *r["notes"],
                                       *(f"INVENTED {x}" for x in r["invented"])]))[:160]
        top = f"{r['top_mpn']} ({r['top_supplier']}{'' if r['top_eligible'] else ', ineligible'})" if r["top_mpn"] else "—"
        lines.append(f"| {r['id']} | {r['category']} | {r['input'][:50]} | {r['expected_mpn'] or '(no match)'} | "
                     f"{top} | {r['n_eligible']}/{r['n_offers']} | {'✅' if r['pass'] else '❌'} | {note} |")
    (RESULTS / f"search_30_{stamp}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    evals_md = PROJECT_ROOT / "docs" / "EVALS.md"
    if not record:  # partial run: report files only
        print(f"\nPartial run: {passed}/{n} passed, invented {invented}; not added to docs/EVALS.md")
        return
    row = (f"| {summary['date']} | {label} | {summary['part_match']} ({passed}/{n}) | {invented} | — | "
           f"usable offer {summary['usable_offer']} ({usable}/{len(buyable)}); p50 {summary['latency_p50_s']:.1f}s, "
           f"p95 {p95:.1f}s; Tier 1 {summary['tier1_share']}; report `evals/results/search_30_{stamp}.md` |")
    evals_md.write_text(insert_result_row(evals_md.read_text(encoding="utf-8"), row), encoding="utf-8")
    print(f"\nPart match {summary['part_match']} | invented {invented} | violations {violations} | "
          f"p50 {summary['latency_p50_s']:.2f}s p95 {p95:.2f}s | report evals/results/search_30_{stamp}.md")


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)
    else:
        asyncio.run(main())
