# Architecture

## Overview
```
Streamlit (UI) ──supabase-py──► Supabase (Auth, Postgres+RLS, Storage, pgvector)
     │                                   ▲
     └──HTTP (JWT)──► FastAPI (thin) ──► LangGraph agent ──► Distributor APIs / Tavily / LLMs
                                         │
                                         └─ writes run_events, results, checkpoints to Supabase
```

## Components
| Component | Role |
|---|---|
| **Supabase Postgres** | All tables, API cache, run progress |
| **pgvector** | Datasheet chunk embeddings; search via RPC `match_datasheet_chunks` |
| **Supabase Storage** | Private buckets: `datasheets`, `uploads` (BOMs/quotes), `exports` |
| **Supabase Auth + RLS** | Each user sees only their own searches |
| **LangGraph checkpointer** | `langgraph-checkpoint-postgres` on Supabase; human-review pause survives restarts |
| **FastAPI** | `POST /search` (202, runs in background), `GET /search/{id}`, `POST /review/{id}`, `GET /health` (later: `POST /datasheets/ingest`). Verifies the Supabase JWT via Supabase Auth; 404 for other users' searches; max 3 running searches per user. Holds all secret keys. Order links (`product_url`) are returned only after approval, and are blanked in `supplier_records` |
| **Streamlit** | Pages: Login, Search, Run & Review, History, Alternatives. Anon key only |
| **LLM gateway** | Model choice, fallback (Groq → Gemini), retries, max_tokens, daily budget cap |

## Guardrails (`guardrails.py`, code only)
- **Input:** strip control characters, cap text at 4,000 chars, flag instruction-like text (it cannot act: the LLM only extracts fields and code checks each against the text), MPN shape check, qty 1–1,000,000, merge duplicate items, drop past deadlines.
- **Output:** every offer's source fields must equal a fetched record for that item, and order qty, price break, FX rate and total must recompute exactly; otherwise the offer is removed and counted in `violations`.

## Distributor terms not in the APIs (`terms.py`)
Tax basis and delivery time come from the distributors' own pages, each entry citing its URL and check date. The output guardrail rejects any offer whose label differs from the table. Re-check the pages every few months.

## BOM upload and order summary (P4b)
- `sources/files.py` reads CSV/.xlsx into `RequestItem`s; the BOM path skips the LLM. Bad rows are skipped and reported with their row number.
- `sources/quotes.py` reads supplier quotes (CSV/.xlsx/PDF table) into Tier 3 `SupplierRecord`s (`source_name="quote"`, file + rows in `notes`), code only; `merge_and_normalise` adds them per item as provider "quote", so ranking, the output guardrail and review treat them like API offers.
- After approval, `order.py` builds one order per distributor: goods subtotal (excl. GST), delivery charge from `terms.py` (only with a cited page; otherwise "delivery charge not verified"), latest arrival, and lines not filled with reasons.
- Export (CSV/XLSX) only for approved runs; text cells starting with `= + - @` are prefixed with `'` so spreadsheets never run them.

## Web research (P8)
- Runs after `output_guardrail`, only for items with fewer than `research_min_offers` (2) eligible offers, and only when a Tavily key is set.
- `sources/tavily.py` (Tier 4) returns URLs, titles and snippets only (cached 7 days, 30 calls/day); never a number source.
- `sources/research.py` subagent: drops Tier 1 hosts, PDFs and datasheet sites; the LLM picks up to 2 pages per round (2 rounds, 4 pages max; round 2 sees round 1's outcomes); stops at the first exact offer; falls back to "authorized hosts first" if the LLM fails.
- `rag/ingest.Fetcher.get_html`: robots.txt (also after redirects), per-host delay, 3 MB cap, HTML only, honest user agent.
- `sources/web_extract.py` (Tier 2): JSON-LD Offer / priceSpecification breaks → microdata → LLM that only quotes page text (code keeps a break only if the quote is on the page and its price, qty and currency symbol are in the quote). Boards/modules named after a chip are "not an exact match". Seller is authorized only on known franchised-distributor domains.
- Web offers join the item as provider "web", are re-ranked and re-checked by the output guardrail; notes go to review.

## Workflow vs agent
Mostly a fixed **workflow** (code decides steps). Two **agentic** parts only:
1. Research subagent (Tier 2/4 fallback) — decides which sites to try.
2. Alternatives RAG agent — decides what to look up in datasheets.

## LangGraph flow
```
input_guardrail
→ parse_request            (structured output: items[mpn, qty], deadline, region)
→ plan_sources
→ fetch (Send API, parallel per item × provider: Mouser, Digi-Key, element14, user files)
→ merge_and_normalise      (dedupe, currency → INR via Frankfurter, price at qty)
→ evaluate_coverage
     ├─ too few → research_subagent (Tier 2, then Tier 4) → merge_and_normalise
     └─ ok
→ check_stock_gap
     ├─ ok → filter_and_rank
     └─ gap → alternatives branch:
          get_target_spec → find_candidates (API parametric + pgvector)
          → check_candidate_stock → compare_specs (code) → explain_with_rag (agent)
          → filter_and_rank
→ output_guardrail         (every number traced to a source)
→ human_review             (interrupt: approve / reject / search more / accept alternative)
→ export                   (CSV/Excel to Storage + order links per distributor)
```

## Ranking (code, not LLM) — `ranking.py`
- **Ineligible** (kept and shown with the reason): not an exact MPN, wrong manufacturer (when the request names one), no price, currency not convertible, not enough stock and lead time unknown, or cannot arrive by the deadline.
- **Arrival** = today (+ lead time if not enough stock) + delivery time to India from `terms.py`. Earliest arrival after the deadline → ineligible; latest after → warning. Delivery time not stated (Mouser, Marketplace) → said, never guessed.
- **Price basis:** every offer carries a GST label from `terms.py` (all three distributors: prices exclude GST; Mouser and Digi-Key also exclude import duty). Totals are always shown with that label.
- **Not a filter:** MOQ / order multiple / first price break raise the order quantity; the total shows the cost, with a reason ("Must order 100 (MOQ 100)").
- **Order:** authorized distributors always above non-authorized sellers (a far cheaper unauthorized offer is a counterfeit risk); within each group, effective cost = total INR × (1 + penalties), lowest first; ties: more stock.
- **Penalties:** backorder +10%; broker +15% / unknown seller +25% (only orders them among themselves).
- **Score** = cheapest eligible effective cost ÷ this offer's (1.0 = cheapest overall).

## Agentic RAG
- Ingest: download PDF → Storage → pdfplumber → RecursiveCharacterTextSplitter (≈800 chars, 100 overlap) → MiniLM embeddings → `datasheet_chunks`.
- Spec extraction: LLM structured output → `PartSpec`, validated in code, page per field.
- Tool `search_datasheet(query, mpn)` → RPC → top-k chunks with pages.
- ReAct loop, max 6 steps. Must cite pages.
- `compare_specs`: must-match (package, pin count, voltage range), should-be-≥ (flash, RAM, freq), differences list → score.

## Ordering hand-off
- Level 1: link to each distributor's product page (from `product_url`).
- Level 2 (later): pre-filled cart via Mouser Cart API / Digi-Key MyLists.
- Never the Order API, never payments.
