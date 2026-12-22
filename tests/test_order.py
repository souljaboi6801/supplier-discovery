"""Order summary per distributor, verified delivery charges, safe exports."""

import csv
import io
from decimal import Decimal

from openpyxl import load_workbook

from supplier_agent.models import ItemResult, RequestItem, SelectedOffer
from supplier_agent.order import build_summary, safe_cell, to_csv, to_xlsx
from supplier_agent.ranking import rank_offers
from tests.test_pricing_ranking import INR, TODAY, pb, rec


def chosen(i: int, mpn: str, qty: int, **kw):
    item = RequestItem(mpn=mpn, qty=qty)
    [o] = rank_offers([rec(mpn=mpn, **kw)], item, INR, today=TODAY)
    o = o.model_copy(update={"offer_id": f"{kw.get('source_name')}:{mpn}"})
    return ItemResult(item=item, offers=[o]), SelectedOffer(item_index=i, item=item, offer=o)


def summary_of(*pairs, extra_results=()):
    results = [p[0] for p in pairs] + list(extra_results)
    return build_summary(results, [p[1] for p in pairs])


E14 = {"source_name": "element14", "supplier_name": "element14", "country": "GB"}
MOUSER = {"source_name": "mouser", "supplier_name": "Mouser Electronics", "country": "US"}
MKT = {"source_name": "digikey", "supplier_name": "Digi-Key Marketplace (X)", "distributor_type": "unknown"}


def test_groups_per_distributor_with_charges():
    s = summary_of(
        chosen(0, "A1", 10, price_breaks=pb((1, "100")), **E14),  # 1,000
        chosen(1, "A2", 10, price_breaks=pb((1, "500")), **E14),  # 5,000 -> e14 subtotal 6,000 < 7,000 -> Rs.200
        chosen(2, "B1", 100, price_breaks=pb((1, "100")), **MOUSER),  # 10,000 -> Rs.1,200 flat
    )
    by = {o.supplier: o for o in s.orders}
    e14, m = by["element14"], by["Mouser Electronics"]
    assert (e14.subtotal_inr, e14.delivery_charge_inr, e14.total_inr) == (Decimal("6000.00"), Decimal(200), Decimal("6200.00"))
    assert [ln.mpn for ln in e14.lines] == ["A1", "A2"]
    assert (m.delivery_charge_inr, m.total_inr) == (Decimal(1200), Decimal("11200.00"))
    assert m.import_duty_badge == "+ import duty at delivery" and e14.import_duty_badge is None
    assert s.goods_subtotal_inr == Decimal("16000.00") and s.delivery_charges_inr == Decimal("1400.00")
    assert s.grand_total_inr == Decimal("17400.00")
    assert s.grand_total_label == "excl. GST; import duty extra on Mouser Electronics"
    assert e14.latest_arrival is not None and m.latest_arrival is None  # Mouser delivery time not stated


def test_free_delivery_at_threshold():
    s = summary_of(chosen(0, "A1", 70, price_breaks=pb((1, "100")), **E14))  # exactly 7,000
    assert s.orders[0].delivery_charge_inr == 0 and s.orders[0].delivery_charge_label.startswith("free")


def test_unverified_charge_is_not_guessed():
    s = summary_of(chosen(0, "A1", 1, **MKT))
    o = s.orders[0]
    assert o.delivery_charge_inr is None and o.total_inr is None and o.delivery_charge_label == "delivery charge not verified"
    assert s.unverified_charges == ["Digi-Key Marketplace (X)"]
    assert "excl. unverified delivery charges (Digi-Key Marketplace (X))" in s.grand_total_label


def test_unfilled_lines_listed_with_reason():
    item = RequestItem(mpn="GONE1", qty=5)
    s = summary_of(
        chosen(0, "A1", 1, **E14),
        extra_results=[ItemResult(item=item, offers=[], errors=["mouser: daily limit reached"])],
    )
    assert [(u.item_index, u.mpn, u.reason) for u in s.unfilled] == [(1, "GONE1", "mouser: daily limit reached")]


def test_safe_cell():
    assert [safe_cell(v) for v in ("=1+1", "+x", "-x", "@x", "\tx", "ok", 5)] == ["'=1+1", "'+x", "'-x", "'@x", "'\tx", "ok", 5]


def test_csv_export_neutralises_formulas_and_credits_mouser():
    s = summary_of(chosen(0, "A1", 1, manufacturer='=HYPERLINK("http://evil","x")', **MOUSER))
    rows = list(csv.reader(io.StringIO(to_csv(s, "sid-123").decode("utf-8-sig"))))
    line = rows[2]
    assert line[1] == "A1" and line[2].startswith("'=HYPERLINK")
    flat = "\n".join(",".join(r) for r in rows)
    assert "Data from Mouser Electronics" in flat and "Nothing has been ordered" in flat
    assert "https://www.mouser.in/en/new-customers/" in flat  # cited delivery-charge source


def test_xlsx_export_has_sheets_links_and_no_formulas():
    s = summary_of(
        chosen(0, "A1", 1, manufacturer="=SUM(A1:A9)", product_url="https://in.element14.com/x/a1/x/dp/1", **E14)
    )
    wb = load_workbook(io.BytesIO(to_xlsx(s, "sid-123")))
    assert wb.sheetnames == ["Order lines", "By distributor", "Not filled", "Notes & sources"]
    ws = wb["Order lines"]
    assert ws["B2"].value == "A1" and ws["C2"].value == "'=SUM(A1:A9)"
    url_cell = next(c for c in ws[2] if c.value == "https://in.element14.com/x/a1/x/dp/1")
    assert url_cell.hyperlink.target == "https://in.element14.com/x/a1/x/dp/1"
    assert all(c.data_type != "f" for sheet in wb.worksheets for row in sheet.iter_rows() for c in row)


async def test_twenty_line_bom_end_to_end_offline():
    """20 BOM lines x 3 distributors through the real graph, approval, summary and export."""
    from datetime import date

    from langgraph.checkpoint.memory import InMemorySaver
    from langgraph.types import Command

    from supplier_agent.graph import build_graph
    from supplier_agent.graph.checkpoint import make_serde
    from supplier_agent.models import SearchRequest
    from supplier_agent.sources.files import parse_bom
    from tests.test_graph import StaticFx

    prices = {"mouser": "1.00", "digikey": "1.10", "element14": "0.90"}
    names = {"mouser": "Mouser Electronics", "digikey": "Digi-Key", "element14": "element14"}

    class AnyPart:
        def __init__(self, name):
            self.name = name

        async def search_mpn(self, mpn):
            # element14 lacks every 4th part so the order spreads over distributors
            if self.name == "element14" and int(mpn[1:]) % 4 == 0:
                return []
            return [rec(mpn=mpn, source_name=self.name, supplier_name=names[self.name], supplier_part_number=f"{self.name}-{mpn}",
                        country="GB" if self.name == "element14" else "US",
                        price_breaks=pb((1, prices[self.name])), product_url=f"https://example.test/{self.name}/{mpn}")]

        async def aclose(self):
            pass

    bom = parse_bom(("MPN,Qty\n" + "".join(f"P{i:02d},{(i + 1) * 10}\n" for i in range(20))).encode(), "bom20.csv")
    graph = build_graph({n: AnyPart(n) for n in prices}, StaticFx(), checkpointer=InMemorySaver(serde=make_serde()),
                        today=lambda: TODAY)
    cfg = {"configurable": {"thread_id": "bom20"}}
    v = await graph.ainvoke({"request": SearchRequest(items=bom.items, deadline=date(2027, 1, 31))}, cfg)
    assert v["status"] == "awaiting_review" and len(v["results"]) == 20 and v["violations"] == []
    v = await graph.ainvoke(Command(resume={"action": "approve"}), cfg)
    s = build_summary(v["results"], v["selected"])
    by = {o.supplier: len(o.lines) for o in s.orders}
    assert by == {"element14": 15, "Mouser Electronics": 5}  # cheapest wins; P00, P04.. fall back to Mouser
    assert s.unfilled == [] and sum(by.values()) == 20
    assert load_workbook(io.BytesIO(to_xlsx(s, "bom20")))["Order lines"].max_row == 21


def test_backorder_with_unknown_delivery_shows_not_before_date():
    bo = {"source_name": "element14", "supplier_name": "element14", "country": None, "stock_qty": 0, "lead_time_days": 30}
    s = summary_of(chosen(0, "A1", 10, price_breaks=pb((1, "100")), **bo))
    o = s.orders[0]
    assert o.latest_arrival is None and o.earliest_arrival is not None
    assert o.lines[0].earliest_arrival == o.earliest_arrival
    text = to_csv(s, "sid").decode("utf-8-sig")
    assert f"not before {o.earliest_arrival.isoformat()} (delivery time not stated)" in text


def test_exports_carry_the_list_price_note():
    from supplier_agent.terms import LIST_PRICE_NOTE

    s = summary_of(chosen(0, "A1", 10, price_breaks=pb((1, "100")), **E14))
    assert LIST_PRICE_NOTE in to_csv(s, "sid").decode("utf-8-sig")
    wb = load_workbook(io.BytesIO(to_xlsx(s, "sid")))
    cells = [str(c.value) for ws in wb.worksheets for row in ws.iter_rows() for c in row if c.value]
    assert LIST_PRICE_NOTE in cells
