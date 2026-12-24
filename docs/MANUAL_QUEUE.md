# Manual check queue (for Nitesh, at the end)

Nitesh does all hand checks after the project is built. Claude adds every manual item here and keeps building.
Mark each line done with the date and "checked by Nitesh"; where a file has a `checked_by` field or column, set it.

| # | Added | What to check | Where | How to mark |
|---|---|---|---|---|
| 1 | 2026-12-23 | Verify 5 alternatives-eval targets (known alternatives, must-not parts) against the datasheets | `evals/datasets/alternatives_15.jsonl` | set `"checked_by": "Nitesh"` on those 5 rows; re-run `evals/run_alternatives_eval.py` (it counts rows per checker) |
| 2 | 2026-12-23 | Spec extraction batch 3: sample the 92 values (page + quote vs PDF) | `docs/EVALS.md` "batch 3"; review list `evals/results/specs_*.md` | add "checked by Nitesh: n/n" to the batch-3 note |
| 3 | 2026-12-23 | SRAM read from device tables, 11 STM32/GD32 parts (ST p.10/11, GD32 p.9) | `docs/EVALS.md` SRAM note | add "checked by Nitesh" |
| 4 | 2026-12-23 | STM32F101/F102: decoded part-number values (flash, pins, package, temperature) vs their own ordering-scheme pages (Claude did not compare these against the pages directly) | `scripts/decode_part_numbers.py --mpn STM32F101C8T6` (dry run) | note result in `docs/EVALS.md` |
| 5 | 2026-12-23 | Cited explanations, run 1: does each cited page support its point? | `evals/results/explain_20261223-230537.md` (fill the "supported?" column) | Claude: 22/23 supported |
| 6 | 2026-12-24 | Cited explanations, run 2 (after the both-parts / proven-value checks) | `evals/results/explain_20261224-210309.md` | Claude: 24/24 supported |
| 7 | 2026-12-24 | Graph alternatives branch, live: run for 200000 STM32F103C8T6 shows C8T7 / C8T7TR / CBT6 as drop-in with cited points; confirm the verdicts and that no offer is pre-selected | `uv run python scripts/search.py --resume 1dcdc36a-5c4a-44ba-8e38-5b6e9474526d` | note in `docs/EVALS.md` |
| 8 | 2026-12-24 | Quote files with a REAL supplier quote (PDF or Excel you received): check every parsed price, qty, MOQ, lead time and currency against the file; note any row it skipped or misread | `uv run python scripts/search.py --bom your_bom.csv --quote your_quote.pdf --no-alternatives` | note result in `docs/EVALS.md` (P7) |
| 9 | 2026-12-24 | SETUP (not a check): get a free Tavily API key (tavily.com) and put it in `.env` as `TAVILY_API_KEY=...`; without it web research stays off | `.env` | run `scripts/search.py "need 60000 STM32F103C8T6 by 2027-03-31" --no-alternatives` and see web offers / research notes |
| 10 | 2026-12-24 | Web research live check: open the product pages it read (DNA Tech India ₹168.74 from JSON-LD = ₹143 + 18% GST; IndiaMART Bafna Devices ₹88; Probots board correctly "not an exact match") and confirm price, seller and that a board is not sold as the chip | URLs in `docs/PLAN.md` P8 note | note result in `docs/EVALS.md` (P8) |
| 11 | 2026-12-24 | MCP in Claude Desktop: add the config from `docs/MCP.md`, restart, ask "Find 500 NE555P by 2027-02-28" and "Is GD32F103C8T6 a drop-in for STM32F103C8T6?"; check the answers match `scripts/search.py` / `compare_parts.py` and that no order links appear | `docs/MCP.md` | note result in `docs/PLAN.md` P9 line |
| 12 | 2026-12-24 | SETUP (accounts): deploy the API on Render (Blueprint from `render.yaml`, paste keys in the dashboard) and the UI on Streamlit Community Cloud (`app/Home.py`, 3 secrets only); set Supabase Auth Site URL | `docs/DEPLOY.md` | `/health` on Render returns ok; put the demo link in `README.md` |
| 13 | 2026-12-24 | Public demo end to end: sign up, search "need 50 NE555P by 2027-02-28", approve, open the order link, download XLSX; also a BOM + the Acme quote PDF; check numbers match the distributor pages | deployed app | note result in `docs/PLAN.md` P10 line |
| 14 | 2026-12-24 | Record the demo GIF (search → review → approve → links), save as `docs/demo.gif` (README already points to it) | deployed or local app | commit the GIF |
| 15 | 2026-12-24 | Look over the UI wording and layout in a browser (tables, alternative labels, approval text); say what to change | local or deployed app | list changes for Claude |
| 16 | 2026-12-24 | Check the first GitHub Actions CI run on main is green | GitHub → Actions | done 2026-12-24, checked by Claude (run 51629679762: success, 49 s) |
