# CLAUDE.md — Supplier Discovery Agent

Read this first in every session. Detailed docs live in `docs/`.

## What this project is
A procurement assistant for electronic components. The user gives a manufacturer part number (or a BOM), a quantity and a deadline. The agent fetches live offers from authorized distributor APIs (Mouser, Digi-Key, element14), compares price at that quantity, stock, MOQ and lead time, and returns a ranked list for the user to approve. If no supplier can deliver, it suggests datasheet-verified alternative parts using agentic RAG. After approval, it links the user to each distributor's own site to order.

## About the developer
- Nitesh: B.Tech AI & Data Science (2026). Strong in Python, LangChain, LangGraph, Pydantic, RAG, MCP, FastAPI, Supabase. NOT comfortable with React/TypeScript, so the whole project stays in Python.
- Windows, `uv` (one `.venv` at the project root), Cursor editor.
- Explain each step simply with a short metaphor before writing code. Build one phase at a time (see `docs/PLAN.md`). Don't jump ahead.

## Stack
- Python 3.12, `uv`
- LangGraph + LangChain, Pydantic v2
- LLMs: Groq (`openai/gpt-oss-20b`, `openai/gpt-oss-120b`) primary, Gemini backup, via one gateway module
- Supabase: Postgres, pgvector, Storage, Auth, RLS; LangGraph Postgres checkpointer
- FastAPI (thin: only agent endpoints)
- Streamlit frontend
- LangSmith (tracing + evals), pytest, GitHub Actions
- Local embeddings: `sentence-transformers/all-MiniLM-L6-v2` (384 dims)

## Non-negotiable rules
1. **Numbers come from tools, never from the LLM.** Price, stock, MOQ and lead time come only from API responses. Code removes or rejects any number the LLM writes that no source gave.
2. **Source priority:** Tier 1 distributor APIs → Tier 2 product pages → Tier 3 user files → Tier 4 Tavily (last resort, only to discover URLs).
3. **Every result keeps its source** (`source_name`, `source_tier`, `product_url`, `fetched_at`).
4. **Human approval** before export, before accepting an alternative part, and before showing order links.
5. **No in-app ordering or payments, ever.** Only links to the distributor's own site (later: pre-filled carts).
6. **Secrets:** only in `.env`. Never print, log or commit keys. The Supabase service key is used by FastAPI only, never in Streamlit.
7. **Respect API limits:** cache responses in Supabase (`api_cache`), rate-limit per provider, retry with backoff.
8. **Datasheet PDFs are copyrighted:** store in a private Storage bucket, never in Git.
9. **"Similar" is never called "drop-in"** unless the must-match spec checks pass.

## API limits to respect
- Mouser Search: ~30 calls/min, 1,000/day. Attribution required.
- element14 Product Search (Basic): 2 calls/s, 1,000/day. Use the India store for INR.
- Digi-Key Product Information v4: OAuth2 client credentials (2-legged), token ~10 min. 1,000 calls/day (X-RateLimit headers). Use keyword search: `productdetails` 404s when several manufacturers share an MPN.

## Repo layout (target)
```
supplier-discovery/
├── CLAUDE.md
├── docs/            PROJECT_BRIEF, ARCHITECTURE, PLAN, DATA_MODEL, EVALS
├── src/supplier_agent/
│   ├── config.py          settings from .env (pydantic-settings)
│   ├── models.py          Pydantic models
│   ├── db.py              Supabase client + helpers
│   ├── llm.py             LLM gateway (fallback, retries, cost cap)
│   ├── sources/           mouser.py, digikey.py, element14.py, web_extract.py, tavily.py, files.py
│   ├── graph/             state.py, nodes/, build.py
│   ├── rag/               ingest.py, specs.py, retriever.py, alternatives.py
│   ├── ranking.py
│   └── api/               FastAPI app
├── app/                   Streamlit pages
├── supabase/migrations/   SQL
├── evals/                 datasets + runners
└── tests/
```

## Commands
- Install: `uv sync`
- Tests: `uv run pytest` (offline, recorded fixtures) · `uv run pytest -m live` (real APIs, Supabase, Groq)
- Setup checks: `uv run python scripts/check_setup.py` · migrations: `uv run python scripts/migrate.py`
- One search from the CLI: `uv run python scripts/search.py "need 100 STM32F103C8T6 by 2027-01-31"`, then `--approve <thread_id> [--pick 0=OFFER_ID]` or `--reject <thread_id>`
- Web research (P8, Tier 2/4): runs only for items with < 2 eligible Tier 1 offers and only with `TAVILY_API_KEY` set; Tavily only finds URLs, the subagent picks pages (robots.txt honoured), offers come from JSON-LD/microdata or LLM-pointed text checked in code; skip with `--no-research`
- Supplier quotes (Tier 3, code only): add `--quote acme.pdf --quote b.xlsx [--quote-currency USD] [--quotes-authorized]` to a search or `--bom` run; API: `quotes` files on `POST /search/bom`. Currency is never guessed; expired quotes are refused
- Items no supplier can deliver get checked alternatives in the same run (P6 graph branch; never pre-selected): pick one with `--approve <id> --pick 0=alt:MPN:digikey:...`; skip with `--no-alternatives`
- BOM: `uv run python scripts/search.py --bom evals/datasets/bom_20.csv --deadline 2027-01-31`, then `--approve <thread_id> --export order.xlsx` (export only after approval; `--duty-pct 10` adds your own landed-cost estimate)
- Search eval (30 parts, real APIs): `uv run python evals/run_search_eval.py --label "what changed"` (adds a row to `docs/EVALS.md`)
- Same eval as a LangSmith experiment (compare runs in LangSmith): `uv run python evals/langsmith_search.py --label "what changed"`
- Price/stock spot-check list (fresh, no cache): `uv run python evals/spot_check.py`, then compare each link by hand
- Datasheets into the private bucket: `uv run python scripts/ingest_datasheets.py` (manifest `evals/datasets/datasheets_p5.csv`; sites that refuse bots: save the PDF under `datasheets/` and set `local_file`)
- Chunk + embed stored datasheets: `uv run python scripts/chunk_datasheets.py [--force]` · search them: `--ask "dropout voltage" --mpn TLV1117-33IDCYR` (vector + keyword)
- Spec sheets from datasheets: `uv run python scripts/extract_specs.py [--mpn X] [--only vout ...]` (--only re-extracts those params and merges them; category from the manifest; writes a page-cited review list to `evals/results/specs_*.md`; values flagged "not tied to this part number" are unproven)
- Prove variant specs from part numbers (datasheet ordering-information scheme, no LLM): `uv run python scripts/decode_part_numbers.py [--mpn X] [--write]` (dry run without --write)
- Compare stored spec sheets (code only, no LLM): `uv run python scripts/compare_parts.py STM32F103C8T6 --all` (or list candidates); "drop_in" needs every must-match check proven
- Candidate shortlist for a part (Digi-Key parametric search, no verdicts): `uv run python scripts/find_candidates.py TLV1117-33IDCYR [--category ldo] [-n 5]`
- Find + check alternatives end to end (shortlist → datasheets → checked specs → verdicts; new parts cost LLM calls): `uv run python scripts/find_alternatives.py STM32F103C8T6 [-n 5]`
- Cited explanation of target -> candidate (agent searches both datasheets; code keeps only points whose numbers are printed in the cited pages, refuses "drop-in" words unless the verdict is drop_in): `uv run python scripts/explain_alternative.py STM32F103C8T6 GD32F103C8T6 [more pairs]` (review list `evals/results/explain_*.md`)
- Alternatives eval (15 targets, stored specs, no LLM): `uv run python evals/run_alternatives_eval.py --label "what changed"` (adds a row to `docs/EVALS.md`)
- MCP server (read-only tools for Claude Desktop, stdio): `uv run python -m supplier_agent.mcp_server`; config in `docs/MCP.md`
- Windows: async Postgres (checkpointer) needs `asyncio.run(..., loop_factory=asyncio.SelectorEventLoop)`
- API: `uv run uvicorn supplier_agent.api.main:app --loop asyncio:SelectorEventLoop` (add `--reload` while developing; docs at `/docs`)
- UI: `uv run --group ui streamlit run app/Home.py` (Streamlit is in the `ui` group; the UI reads only SUPABASE_URL, SUPABASE_ANON_KEY, FASTAPI_URL and calls FastAPI with the user's token)
- Deploy: `docs/DEPLOY.md` (API: `Dockerfile` + `render.yaml`; UI: Streamlit Cloud with `app/requirements.txt`); CI: `.github/workflows/ci.yml` (ruff + offline tests)

## Manual checks
Hand checks are queued in `docs/MANUAL_QUEUE.md` for Nitesh to do at the end; keep building, add new items there.

## Definition of done (every phase)
- Code + tests pass
- One short note in `docs/PLAN.md` progress log
- No secrets in the diff
