"""Apply supabase/migrations/*.sql in order, each in one transaction.

Usage: uv run python scripts/migrate.py [--check]
--check only connects and lists which tables exist.
"""

from __future__ import annotations

import sys

import psycopg

from supplier_agent.config import PROJECT_ROOT, get_settings

MIGRATIONS = PROJECT_ROOT / "supabase" / "migrations"
EXPECTED = [
    "searches", "run_events", "supplier_records", "alternatives",
    "api_cache", "datasheets", "datasheet_chunks", "part_specs",
]


def check(conn: psycopg.Connection) -> None:
    rows = conn.execute(
        "select tablename, rowsecurity from pg_tables where schemaname = 'public'"
    ).fetchall()
    found = dict(rows)
    for t in EXPECTED:
        state = "missing" if t not in found else ("RLS on" if found[t] else "RLS OFF")
        print(f"  {t:<18} {state}")
    buckets = conn.execute("select id, public from storage.buckets order by id").fetchall()
    print("  buckets:", ", ".join(f"{b}({'public' if p else 'private'})" for b, p in buckets))


def main() -> None:
    settings = get_settings()
    # Never print the URL: it contains the password.
    with psycopg.connect(settings.db_url, prepare_threshold=None) as conn:
        if "--check" not in sys.argv:
            for path in sorted(MIGRATIONS.glob("*.sql")):
                print(f"applying {path.name} ...")
                with conn.transaction():
                    conn.execute(path.read_text(encoding="utf-8"))
        check(conn)


if __name__ == "__main__":
    main()
