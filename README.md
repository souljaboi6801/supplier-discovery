# Supplier Discovery Agent

A procurement assistant for electronic components. Give it a part number (or a BOM), a quantity and a deadline:
it fetches **live offers** from authorized distributor APIs (Mouser, Digi-Key, element14 India), ranks them by
price at your quantity, stock, MOQ and lead time, and waits for **your approval** before showing order links. When
no supplier can deliver, it suggests **datasheet-verified alternative parts** with page-cited explanations.

Python only: LangGraph, Pydantic v2, FastAPI, Supabase (Postgres, pgvector, Auth, Storage), Streamlit, MCP.

> Demo: _(link after deploy)_ · ![demo](docs/demo.gif)

## What makes it trustworthy
- **Numbers come from tools, never from the LLM.** Price, stock, MOQ and lead time come only from API responses
  (or your quote files); a code guardrail removes any number no source gave.
- **Every result keeps its source**: `source_name`, `source_tier`, `product_url`, `fetched_at`.
- **Source priority:** Tier 1 distributor APIs → Tier 2 product pages (JSON-LD/microdata, robots.txt honoured)
  → Tier 3 your supplier quotes (CSV/Excel/PDF) → Tier 4 Tavily, only to find URLs.
- **Human approval** before order links, exports and accepting an alternative. No in-app ordering or payments.
- **"Similar" is never called "drop-in"** unless every must-match spec check passes on values proven from the
  datasheet (with page and quote).

## How it works

```mermaid
flowchart LR
    U[User: text or BOM + quotes] --> G[input guardrail]
    G --> P[parse request<br/>LLM, structured]
    P --> F{{fetch in parallel<br/>Mouser · Digi-Key · element14}}
    F --> M[merge + normalise<br/>quotes · FX to INR]
    M --> R[rank<br/>price at qty · stock · lead time · deadline]
    R --> O[output guardrail<br/>numbers must have a source]
    O -->|< 2 eligible offers| W[web research<br/>Tavily URLs → product pages]
    O -->|nobody can deliver| A[alternatives<br/>parametric search → datasheets → spec checks]
    W --> H
    A --> H
    O --> H[/human review: approve · pick · reject/]
    H -->|approved| L[order links + XLSX/CSV export]
```

Alternatives: Digi-Key parametric search finds candidates → datasheets are stored in a private bucket, chunked
and embedded (pgvector + keyword) → an LLM extracts spec values that code checks against the page text →
`compare_specs` gives a code verdict (drop_in / similar / not_compatible) → an agent writes a cited explanation,
and code keeps only points whose numbers are printed on the cited pages.

## Results (measured; details in `docs/EVALS.md`)

| Eval | Result |
|---|---|
| Supplier search, 30 parts (real APIs) | part match 100% (30/30), 0 invented values, Tier 1 share 100%, p50 0.4 s / p95 1.7 s |
| Alternatives, 15 targets | known alternative in top 3: 15/15; ranked 1st 14/15; **0 wrong "compatible" claims** |
| Cited explanations | citation support 24/24 (hand check); false "both parts" claims refused by code |
| Offline tests | 358 (recorded fixtures and fakes; CI on every push) |

## Run it

```bash
uv sync --group ui                       # Python 3.12, uv
cp .env.example .env                     # fill in keys (never commit .env)
uv run python scripts/check_setup.py
uv run python scripts/migrate.py

# CLI
uv run python scripts/search.py "need 100 STM32F103C8T6 by 2027-01-31"

# API + UI
uv run uvicorn supplier_agent.api.main:app --loop asyncio:SelectorEventLoop
uv run --group ui streamlit run app/Home.py

# Claude Desktop (read-only MCP tools): see docs/MCP.md
uv run python -m supplier_agent.mcp_server

uv run pytest                            # offline tests
```

Deploying: `docs/DEPLOY.md` (FastAPI on Render via `Dockerfile`/`render.yaml`, UI on Streamlit Community Cloud).

## Repo
```
src/supplier_agent/   models, ranking, guardrails, sources/ (APIs, quotes, web), graph/ (LangGraph),
                      rag/ (datasheets, specs, compare, alternatives, explanations), api/ (FastAPI), mcp_server.py
app/                  Streamlit UI (talks only to FastAPI with the user's token)
supabase/migrations/  SQL (RLS on)          evals/  datasets + runners          docs/  plan, architecture, evals
```

Distributor data is shown with attribution to each source; datasheet PDFs are copyrighted and kept in a private
bucket, never in Git.
