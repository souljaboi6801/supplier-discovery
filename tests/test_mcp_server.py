"""P9 MCP server: read-only tools, no order links, numbers from sources, code verdicts."""

import json

from supplier_agent.graph import build_graph
from supplier_agent.mcp_server import Tools, build_server
from supplier_agent.rag import chunks as chunks_mod
from supplier_agent.rag.pipeline import save_spec
from tests.test_graph import TODAY, StaticFx, providers
from tests.test_pipeline import FakeClient, mcu


def client_with_specs():
    c = FakeClient()
    for spec in (mcu("STM32F103C8T6", 64), mcu("STM32F103CBT6", 128), mcu("STM32F103C6T6", 32)):
        save_spec(c, spec)
    c.db["datasheets"] = [{"mpn": "STM32F103C8T6", "source_url": "https://www.st.com/resource/en/datasheet/x.pdf"}]
    return c


def tools(**kw):
    return Tools(graph_factory=lambda: build_graph(providers(), StaticFx(), today=lambda: TODAY, human_review=False),
                 client=kw.get("client") or client_with_specs(), chunks=object(), embedder=object())


async def test_search_offers_ranked_without_order_links():
    out = await tools().search_offers("STM32F103C8T6", 100, "2027-01-31")
    assert out["best"]["eligible"] and out["best"]["rank"] == 1
    assert out["best"]["source"] in ("digikey", "element14") and out["best"]["fetched_at"]
    assert "product_url" not in json.dumps(out) and "http" not in json.dumps(out["offers"])  # no links (rule 4)
    assert "approve" in out["approval_note"] and out["price_note"]


async def test_search_offers_rejects_bad_input():
    t = tools()
    assert "invalid request" in (await t.search_offers("STM32F103C8T6", 0))["error"]
    assert "invalid request" in (await t.search_offers("STM32F103C8T6", 10, "31-01-2027"))["error"]
    past = await t.search_offers("STM32F103C8T6", 10, "2020-01-01")  # guardrail drops a past deadline, says so
    assert past["deadline"] is None and any("Ignored deadline 2020-01-01" in n for n in past["notes"])


def test_part_specs_and_compare_and_alternatives():
    t = tools()
    s = t.part_specs("STM32F103C8T6")
    assert s["values"]["flash_kb"]["value"] == 64 and s["values"]["flash_kb"]["page"] == 1
    assert s["datasheet_url"].startswith("https://www.st.com")
    assert "error" in t.part_specs("NOPE")
    c = t.compare_parts("STM32F103C8T6", "STM32F103CBT6")
    assert c["verdict"] == "drop_in" and "pin functions" in c["verdict_meaning"]
    down = t.compare_parts("STM32F103C8T6", "STM32F103C6T6")
    assert down["verdict"] != "drop_in" and down["downgraded"]
    a = t.checked_alternatives("STM32F103C8T6")
    assert [x["mpn"] for x in a["alternatives"]] == ["STM32F103CBT6", "STM32F103C6T6"] and a["pool"] == 2
    assert "approval" in a["note"]


async def test_search_datasheet_returns_pages(monkeypatch):
    async def fake(q, store, emb, mpn=None, k=5, hybrid=True):
        return [{"id": 1, "mpn": mpn, "page": 10, "kind": "table", "content": "SRAM - Kbytes | 20"}]

    monkeypatch.setattr(chunks_mod, "search_chunks", fake)
    out = await tools().search_datasheet("SRAM size", "STM32F103C8T6")
    assert out["results"] == [{"mpn": "STM32F103C8T6", "page": 10, "kind": "table", "text": "SRAM - Kbytes | 20"}]


async def test_server_tools_are_read_only_and_callable():
    server = build_server(tools())
    listed = await server.list_tools()
    assert {x.name for x in listed} == {"search_offers", "part_specs", "compare_parts", "checked_alternatives",
                                        "search_datasheet"}
    assert all(x.annotations.read_only_hint and not x.annotations.destructive_hint for x in listed)
    result = await server.call_tool("compare_parts", {"target": "STM32F103C8T6", "candidate": "STM32F103CBT6"})
    assert "drop_in" in json.dumps(result, default=str)
