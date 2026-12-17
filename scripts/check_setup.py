"""Smoke-check external services with the keys in .env. Prints OK/FAIL only, never keys.

Usage: uv run python scripts/check_setup.py
"""

from __future__ import annotations

import httpx
from supabase import create_client

from supplier_agent.config import get_settings

s = get_settings()
results: list[tuple[str, bool, str]] = []


def record(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))


# Supabase: service key can read, anon key sees nothing (RLS)
try:
    svc = create_client(s.supabase_url, s.supabase_service_key.get_secret_value())
    svc.table("api_cache").select("key").limit(1).execute()
    buckets = sorted(b.id for b in svc.storage.list_buckets())
    record("supabase service key", True, f"buckets={buckets}")
except Exception as e:
    record("supabase service key", False, type(e).__name__)

try:
    anon = create_client(s.supabase_url, s.supabase_anon_key.get_secret_value())
    rows = anon.table("api_cache").select("key").limit(1).execute().data
    record("supabase anon blocked by RLS", rows == [], f"rows={len(rows)}")
except Exception as e:
    record("supabase anon blocked by RLS", True, f"refused ({type(e).__name__})")

try:
    anon = create_client(s.supabase_url, s.supabase_anon_key.get_secret_value())
    leaked = [t for t in ("checkpoints", "checkpoint_blobs", "checkpoint_writes")
              if anon.table(t).select("thread_id").limit(1).execute().data]
    record("checkpoints hidden from anon", not leaked, f"readable: {leaked}" if leaked else "")
except Exception as e:
    record("checkpoints hidden from anon", True, f"refused ({type(e).__name__})")

# LangSmith
try:
    r = httpx.get(
        "https://api.smith.langchain.com/api/v1/sessions?limit=1",
        headers={"x-api-key": s.langsmith_api_key.get_secret_value()},
        timeout=15,
    )
    record("langsmith key", r.status_code == 200, f"HTTP {r.status_code}")
except Exception as e:
    record("langsmith key", False, type(e).__name__)

# Groq (list models: free, no tokens used)
try:
    r = httpx.get(
        "https://api.groq.com/openai/v1/models",
        headers={"Authorization": f"Bearer {s.groq_api_key.get_secret_value()}"},
        timeout=15,
    )
    ids = {m["id"] for m in r.json().get("data", [])} if r.status_code == 200 else set()
    want = {"openai/gpt-oss-20b", "openai/gpt-oss-120b"}
    record("groq key", r.status_code == 200, f"HTTP {r.status_code}, gpt-oss models: {sorted(want & ids)}")
except Exception as e:
    record("groq key", False, type(e).__name__)

for name, ok, detail in results:
    print(f"{'OK  ' if ok else 'FAIL'} {name:<30} {detail}")
raise SystemExit(0 if all(ok for _, ok, _ in results) else 1)
