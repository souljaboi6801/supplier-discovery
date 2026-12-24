# Deploy (P10): FastAPI on Render + Streamlit on Streamlit Community Cloud

Two pieces, like a kitchen and a shop front: the **API** (kitchen) holds every key and does the work; the
**Streamlit UI** (shop front) holds only public settings and passes the signed-in user's token to the API.

```
Browser ──> Streamlit Cloud (app/Home.py)  ──Bearer user JWT──>  Render: FastAPI (Dockerfile)
              SUPABASE_URL, ANON key,                              service key, provider keys, LLM keys
              FASTAPI_URL only                                     ──> Supabase (Postgres, Auth, Storage)
```

## 1. API on Render
1. render.com → New → Blueprint → pick this GitHub repo (it reads `render.yaml`).
2. Type each `sync: false` value from your `.env` into the dashboard (never commit them).
   `SUPABASE_DB_URL` must be the **session pooler** URL (IPv4), as locally.
3. Plan: `starter` (512 MB free is likely too small for fastembed + LangGraph; try free first if you like and
   watch for out-of-memory restarts).
4. Deploy, then open `https://<service>.onrender.com/health` → `{"ok": true}` and `/docs`.

Railway works the same way: New project → Deploy from GitHub (uses the `Dockerfile`), add the same variables,
set the health check to `/health`.

## 2. UI on Streamlit Community Cloud
1. share.streamlit.io → Create app → this repo, branch `main`, main file `app/Home.py`, Python 3.12.
   It installs `app/requirements.txt` (streamlit + httpx only, not the backend).
2. App settings → Secrets: paste the three lines from `.streamlit/secrets.toml.example` with real values
   (`FASTAPI_URL` = your Render URL). **Only those three: never the service key or provider keys.**

## 3. Supabase Auth
- Authentication → URL configuration: set Site URL to the Streamlit app URL.
- Email confirmations: leave on for a public demo. Sign-ups can be turned off (Authentication → Providers →
  Email → "Allow new users to sign up") and demo users created by hand.

## Protection for a public demo
- `DAILY_SEARCHES_PER_USER` (default 30, counted from the `searches` table, resets 00:00 UTC) and at most 3
  searches at a time per user.
- Provider rate limits and the `api_cache` still apply (rule 7); `DAILY_LLM_BUDGET_USD` caps LLM spend.
- Order links appear only after approval; nothing is ordered in the app (rules 4/5).

## Local run (same pieces)
```
uv run uvicorn supplier_agent.api.main:app --loop asyncio:SelectorEventLoop
uv run --group ui streamlit run app/Home.py
```
The UI reads `SUPABASE_URL`, `SUPABASE_ANON_KEY`, `FASTAPI_URL` from the environment, `.streamlit/secrets.toml`,
or (locally) those three lines of `.env`; it never loads the rest of `.env`.

The MCP server (`docs/MCP.md`) is local-only and is not deployed.
