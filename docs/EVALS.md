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

`evals/datasets/alternatives_15.jsonl` — `{id, target_mpn, known_alternatives[], must_not_suggest[], note}`.
Runner: `uv run python evals/run_alternatives_eval.py --label "..."` (code-only compare + rank over every stored
spec of the same category; finding candidates via distributor search is not measured yet). Small pools make
"top 3" automatic, so results also show cases with more than 3 candidates and "ranked 1st".
Who checked each row is in its `checked_by` field: all 15 are "Claude" (known alternatives and must-not parts
chosen from datasheet facts: package, pins, voltage, pin-compatibility claims). Nitesh will verify 5 targets
and set those rows to "Nitesh". The runner reports how many rows each has checked.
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

- LangSmith datasets + experiments (compare before/after): `evals/langsmith_search.py` → dataset `supplier-discovery/search_30`, experiments `search_30-<label>`
- `pytest` for clients (recorded responses), parsers, ranking, `compare_specs`
- GitHub Actions: run unit tests on every push; evals on demand

## Manual spot-checks (price/stock vs distributor page)

| Date | Offer | Our output | Distributor page | Result |
|---|---|---|---|---|
| 2026-12-17 | element14 NE555P (3006909) × 500 | ₹27.39 each, ₹13,695 | Rs.27.390 at 500+, 9,227 in stock (UK), min 1 / mult 1 | ✅ match (checked by Nitesh) |
| 2026-12-17 | Mouser NE555P (595-NE555P) qty 1 | ₹56.37 | ₹56.37; stock 60,296 vs 60,300 from a ~6 h old cached response | ✅ price match; stock drift within cache TTL |

### Spot-check 2 — 20 offers, 2026-12-21 (list: `evals/results/spot_check_20261221-1535.md`, fetched fresh with no cache at 15:35 UTC; pages checked in Chrome by Claude within ~30 min)

Result: **price 20/20, stock 20/20** (one stock figure needed explaining, see #15). Distributor pages show INR; unit price compared at the break our order quantity falls in.

| # | Offer | Our output (unit price at qty / stock) | Distributor page | Result |
|---|---|---|---|---|
| 1 | Mouser STM32F103C8T6 (511-STM32F103C8T6) × 100 | ₹442.35 @100+ / 0 | ₹442.35 @100; stock 0 (backorder, 40 wk) | ✅ |
| 2 | Digi-Key STM32F103C8T6 (497-6063-ND) × 100 | ₹504.8102 @100+ / 8,516 | ₹504.81020 @100; 8,516 | ✅ |
| 3 | element14 STM32F103C8T6 (1447637) × 100 | ₹440.82 @100+ / 89,645 | Rs.440.820 @100+; 89,645 | ✅ |
| 4 | Mouser NE555P (595-NE555P) × 500 | ₹27.23 @500+ / 59,338 | ₹27.23 @500; 59,338 | ✅ |
| 5 | Digi-Key NE555P (296-NE555P-ND) × 500 | ₹26.70752 @500+ / 41,737 | ₹26.70752 @500; 41,737 | ✅ |
| 6 | element14 NE555P (3006909) × 500 | ₹27.39 @500+ / 9,181 | Rs.27.390 @500+; 9,181 | ✅ |
| 7 | Mouser LM358DR (595-LM358DR) × 250 | ₹15.29 @250+ / 15,428 | ₹15.29 @250 (cut tape); 15,428 | ✅ |
| 8 | Digi-Key LM358DR (296-LM358DRCT-ND) × 250 | ₹11.37312 @250+ / 21,954 | ₹11.37312 @250; 21,954 | ✅ |
| 9 | element14 LM358DR (3117070) × 250 | ₹11.94 @100+ / 3,310 | Rs.11.940 @100+ (next break 500+); 3,310; min 5 / mult 5 | ✅ |
| 10 | Mouser ATMEGA328P-AU (556-ATMEGA328P-AU) × 50 | ₹233.12 @25+ / 11,058 | ₹233.12 @25; 11,058 | ✅ |
| 11 | Digi-Key ATMEGA328P-AU (ATMEGA328P-AU-ND) × 50 | ₹228.2856 @25+ / 25,917 | ₹228.28560 @25; 25,917 | ✅ |
| 12 | element14 ATMEGA328P-AU (2695348) × 50 | ₹211.09 @25+ / 1,243 | Rs.211.090 @25+; 1,243 (US stock) | ✅ |
| 13 | Mouser LM1117IMPX-3.3/NOPB (926-LM1117IMPX33NOPB) × 200 | ₹85.99 @100+ / 121 | ₹85.99 @100; 121 | ✅ |
| 14 | Digi-Key LM1117IMPX-3.3/NOPB (…CT-ND) × 200 | ₹69.4025 @100+ / 28,911 | ₹69.40250 @100; 28,911 | ✅ |
| 15 | element14 2N7002LT1G (9558624) × 1000 | ₹7.04 @500+ / 568,040 | Rs.7.040 @500+; headline "670,230 In Stock" | ✅ price; stock ✅ after check: the headline adds all packagings, 568,040 (9558624 cut tape/re-reel, our order code) + 102,000 (2440761 full reel) = 670,230 |
| 16 | Mouser 2N7002LT1G (863-2N7002LT1G) × 1000 | ₹6.88 @500+ / 205,954 | ₹6.88 @500; 2,05,954 | ✅ |
| 17 | Digi-Key 2N7002LT1G (2N7002LT1GOSCT-ND) × 1000 | ₹6.7157 @500+ / 1,712,610 | ₹6.71570 @500; 17,12,610 | ✅ |
| 18 | element14 BSS138 Multicomp Pro (4655271RL) × 500 | ₹5.60 @500+ / 30,127 | Rs.5.600 @500+; 30,127 (link opens order code 4655271, same price table) | ✅ |
| 19 | Mouser BSS138 onsemi (512-BSS138) × 500 | ₹8.89 @500+ / 475,294 | ₹8.89 @500; 4,75,294 | ✅ |
| 20 | Digi-Key BSS138 Anbon (4530-BSS138CT-ND) × 500 | ₹3.33634 @500+ / 7,993 | ₹3.33634 @500; 7,993 | ✅ |

Found on the way (added to `terms.py`, cited): element14 "Delivery in 3-5 Business Days (SG stock)" (/dp/3129604) and "5-7 Business Days (US stock)" (/dp/2695348).

### Manual spot-check by Nitesh (2026-12-21)

| # | Distributor | Part (order code) | Qty | Price / total (page vs ours) | Stock | Lead / delivery | Result | Checked by |
|---|---|---|---|---|---|---|---|---|
| 1 | Mouser | STM32F103C8T6 (511-STM32F103C8T6) | 100 | ₹44,235.00 page = ₹44,235.00 ours ✅ | 0 ✅ | lead 40 wk = 280 d ✅ | ✅ Match (correctly ineligible: misses deadline) | Nitesh, 2026-12-21 |
| 2 | Digi-Key | STM32F103C8T6 (497-6063-ND) | 100 | public digikey.in ₹504.8102 each (₹50,481.02) = ours ✅ | 8,490 today (8,516 at run) ✅ | lead 40 wk ✅ | ✅ Match. First check (₹535.0954) was logged in to my account (different price list) | Nitesh, 2026-12-22 |
| 3 | element14 | STM32F103C8T6 (1447637) | 100 | ₹440.82 each = ours (₹44,082.00) ✅ | 89,645 ✅ | 4–6 business days, UK stock ✅ | ✅ Match | Nitesh, 2026-12-21 |
| 4 | Digi-Key | LM358DR (296-LM358DRCT-ND) | 250 | US page $0.12156 each; ours ₹11.37312 (India INR list) | 21,954 ✅ | — | ⚠️ Not an INR comparison (checked on US site); price not verified | Nitesh, 2026-12-21 |
| 5 | Digi-Key | LM1117IMPX-3.3/NOPB (…CT-ND) | 200 | public digikey.in ₹69.4025 each (₹13,880.50) = ours ✅ | 26,806 today (28,911 at run) ✅ | — | ✅ Match. First check (₹88.9471) was logged in to my account | Nitesh, 2026-12-22 |

4 of 5 verified by me match the public INR price lists (row 4 was on the US site, so not counted). Stock matched in all 5. Lesson: always compare against public, logged-out prices.

**Follow-up by Claude (2026-12-21; resolved 2026-12-22 by Nitesh's logged-out re-check above).**
- The code does not convert Digi-Key USD prices. It requests `X-DIGIKEY-Locale-Site: IN` and `-Currency: INR`; the API answers `SearchLocaleUsed: IN/INR`, and INR gets FX rate 1. The digikey.in INR list is used as-is.
- Live API on 2026-12-21: 497-6063-ND @100 = ₹504.8102 (IN/INR list) and $5.7193 (US/USD list). ₹535.0954 (row 2) = $5.71928 × 93.56, i.e. the USD list converted at ~93.56, not the digikey.in list (this part's INR/USD ratio is 88.26). LM1117IMPX-3.3/NOPBCT-ND: ₹69.4025 @100 (IN/INR) and $0.7418 (USD); ₹88.9471 (first check of row 5) matched neither public list.
- digikey.in re-opened in Chrome at ~16:05 UTC (India flag, "All prices are in INR", not logged in): 497-6063-ND @100 ₹504.81020; LM1117IMPX-3.3/NOPBCT-ND @100 ₹69.40250. Both equal our output.
- Resolved: both first-check prices came from Nitesh's logged-in Digi-Key account, which shows its own price list. Public logged-out digikey.in prices equal our output.
- Hardening from this check: Digi-Key responses whose `SearchLocaleUsed` is missing or not IN/INR are now rejected (the API silently answers in USD when asked for INR on site US); previously a missing locale was assumed to be INR. Regression tests in `tests/test_digikey.py`. Re-run after the change: eval 30/30, 0 invented; fresh list `evals/results/spot_check_20261221-1612.md` gives the same Digi-Key prices as `spot_check_20261221-1535.md`.


## Datasheet spec extraction (P5) — checked by Claude, 2026-12-22

Lists: `evals/results/specs_20261222_2058.md` (all parts) and `specs_20261222_2106.md` (MCP2551, AD8226, ADuM1201
re-run after fixes). Each kept value was compared with the stored page text it cites.
Code checks before this: the quote is in the cited chunk (one table row for table chunks), the number is printed in the
quote, the unit converts, then an LLM meaning check can only remove values.

| Part | Category | Kept | Correct | Not found / refused | Note |
|---|---|---|---|---|---|
| 1N4148W-7-F | diode | 8 | 8 | 1 | |
| TLV1117-33IDCYR | ldo | 7 | 7 | 3 | VOUT 3.3 V and dropout not found |
| MCP2551-I/SN | can_transceiver | 7 | 7 | 2 | |
| AD8226ARZ | instrumentation_amp | 9 | 9 | 2 | offset refused as ambiguous (ARZ/BRZ columns) |
| ADUM1201ARZ | digital_isolator | 2 | 2 | 7 | channels, data rate, isolation refused (unit V vs Vrms) |
| TPS7A4700RGWR | ldo | 5 | 4 | 5 | 0.5 A is a p.15 design example (rated 1 A); stored row is from the run before the stricter meaning check, re-run blocked by Groq 429 |
| STM32F103C8T6 | mcu | 6 | 6 | 4 | |
| GD32F103C8T6 | mcu | 9 | 9 | 1 | before the variant check: flash 256 KB / RAM 48 KB / LQFP144 from other variants' rows |
| **Total** | | **53** | **52** | 25 of 78 | coverage 68%; 1 known wrong value |

Lessons: a number being printed is not enough — family datasheets list many variants (now flagged unless the cited
row names the part), and example/operating-point lines look like limits (now refused by the meaning check).
Variant-specific values flagged "not tied to this part number" are unproven: P6 must not use them for "drop-in".

### Spec extraction, batch 2 — MAX232CPE, TPS7A47 re-run, 9 STM32F1/GD32F1 (checked by Claude, 2026-12-22)

Lists: `specs_20261222_2229.md`, `specs_20261222_2232.md` (Groq at its daily limit: Gemini 3.5 Flash-Lite did most calls).
88 kept, 85 correct. Wrong: TPS7A47 iout 0.5 A again (p.15 design example; the meaning check missed it this time),
TPS7A47 vout 1.4 V (bottom of the adjustable range; flagged), STM32F103T8U6 flash 32 KB (is 64 KB; flagged).
Fix: code now refuses any number from a "design requirements/parameters" chunk; TPS7A47 re-run keeps 5, all correct
(rated 1 A on p.1 is not found: a gap, not an error).

**Stored now (`part_specs`, 19 parts): 134 values kept, 133 correct; the one wrong value (T8 flash) is flagged
"not tied to this part number", so P6 cannot use it. Coverage 134/178 = 75%.**

2026-12-23: part-number decoding (`scripts/decode_part_numbers.py`) proved pin count, flash, package and temperature for
the 8 STM32 parts from each datasheet's ordering-information scheme; the wrong T8U6 flash value (32 KB) is replaced by
64 KB (decoded, p.108). Decoded values checked by hand against the scheme: 40/40.

### Spec extraction, batch 3 — 13 alternatives-eval parts (checked by Claude, 2026-12-23)

**Checked by: Claude** (all 92 first-pass values plus the re-run values; not yet checked by Nitesh).

List: `specs_20261223_2201.md` (+ re-runs `_2209`, `_2217`–`_2224`). First pass: 92 kept, 87 correct. Wrong and not
flagged, removed by hand (reason stored in `rejected`): AZ1117 iout 1.35 A (current limit, rated 1 A), INA128 vs_max
30 V (row misread; 36 V), MAX232DR cap 0.1 µF (sentence about another device; 1 µF). Wrong but flagged "not tied to
this part number" (unusable by compare): TJA1050 temp max 150 °C (storage), INA128UA offset 50 µV (other grade).
Checker fixes from this batch: number words ("Two drivers") and squashed ranges ("3Vto36V") are read; rows naming a
fixed-voltage version ("TLV1117C/I-33", "LM1117-3.3") tie to the orderable number when only letters are added; those
rows are now retrieved for extraction. TLV1117-33/-50 and LM1117-3.3 output voltages then found (p.7 / p.5, correct).

2026-12-23: SRAM for the 11 STM32/GD32 parts read in code from the device tables (ST p.10/11 column per pin group
and flash; GD32 p.9 suffix column). **Checked by: Claude** against the printed tables: 11/11.

2026-12-23: cited explanations (P6 step 4c), 6 pairs, 23 points kept by code. **Checked by: Claude** against the full
cited chunks: citation support 22/23 (96%), 1 weak (true, but cited from a truth-table row). Code refused 2 true points
(unit only in a column header; "kbit/s" spelling, now accepted). Review list `evals/results/explain_20261223-230537.md`.

2026-12-24: explanation checks tightened after the live graph run showed two false "both" points whose numbers were
printed on the cited page but belonged to another part grade: numbers must now equal each named part's proven spec
values, and both-parts claims must cite both datasheets. Re-run on 7 pairs: 24 kept, **checked by Claude** 24/24
supported; review list `evals/results/explain_20261224-210309.md`. Hand checks for Nitesh are queued in
`docs/MANUAL_QUEUE.md`.

## Results table (fill in)

| Date | Change | Part match | Invented values | Alt in top 3 | Notes |
|---|---|---|---|---|---|
| 2026-12-17 | P4 first run | 100.0% (30/30) | 0 | — | p50 1.8s, p95 3.5s; Tier 1 100.0%; report `evals/results/search_30_20261217-1418.md`. Hid a bug: n01 "TI" did not match "Texas Instruments" -> 0 eligible offers; metric only checked MPN identity |
| 2026-12-17 | P4 + manufacturer aliases, usable-offer metric | 100.0% (30/30) | 0 | — | usable offer 100.0% (23/23); p50 0.3s, p95 1.2s (warm cache; cold = first run); Tier 1 100.0%; report `evals/results/search_30_20261217-1419.md` |
| 2026-12-17 | terms: GST labels + delivery time in deadline check; element14 /dp/ links | 100.0% (30/30) | 0 | — | usable offer 100.0% (23/23); p50 0.3s, p95 1.1s (warm cache); Tier 1 100.0%; report `evals/results/search_30_20261217-1437.md` |
| 2026-12-21 | P4 close-out: SG/US delivery, not-before date, shared eval runtime | 100.0% (30/30) | 0 | — | usable offer 100.0% (23/23); p50 1.5s, p95 2.9s; Tier 1 100.0%; report `evals/results/search_30_20261221-1543.md` |
| 2026-12-21 | Digi-Key: reject non-IN/INR responses (no currency guess) | 100.0% (30/30) | 0 | — | usable offer 100.0% (23/23); p50 0.4s, p95 1.7s; Tier 1 100.0%; report `evals/results/search_30_20261221-1611.md` |
| 2026-12-23 | P6 first run: compare_specs + part-number decoding, 32-part pool | — | 0 wrong compatible | 15/15 | alternatives eval; ranked 1st 13/15; cases with > 3 candidates: top 3 9/9, 1st 8/9; report `evals/results/alternatives_20261223-2226.md` |
| 2026-12-23 | rank: proven downgrade below no proven downgrade | — | 0 wrong compatible | 15/15 | alternatives eval; ranked 1st 14/15; cases with > 3 candidates: top 3 9/9, 1st 9/9; report `evals/results/alternatives_20261223-2232.md` |
| 2026-12-23 | SRAM proven from device tables (STM32/GD32) | — | 0 wrong compatible | 15/15 | alternatives eval; ranked 1st 14/15; cases with > 3 candidates: top 3 9/9, 1st 9/9; report `evals/results/alternatives_20261223-223549.md` |
| 2026-12-23 | family-wide values shared across identical PDFs; 4 new STM32F103 candidates in pool | — | 0 wrong compatible | 15/15 | alternatives eval; ranked 1st 12/15; cases with > 3 candidates: top 3 9/9, 1st 7/9; report `evals/results/alternatives_20261223-225646.md` |
| 2026-12-23 | pool +4 STM32F103 parts from discovery; a01/a02 known lists extended | — | 0 wrong compatible | 15/15 | alternatives eval; ranked 1st 14/15; cases with > 3 candidates: top 3 9/9, 1st 9/9; report `evals/results/alternatives_20261223-225857.md` |
| 2026-12-23 | P6 cited explanations (6 pairs) | — | 0 (numbers checked in cited text) | — | citation support 22/23 = 96% (target ≥ 90%), Claude hand check; 2 true points refused; LLM $0.022; report `evals/results/explain_20261223-230537.md` |
| 2026-12-24 | explanations: numbers vs each part's proven values; both-parts claims cite both | — | 0 | — | citation support 24/24 (Claude hand check); 2 false 'both' claims from the live run now refused; report `evals/results/explain_20261224-210309.md` |
