"""API tests: real FastAPI app, fake auth, recorded providers, in-memory DB and checkpointer."""

from contextlib import asynccontextmanager
from datetime import date

import httpx
import pytest
from fastapi import Header, HTTPException
from langgraph.checkpoint.memory import InMemorySaver

from supplier_agent.api.auth import current_user_id
from supplier_agent.api.main import create_app
from supplier_agent.api.repo import InMemorySearchRepo
from supplier_agent.api.runtime import Runtime
from supplier_agent.graph import build_graph
from supplier_agent.graph.checkpoint import make_serde
from tests.test_graph import TODAY, StaticFx, providers

STM32_REQ = {"request": {"items": [{"mpn": "STM32F103C8T6", "qty": 100}], "deadline": "2027-01-31"}}


async def fake_user(authorization: str = Header(default="")) -> str:
    users = {"Bearer alice-token": "alice", "Bearer bob-token": "bob"}
    if authorization not in users:
        raise HTTPException(401, "invalid or expired token")
    return users[authorization]


@pytest.fixture
async def api():
    repo = InMemorySearchRepo()
    graph = build_graph(providers(), StaticFx(), checkpointer=InMemorySaver(serde=make_serde()), today=lambda: TODAY)
    runtime = Runtime(graph, repo, max_active_per_user=2)

    @asynccontextmanager
    async def factory():
        yield runtime

    app = create_app(factory)
    app.dependency_overrides[current_user_id] = fake_user
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client, runtime, repo


ALICE = {"Authorization": "Bearer alice-token"}
BOB = {"Authorization": "Bearer bob-token"}


async def start(client, runtime, body=STM32_REQ, headers=ALICE) -> str:
    r = await client.post("/search", json=body, headers=headers)
    assert r.status_code == 202, r.text
    await runtime.wait_all()
    return r.json()["search_id"]


async def test_health_needs_no_auth(api):
    client, _, _ = api
    assert (await client.get("/health")).json() == {"ok": True}


async def test_auth_required(api):
    client, _, _ = api
    assert (await client.post("/search", json=STM32_REQ)).status_code == 401
    assert (await client.post("/search", json=STM32_REQ, headers={"Authorization": "Bearer junk"})).status_code == 401


async def test_body_must_have_exactly_one_of_query_or_request(api):
    client, _, _ = api
    for body in ({}, {"query": "10 NE555P", **STM32_REQ}):
        assert (await client.post("/search", json=body, headers=ALICE)).status_code == 422
    bad_qty = {"request": {"items": [{"mpn": "NE555P", "qty": 0}]}}
    assert (await client.post("/search", json=bad_qty, headers=ALICE)).status_code == 422


async def test_full_flow_search_review_links(api):
    client, runtime, repo = api
    sid = await start(client, runtime)

    got = (await client.get(f"/search/{sid}", headers=ALICE)).json()
    assert got["status"] == "awaiting_review" and got["awaiting_review"] is True
    assert got["violations"] == []
    offers = got["results"][0]["offers"]
    assert offers and all(o["record"]["product_url"] is None for o in offers)  # no links before approval
    assert got["order_links"] == []

    steps = [e["step"] for e in repo.events if e["search_id"] == sid]
    assert steps[:2] == ["input_guardrail", "parse_request"] and steps.count("fetch") == 3
    assert "output_guardrail" in steps and steps[-1] == "human_review"
    rows = repo.offers[sid]
    assert rows and all(r["record"]["record"]["product_url"] is None for r in rows)

    second = [o for o in offers if o["eligible"]][1]
    r = await client.post(f"/review/{sid}", json={"action": "approve", "selections": {"0": second["offer_id"]}}, headers=ALICE)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "approved"
    [link] = body["order_links"]
    assert link["url"].startswith("https://") and link["supplier_part_number"] == second["record"]["supplier_part_number"]
    assert repo.searches[sid]["status"] == "approved"
    assert [r["approved"] for r in repo.offers[sid] if r["approved"]] == [True]

    again = await client.post(f"/review/{sid}", json={"action": "approve"}, headers=ALICE)
    assert again.status_code == 409  # already reviewed


async def test_other_users_cannot_see_or_review(api):
    client, runtime, _ = api
    sid = await start(client, runtime)
    assert (await client.get(f"/search/{sid}", headers=BOB)).status_code == 404
    assert (await client.post(f"/review/{sid}", json={"action": "approve"}, headers=BOB)).status_code == 404


async def test_review_rejects_ineligible_choice(api):
    client, runtime, _ = api
    sid = await start(client, runtime)
    offers = (await client.get(f"/search/{sid}", headers=ALICE)).json()["results"][0]["offers"]
    mouser = next(o for o in offers if o["record"]["source_name"] == "mouser")
    assert not mouser["eligible"]  # 0 stock, 280-day lead time vs 2027-01-31
    r = await client.post(f"/review/{sid}", json={"action": "approve", "selections": {"0": mouser["offer_id"]}}, headers=ALICE)
    assert r.status_code == 422 and "not eligible" in str(r.json())


async def test_reject(api):
    client, runtime, repo = api
    sid = await start(client, runtime)
    r = await client.post(f"/review/{sid}", json={"action": "reject", "comment": "wait for Q2"}, headers=ALICE)
    assert r.json() == {"search_id": sid, "status": "rejected", "order_links": []}
    assert repo.searches[sid]["status"] == "rejected"


async def test_failed_parse_is_reported(api):
    client, runtime, _ = api
    sid = await start(client, runtime, body={"query": "   "})
    got = (await client.get(f"/search/{sid}", headers=ALICE)).json()
    assert got["status"] == "failed" and "Empty request" in got["notes"]


async def test_per_user_concurrency_limit(api):
    client, runtime, _ = api
    codes = [(await client.post("/search", json=STM32_REQ, headers=ALICE)).status_code for _ in range(3)]
    assert codes == [202, 202, 429]
    assert (await client.post("/search", json=STM32_REQ, headers=BOB)).status_code == 202
    await runtime.wait_all()


async def test_deadline_in_response(api):
    client, runtime, _ = api
    sid = await start(client, runtime)
    assert (await client.get(f"/search/{sid}", headers=ALICE)).json()["deadline"] == date(2027, 1, 31).isoformat()


async def test_duty_estimate_setting_flows_through(api):
    client, runtime, _ = api
    sid = await start(client, runtime, body={**STM32_REQ, "import_duty_pct": 12.5})
    offers = (await client.get(f"/search/{sid}", headers=ALICE)).json()["results"][0]["offers"]
    dk = next(o for o in offers if o["record"]["source_name"] == "digikey")
    assert dk["import_duty_badge"] == "+ import duty at delivery"
    assert "12.5% import duty estimate" in dk["est_landed_label"]
    assert (await client.post("/search", json={**STM32_REQ, "import_duty_pct": 500}, headers=ALICE)).status_code == 422
