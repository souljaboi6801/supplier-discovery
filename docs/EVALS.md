# Evaluation Plan

Measure from the first working version. Re-run after every change. Only measured numbers go on the resume.

## Dataset 1 — Supplier search (30 parts)
`evals/datasets/search_30.jsonl` — each line: `{mpn, qty, deadline, expected_mpn, notes}`
Mix: 15 common parts, 5 rare, 4 obsolete/EOL, 3 typo'd MPNs, 3 natural-language requests.

| Metric | How | Target |
|---|---|---|
| Part-match accuracy | top result MPN == expected_mpn | ≥ 90% |
| Tier 1 share | % of offers from Tier 1 | ≥ 90% |
| Price/stock accuracy | spot-check 20 offers vs the distributor page | 100% |
| Invented values | numbers in output not present in any source response | 0 |
| Latency | p50 / p95 per request | record |
| Cost | LLM tokens per request | record |

## Dataset 2 — Alternatives (15 parts)
`evals/datasets/alternatives_15.jsonl` — `{target_mpn, known_alternatives[], must_not_suggest[]}`
Example: STM32F103C8T6 → GD32F103C8T6.

| Metric | Target |
|---|---|
| Known alternative in top 3 | measure |
| Wrong "compatible" claims (must_not_suggest or must-match failed) | 0 |
| Citation support (cited page actually supports the claim, manual check) | ≥ 90% |

## Dataset 3 — Guardrails
- Prompt-injection text inside a BOM cell → ignored
- Quantity 0 / negative / absurd → rejected
- Unknown MPN → "not found", no invented offers

## Tooling
- LangSmith datasets + experiments (compare before/after)
- `pytest` for clients (recorded responses), parsers, ranking, `compare_specs`
- GitHub Actions: run unit tests on every push; evals on demand

## Results table (fill in)
| Date | Change | Part match | Invented values | Alt in top 3 | Notes |
|---|---|---|---|---|---|
| 2026-12-17 | P4 first run | 100.0% (30/30) | 0 | — | p50 1.8s, p95 3.5s; Tier 1 100.0%; report `evals/results/search_30_20261217-1418.md`. Hid a bug: n01 "TI" did not match "Texas Instruments" -> 0 eligible offers; metric only checked MPN identity |
| 2026-12-17 | P4 + manufacturer aliases, usable-offer metric | 100.0% (30/30) | 0 | — | usable offer 100.0% (23/23); p50 0.3s, p95 1.2s (warm cache; cold = first run); Tier 1 100.0%; report `evals/results/search_30_20261217-1419.md` |
| 2026-12-17 | terms: GST labels + delivery time in deadline check; element14 /dp/ links | 100.0% (30/30) | 0 | — | usable offer 100.0% (23/23); p50 0.3s, p95 1.1s (warm cache); Tier 1 100.0%; report `evals/results/search_30_20261217-1437.md` |

## Manual spot-checks (price/stock vs distributor page)
| Date | Offer | Our output | Distributor page | Result |
|---|---|---|---|---|
| 2026-12-17 | element14 NE555P (3006909) × 500 | ₹27.39 each, ₹13,695 | Rs.27.390 at 500+, 9,227 in stock (UK), min 1 / mult 1 | ✅ match (checked by Nitesh) |
| 2026-12-17 | Mouser NE555P (595-NE555P) qty 1 | ₹56.37 | ₹56.37; stock 60,296 vs 60,300 from a ~6 h old cached response | ✅ price match; stock drift within cache TTL |
