"""Static checks on the SQL migration (no database needed)."""

import re

from supplier_agent.config import PROJECT_ROOT

SQL = (PROJECT_ROOT / "supabase" / "migrations" / "0001_init.sql").read_text(encoding="utf-8")
TABLES = [
    "searches", "run_events", "supplier_records", "alternatives",
    "api_cache", "datasheets", "datasheet_chunks", "part_specs",
]


def test_all_tables_created():
    for t in TABLES:
        assert f"create table if not exists public.{t} " in SQL, t


def test_rls_enabled_on_every_table():
    for t in TABLES:
        assert re.search(rf"alter table public\.{t}\s+enable row level security", SQL), t


def test_embedding_matches_minilm_dims():
    assert "vector(384)" in SQL


def test_buckets_are_private():
    for b in ("datasheets", "uploads", "exports"):
        assert f"('{b}'," in SQL
    assert "public = false" in SQL
    assert ", true)" not in SQL
