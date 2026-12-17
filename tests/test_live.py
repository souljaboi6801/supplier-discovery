"""Opt-in tests against real services: `uv run pytest -m live`.

They spend real API calls (1 Mouser call per run, cached for 6 h after).
"""

from datetime import timedelta
from uuid import uuid4

import pytest

from supplier_agent.db import SupabaseApiCache
from supplier_agent.sources.mouser import MouserClient

pytestmark = pytest.mark.live


async def test_supabase_cache_roundtrip():
    cache = SupabaseApiCache()
    key = f"test:{uuid4()}"
    await cache.set(key, "test", {"hello": "world"}, timedelta(minutes=1))
    hit = await cache.get(key)
    assert hit is not None and hit.response == {"hello": "world"}
    await cache.set(key, "test", {"hello": "world"}, timedelta(seconds=-1))  # expire it
    assert await cache.get(key) is None
    cache.client.table("api_cache").delete().eq("key", key).execute()


async def test_mouser_live_with_supabase_cache():
    client = MouserClient.from_settings()
    try:
        first = await client.search_mpn("NE555P")
        second = await client.search_mpn("NE555P")
    finally:
        await client.aclose()
    assert first and first[0].mpn == "NE555P"
    assert first[0].price_breaks and first[0].price_breaks[0].currency
    assert second[0].from_cache is True


@pytest.mark.parametrize("client_path", ["digikey.DigiKeyClient", "element14.Element14Client"])
async def test_live_provider_with_supabase_cache(client_path):
    import importlib

    module, cls = client_path.split(".")
    client = getattr(importlib.import_module(f"supplier_agent.sources.{module}"), cls).from_settings()
    try:
        first = await client.search_mpn("STM32F103C8T6")
        second = await client.search_mpn("STM32F103C8T6")
    finally:
        await client.aclose()
    assert first and all(r.mpn.rstrip(".") == "STM32F103C8T6" for r in first)
    assert any(r.price_breaks and r.price_breaks[0].currency == "INR" for r in first)
    assert second[0].from_cache is True


async def test_graph_with_postgres_checkpointer():
    from supplier_agent.fx import FxRates
    from supplier_agent.graph import build_graph
    from supplier_agent.graph.checkpoint import postgres_checkpointer
    from supplier_agent.models import RequestItem, SearchRequest
    from supplier_agent.sources.digikey import DigiKeyClient
    from supplier_agent.sources.element14 import Element14Client

    cache = SupabaseApiCache()
    providers = {
        "mouser": MouserClient.from_settings(cache),
        "digikey": DigiKeyClient.from_settings(cache),
        "element14": Element14Client.from_settings(cache),
    }
    fx = FxRates(cache)
    config = {"configurable": {"thread_id": f"live-test-{uuid4()}"}}
    try:
        async with postgres_checkpointer() as saver:
            graph = build_graph(providers, fx, checkpointer=saver)
            req = SearchRequest(items=[RequestItem(mpn="STM32F103C8T6", qty=100)])
            out = await graph.ainvoke({"request": req}, config)
            assert out["status"] == "awaiting_review" and out["violations"] == []
            [res] = out["results"]
            assert {o.record.source_name for o in res.offers} == {"mouser", "digikey", "element14"}
            assert res.best is not None
            reloaded = (await graph.aget_state(config)).values
            assert reloaded["results"][0].best.record.total_inr_at_qty == res.best.record.total_inr_at_qty
            await saver.adelete_thread(config["configurable"]["thread_id"])
    finally:
        for p in providers.values():
            await p.aclose()
        await fx.aclose()


async def test_groq_parse_with_code_checks():
    from datetime import date

    from supplier_agent.graph.nodes.parse import parse_free_text
    from supplier_agent.llm import LLMGateway

    gw = LLMGateway()
    req, notes = await parse_free_text(
        gw, "please quote 250 pcs of LM358DR (Texas Instruments) and 1k NE555P, needed by 2027-02-15", date(2026, 12, 17)
    )
    assert req is not None, notes
    assert {(i.mpn.upper(), i.qty) for i in req.items} == {("LM358DR", 250), ("NE555P", 1000)}
    assert req.deadline == date(2027, 2, 15)
    assert gw.budget.spent_usd > 0


async def test_api_end_to_end_with_real_auth_and_rls():
    import asyncio

    import httpx
    from supabase import create_client

    from supplier_agent.api.main import create_app
    from supplier_agent.config import get_settings

    s = get_settings()
    svc = create_client(s.supabase_url, s.supabase_service_key.get_secret_value())
    password = f"Pw-{uuid4()}"
    users, tokens = [], []
    for name in ("alice", "bob"):
        u = svc.auth.admin.create_user(
            {"email": f"live-{name}-{uuid4().hex[:8]}@example.com", "password": password, "email_confirm": True}
        ).user
        users.append(u)
        anon = create_client(s.supabase_url, s.supabase_anon_key.get_secret_value())
        tokens.append(anon.auth.sign_in_with_password({"email": u.email, "password": password}).session.access_token)
    alice, bob = ({"Authorization": f"Bearer {t}"} for t in tokens)

    app = create_app()
    try:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client,
        ):
                body = {"request": {"items": [{"mpn": "STM32F103C8T6", "qty": 100}], "deadline": "2027-01-31"}}
                r = await client.post("/search", json=body, headers=alice)
                assert r.status_code == 202, r.text
                sid = r.json()["search_id"]
                await app.state.runtime.wait_all()

                got = (await client.get(f"/search/{sid}", headers=alice)).json()
                assert got["status"] == "awaiting_review" and got["violations"] == []
                assert (await client.get(f"/search/{sid}", headers=bob)).status_code == 404

                # RLS: Alice reads her rows with her own JWT (anon key); Bob sees nothing
                def as_user(token):
                    c = create_client(s.supabase_url, s.supabase_anon_key.get_secret_value())
                    c.postgrest.auth(token)
                    return c

                a, b = as_user(tokens[0]), as_user(tokens[1])
                assert a.table("searches").select("status").eq("id", sid).execute().data == [{"status": "awaiting_review"}]
                assert len(a.table("run_events").select("step").eq("search_id", sid).execute().data) >= 6
                rows = a.table("supplier_records").select("record").eq("search_id", sid).execute().data
                assert rows and all(row["record"]["record"]["product_url"] is None for row in rows)
                assert b.table("searches").select("id").eq("id", sid).execute().data == []
                assert b.table("supplier_records").select("id").eq("search_id", sid).execute().data == []

                r = await client.post(f"/review/{sid}", json={"action": "approve"}, headers=alice)
                assert r.status_code == 200, r.text
                [link] = r.json()["order_links"]
                assert link["url"].startswith("https://")
                approved = a.table("supplier_records").select("approved").eq("search_id", sid).eq("approved", True).execute()
                assert len(approved.data) == 1
                await app.state.runtime.graph.checkpointer.adelete_thread(sid)
    finally:
        for u in users:
            await asyncio.to_thread(svc.auth.admin.delete_user, u.id)  # cascades to searches & rows
