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
from supplier_agent.terms import LIST_PRICE_NOTE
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
    assert got["price_note"] == LIST_PRICE_NOTE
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
    assert body["status"] == "approved" and body["price_note"] == LIST_PRICE_NOTE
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
    assert r.json() == {"search_id": sid, "status": "rejected", "order_links": [], "price_note": LIST_PRICE_NOTE}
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


# ---------------------------------------------------------------- P4b: BOM upload + export


BOM_CSV = b"Mfr Part #,Qty,Manufacturer\nSTM32F103C8T6,100,STMicroelectronics\nNE555P,500,Texas Instruments\n=evil(),1,\n"


async def upload(client, runtime, data=BOM_CSV, name="board.csv", headers=ALICE, **form):
    r = await client.post("/search/bom", files={"file": (name, data, "text/csv")}, data=form, headers=headers)
    if r.status_code == 202:
        await runtime.wait_all()
    return r


async def test_bom_upload_export_only_after_approval(api):
    client, runtime, _ = api
    r = await upload(client, runtime, deadline="2027-01-31")
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["lines"] == 2 and len(body["skipped_rows"]) == 1 and body["skipped_rows"][0].startswith("row 4")
    sid = body["search_id"]
    got = (await client.get(f"/search/{sid}", headers=ALICE)).json()
    assert [x["item"]["mpn"] for x in got["results"]] == ["STM32F103C8T6", "NE555P"]
    assert got["order_summary"] is None
    assert (await client.get(f"/search/{sid}/export?format=csv", headers=ALICE)).status_code == 409

    rv = (await client.post(f"/review/{sid}", json={"action": "approve"}, headers=ALICE)).json()
    orders = rv["order_summary"]["orders"]
    assert sum(len(o["lines"]) for o in orders) == 2
    assert all(o["delivery_charge_label"] for o in orders)

    csv_r = await client.get(f"/search/{sid}/export?format=csv", headers=ALICE)
    assert csv_r.status_code == 200 and "attachment" in csv_r.headers["content-disposition"]
    assert "STM32F103C8T6" in csv_r.content.decode("utf-8-sig")
    assert LIST_PRICE_NOTE in csv_r.content.decode("utf-8-sig")
    xlsx_r = await client.get(f"/search/{sid}/export", headers=ALICE)
    assert xlsx_r.status_code == 200 and xlsx_r.content[:2] == b"PK"
    assert (await client.get(f"/search/{sid}/export", headers=BOB)).status_code == 404  # not Bob's
    assert (await client.get(f"/search/{sid}/export?format=pdf", headers=ALICE)).status_code == 422


async def test_bom_upload_rejects_bad_files(api):
    client, runtime, _ = api
    assert (await upload(client, runtime, data=b"Part,Count\nX,1\n")).status_code == 422
    assert (await upload(client, runtime, name="bom.exe")).status_code == 422
    assert (await upload(client, runtime, import_duty_pct="500")).status_code == 422
    assert (await upload(client, runtime, headers={})).status_code == 401


async def test_alternative_shown_without_links_and_accepted_only_by_pick():
    from supplier_agent.graph.nodes.alternatives import FoundAlternatives
    from tests.test_graph_alternatives import FakeFinder, cand

    repo = InMemorySearchRepo()
    finder = FakeFinder(FoundAlternatives(candidates=[cand("NE555P", "similar", manufacturer="Texas Instruments")]))
    graph = build_graph(providers(), StaticFx(), checkpointer=InMemorySaver(serde=make_serde()), today=lambda: TODAY,
                        alternatives=finder)
    runtime = Runtime(graph, repo, max_active_per_user=2)

    @asynccontextmanager
    async def factory():
        yield runtime

    app = create_app(factory)
    app.dependency_overrides[current_user_id] = fake_user
    body = {"request": {"items": [{"mpn": "GONE123", "qty": 10}], "deadline": "2027-01-31"}}
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        sid = await start(client, runtime, body)
        got = (await client.get(f"/search/{sid}", headers=ALICE)).json()
        [alt] = got["alternatives"]
        assert alt["candidate"]["mpn"] == "NE555P" and "NOT drop-in" in alt["verdict_label"]
        offers = [o for o in alt["result"]["offers"] if o["eligible"]]
        assert offers and all(o["record"]["product_url"] is None for o in offers)  # no links before approval
        pick = offers[0]["offer_id"]
        r = await client.post(f"/review/{sid}", json={"action": "approve", "selections": {"0": pick}},
                              headers=ALICE)
        assert r.status_code == 200, r.text
        [link] = r.json()["order_links"]
        assert link["mpn"] == "NE555P" and link["alternative_for"] == "GONE123"
        assert link["alternative_verdict"] == "similar" and link["url"].startswith("https://")
        xlsx = await client.get(f"/search/{sid}/export?format=csv", headers=ALICE)
        assert xlsx.status_code == 200 and "NE555P for GONE123 (similar)" in xlsx.text


async def test_bom_with_quote_files(api):
    from pathlib import Path

    client, runtime, _ = api
    pdf = (Path(__file__).parent / "fixtures" / "quotes" / "acme_quote.pdf").read_bytes()
    bom = b"MPN,Qty\nNE555P,500\n"
    files = [("file", ("bom.csv", bom, "text/csv")), ("quotes", ("acme_quote.pdf", pdf, "application/pdf")),
             ("quotes", ("bad.csv", b"MPN,Qty,Price\nNE555P,1,0.5\n", "text/csv"))]
    r = await client.post("/search/bom", files=files, data={"deadline": "2027-03-31"}, headers=ALICE)
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["quote_lines"] == 2 and "bad.csv: row 2: NE555P: currency not stated" in body["quote_skipped_rows"][0]
    await runtime.wait_all()
    got = (await client.get(f"/search/{body['search_id']}", headers=ALICE)).json()
    q = [o for o in got["results"][0]["offers"] if o["record"]["source_name"] == "quote"]
    assert q and q[0]["record"]["source_tier"] == 3 and got["violations"] == []
    rv = await client.post(f"/review/{body['search_id']}", json={"action": "approve", "selections": {"0": q[0]["offer_id"]}},
                           headers=ALICE)
    [link] = rv.json()["order_links"]
    assert link["url"] is None and "acme_quote.pdf" in link["source"]
    csv_text = (await client.get(f"/search/{body['search_id']}/export?format=csv", headers=ALICE)).content.decode("utf-8-sig")
    assert "quote file 'acme_quote.pdf' row 4" in csv_text and "Quote-file lines: order with that supplier" in csv_text

    bad = [("file", ("bom.csv", bom, "text/csv")), ("quotes", ("q.docx", b"x", "application/octet-stream"))]
    r = await client.post("/search/bom", files=bad, headers=ALICE)
    assert r.status_code == 422 and "q.docx" in r.text


async def test_progress_and_history(api):
    client, runtime, _ = api
    sid = await start(client, runtime)
    got = (await client.get(f"/search/{sid}", headers=ALICE)).json()
    assert "1 part(s) to search" in got["progress"] and any("mouser" in (p or "") for p in got["progress"])
    hist = (await client.get("/searches", headers=ALICE)).json()
    assert hist[0]["search_id"] == sid and hist[0]["items"] == ["STM32F103C8T6"]
    assert (await client.get("/searches", headers=BOB)).json() == []  # only your own searches


async def test_daily_limit_per_user(api):
    client, runtime, _ = api
    runtime.max_daily = 2
    body = {"request": {"items": [{"mpn": "STM32F103C8T6", "qty": 100}], "deadline": "2027-01-31"}}
    for _ in range(2):
        await start(client, runtime, body)
    r = await client.post("/search", json=body, headers=ALICE)
    assert r.status_code == 429 and "daily limit" in r.json()["detail"]
    assert (await client.post("/search", json=body, headers=BOB)).status_code == 202  # other users unaffected
