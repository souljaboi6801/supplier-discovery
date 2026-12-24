"""LangGraph Postgres checkpointer on Supabase.

- Serializer allowlist: on load, only our own models (plus LangGraph's safe
  built-ins like Decimal/datetime) are rebuilt from checkpoint data.
- RLS: setup() creates the checkpoint tables in `public`, which Supabase's REST
  API exposes to the anon key. We switch RLS on (no policies) so only the
  server's direct DB connection can read them.

Windows: psycopg's async mode needs a SelectorEventLoop, e.g.
    asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from supplier_agent import models
from supplier_agent.config import get_settings

CHECKPOINT_TABLES = ("checkpoints", "checkpoint_blobs", "checkpoint_writes", "checkpoint_migrations")
STATE_TYPES = [
    models.PriceBreak,
    models.SupplierRecord,
    models.RequestItem,
    models.SearchRequest,
    models.FetchResult,
    models.RankedOffer,
    models.ItemResult,
    models.ReviewDecision,
    models.SelectedOffer,
    models.AltCandidate,
    models.AlternativeOption,
]


def make_serde() -> JsonPlusSerializer:
    return JsonPlusSerializer(allowed_msgpack_modules=STATE_TYPES)


@asynccontextmanager
async def postgres_checkpointer(setup: bool = True) -> AsyncIterator[AsyncPostgresSaver]:
    async with AsyncPostgresSaver.from_conn_string(get_settings().db_url, serde=make_serde()) as saver:
        if setup:
            await saver.setup()
            async with saver.conn.cursor() as cur:
                for table in CHECKPOINT_TABLES:
                    await cur.execute(f"alter table if exists public.{table} enable row level security")
        yield saver


@asynccontextmanager
async def postgres_pool_checkpointer(max_size: int = 5) -> AsyncIterator[AsyncPostgresSaver]:
    """Pooled version for the API: concurrent runs don't queue on one connection."""
    from psycopg.rows import dict_row
    from psycopg_pool import AsyncConnectionPool

    async with AsyncConnectionPool(
        get_settings().db_url,
        min_size=1,
        max_size=max_size,
        open=False,
        kwargs={"autocommit": True, "prepare_threshold": None, "row_factory": dict_row},
    ) as pool:
        saver = AsyncPostgresSaver(pool, serde=make_serde())
        await saver.setup()
        async with pool.connection() as conn:
            for table in CHECKPOINT_TABLES:
                await conn.execute(f"alter table if exists public.{table} enable row level security")
        yield saver
