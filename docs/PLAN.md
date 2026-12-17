# Build Plan

Work one phase at a time. Each phase ends with passing tests and a progress-log line.
Estimates assume ~3–4 hours/day.

| Phase | Goal | Done when | Est. |
|---|---|---|---|
| **P0 Setup** | uv project, folders, `.env`, `.gitignore`, LangSmith, Supabase project (tables, RLS, `vector`, 3 private buckets) | `uv run pytest` runs; migration applied; `.env` loads via `config.py` | 1–2 days |
| **P1 Mouser** | Mouser client → `SupplierRecord`; `api_cache`; rate limiter | Search by MPN returns normalised records; cache hit on repeat; tests with recorded responses | 2–3 days |
| **P2 Digi-Key + element14** | OAuth2 client-credentials for Digi-Key; element14 India store | Both return `SupplierRecord`; token refresh works; tests | 3–4 days |
| **P3 Core graph** | parse → parallel fetch (Send) → merge/normalise (INR, price at qty) → rank | One request returns a ranked list from 3 providers; Postgres checkpointer | 4–5 days |
| **P4 Guardrails + review + API** | input/output guardrails; `human_review` interrupt; FastAPI `/search`, `/review`; first eval run | Eval report on 30 parts; 0 invented values; resume-ready core | 3–4 days |
| **P4b BOM + order links** | Upload CSV/Excel BOM; per-distributor order links after approval | 20-line BOM ranks end-to-end; links open correct product pages | 2–3 days |
| **P5 Datasheet ingestion** | Downloader (cache, delay, %PDF check) → Storage → chunks → pgvector; `PartSpec` extraction | ~10 STM32F1/GD32F1 datasheets ingested; specs validated with pages | 3–4 days |
| **P6 Alternatives (agentic RAG)** | alternatives branch, `compare_specs`, ReAct explain with citations; eval | Known alternative in top 3 measured on 15 parts; 0 wrong "compatible" claims | 4–5 days |
| **P7 Quote files** | Parse supplier quotes (PDF/Excel) as Tier 3 | Quote rows appear in ranking with source = file | 2–3 days |
| **P8 Fallback research** | Tier 2 page extraction + research subagent + Tavily | Used only when Tier 1 is short; robots.txt respected | 4–5 days |
| **P9 MCP** | MCP server exposing read-only tools | Claude Desktop can search parts via MCP | 2 days |
| **P10 UI + deploy** | Streamlit pages; deploy FastAPI (Render/Railway) + Streamlit Cloud; README, diagram, demo GIF, eval table | Public demo works end-to-end | 5–7 days |
| **P11 (optional) Carts** | Mouser Cart API / Digi-Key MyLists pre-filled carts | "Open cart" buttons work | 2–3 days |

## Order of priority
P0 → P4 is the resume-ready core (~3 weeks). P5–P6 adds RAG (~1.5 weeks). Everything after is a bonus.

## Progress log
- 2026-12-17 — P0 done: uv project, package folders, `config.py` (SecretStr settings from `.env`), `0001_init.sql` (8 tables, RLS on all, pgvector 384, 3 private buckets), `scripts/migrate.py`; 10 tests pass. Migration applied to Supabase (moved to new project in eu-west-1 Ireland); `scripts/check_setup.py` confirms service key, anon blocked by RLS, LangSmith and Groq keys.
- 2026-12-17 — P1 done: `models.py` (PriceBreak, SupplierRecord), `db.py` (`api_cache`: Supabase + in-memory, stores raw responses, 6 h TTL), `sources/http.py` (sliding-window + daily rate limiter, retry/backoff on 429/5xx/network, errors never contain URLs/keys), `sources/mouser.py` (v2 part-number search, exact-match filter, 0/"0 Days" -> None, on-order notes, attribution). 29 offline tests on recorded fixtures + 2 live tests (`-m live`) pass; repeat search served from Supabase cache.
- 2026-12-17 — P2 done: `sources/digikey.py` (OAuth2 token manager: reuse, refresh 60 s before expiry, one retry after 401; keyword search with ExactMatches; one record per packaging; Marketplace sellers -> `distributor_type="unknown"`), `sources/element14.py` (India store, currency from store map, ship-from country from stocked warehouse, product URL built from SKU), shared `sources/common.py` (MPN normalising incl. element14 trailing dots). 48 offline + 4 live tests pass. Notes for P3: match on manufacturer as well as MPN (Digi-Key lists a GOODWORK NE555P at ~1/8 of TI's price); element14 `in.element14.com/<sku>` link not yet click-checked (site blocks bots).
- 2026-12-17 — P3 done: LangGraph `parse_request -> fetch (Send, item x provider in parallel) -> merge_and_normalise (FX via Frankfurter, cached) -> rank`; `llm.py` gateway (Groq gpt-oss-20b -> 120b, strict JSON schema, daily $ cap); parser output checked by code (MPN/qty must appear in the text; caught Groq reading '1k' as 1); `pricing.py` (order qty from MOQ/multiple/first break, price break at qty); `ranking.py` (authorized before non-authorized, reasons on every offer); Postgres checkpointer on Supabase with serializer allowlist + RLS on checkpoint tables. `scripts/search.py` CLI. 78 offline + 6 live tests pass. Later: Gemini fallback when GOOGLE_API_KEY is set; LLM budget is per-process.
- 2026-12-17 — P4 done: input/output guardrails (code only; tamper tests prove invented numbers are removed); `human_review` interrupt (approve with optional per-item pick / reject; survives restart via checkpointer); FastAPI `/search` (background), `/search/{id}`, `/review/{id}`, `/health` with Supabase Auth JWT, per-user ownership, RLS verified live with two real users; order links only after approval; migration 0002 (review statuses). Eval on 30 parts: part match 30/30, usable offer 23/23, 0 invented values (traced to raw API responses), Tier 1 100%, cold p50 1.8 s / p95 3.5 s, ~$0.00006 per NL request. The eval caught a real bug: 'TI' did not match 'Texas Instruments' (fixed with a manufacturer alias table). 137 offline + 7 live tests pass. Open: manual price/stock spot-check of 20 offers vs distributor pages; LangSmith dataset/experiments.
- 2026-12-17 — P4 follow-up (Nitesh's element14 check): element14 links now `/<brand>/<mpn>/x/dp/<code>` (API has no URL; browser-verified redirect; short `/dp/<code>` is a 404). New `terms.py` with cited distributor terms: all prices excl. GST (Mouser/Digi-Key also excl. import duty); delivery to India element14 UK stock 4-6 business days, Digi-Key ~4 days, Mouser not stated. Deadline check now uses stock/lead time + delivery time; output guardrail checks the labels. 146 offline + 7 live tests; eval still 30/30, 0 invented.
