"""After approval: group the chosen offers per distributor, add verified delivery charges, export.

Shown/exported only for approved runs (CLAUDE.md rule 4). No ordering happens here: the
output is links to each distributor's own product pages (rule 5).
Every number below is copied from an offer (already traced to an API response by the
output guardrail) or from the cited delivery-charge table in terms.py; sums are code.
"""

from __future__ import annotations

import csv
import io
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel

from supplier_agent.models import ItemResult, SelectedOffer
from supplier_agent.pricing import money
from supplier_agent.terms import (
    DELIVERY_CHARGES,
    IMPORT_DUTY_BADGE,
    LIST_PRICE_NOTE,
    PRICE_BASIS,
    delivery_charge,
)


class OrderLine(BaseModel):
    item_index: int
    mpn: str
    alternative_for: str | None = None  # the BOM part this accepted alternative replaces
    alternative_verdict: str | None = None  # drop_in / similar (code verdict at acceptance)
    quote_ref: str | None = None  # Tier 3: which quote file and rows this line comes from (no product page)
    manufacturer: str | None
    requested_qty: int
    order_qty: int
    supplier: str
    supplier_part_number: str | None
    unit_price: Decimal | None
    currency: str | None
    total_inr: Decimal
    price_basis: str
    import_duty_badge: str | None
    est_landed_inr: Decimal | None
    delivery: str | None
    latest_arrival: date | None
    earliest_arrival: date | None
    stock_qty: int | None
    product_url: str | None
    source_name: str
    source_tier: int
    fetched_at: datetime


class DistributorOrder(BaseModel):
    supplier: str
    source_name: str
    distributor_type: str
    lines: list[OrderLine]
    subtotal_inr: Decimal  # excl. GST
    delivery_charge_inr: Decimal | None  # None = not verified
    delivery_charge_label: str
    total_inr: Decimal | None  # subtotal + verified charge; None when the charge is not verified
    price_basis: str
    import_duty_badge: str | None
    latest_arrival: date | None  # None if any line's delivery time is not stated
    earliest_arrival: date | None  # whole order not before this (latest of the lines' lower bounds)


class UnfilledLine(BaseModel):
    item_index: int
    mpn: str
    qty: int
    reason: str


class OrderSummary(BaseModel):
    orders: list[DistributorOrder]
    unfilled: list[UnfilledLine]
    goods_subtotal_inr: Decimal
    delivery_charges_inr: Decimal  # verified charges only
    unverified_charges: list[str]  # suppliers whose delivery charge is not verified
    grand_total_inr: Decimal
    grand_total_label: str


def _line(s: SelectedOffer) -> OrderLine:
    o, r = s.offer, s.offer.record
    return OrderLine(
        item_index=s.item_index,
        mpn=r.mpn,
        alternative_for=s.alternative_for,
        alternative_verdict=s.verdict,
        quote_ref=r.notes if r.source_tier == 3 else None,
        manufacturer=r.manufacturer,
        requested_qty=o.requested_qty,
        order_qty=o.order_qty,
        supplier=r.supplier_name,
        supplier_part_number=r.supplier_part_number,
        unit_price=r.unit_price_at_qty,
        currency=r.price_breaks[0].currency if r.price_breaks else None,
        total_inr=r.total_inr_at_qty,
        price_basis=o.price_basis,
        import_duty_badge=o.import_duty_badge,
        est_landed_inr=o.est_landed_inr,
        delivery=o.delivery_label,
        latest_arrival=o.latest_arrival,
        earliest_arrival=o.earliest_arrival,
        stock_qty=r.stock_qty,
        product_url=r.product_url,
        source_name=r.source_name,
        source_tier=r.source_tier,
        fetched_at=r.fetched_at,
    )


def build_summary(results: list[ItemResult], selected: list[SelectedOffer]) -> OrderSummary:
    groups: dict[tuple[str, str, str], list[OrderLine]] = {}
    for s in sorted(selected, key=lambda s: s.item_index):
        r = s.offer.record
        groups.setdefault((r.source_name, r.supplier_name, r.distributor_type), []).append(_line(s))

    orders = []
    for (source, supplier, dtype), lines in groups.items():
        subtotal = money(sum((ln.total_inr for ln in lines), Decimal(0)))
        charge, label = delivery_charge(source, subtotal, dtype)
        arrivals = [ln.latest_arrival for ln in lines]
        lows = [ln.earliest_arrival for ln in lines]
        orders.append(
            DistributorOrder(
                supplier=supplier,
                source_name=source,
                distributor_type=dtype,
                lines=lines,
                subtotal_inr=subtotal,
                delivery_charge_inr=charge,
                delivery_charge_label=label,
                total_inr=money(subtotal + charge) if charge is not None else None,
                price_basis=lines[0].price_basis,
                import_duty_badge=lines[0].import_duty_badge,
                latest_arrival=None if None in arrivals else max(arrivals),
                earliest_arrival=None if None in lows else max(lows),
            )
        )
    orders.sort(key=lambda o: -o.subtotal_inr)

    chosen = {s.item_index for s in selected}
    unfilled = []
    for i, res in enumerate(results):
        if i in chosen:
            continue
        if res.errors and not res.offers:
            why = "; ".join(res.errors)
        elif not res.offers:
            why = "no offers found"
        else:
            why = "no eligible offer: " + "; ".join(dict.fromkeys(r for o in res.offers for r in o.reasons))
        unfilled.append(UnfilledLine(item_index=i, mpn=res.item.mpn, qty=res.item.qty, reason=why[:500]))

    goods = money(sum((o.subtotal_inr for o in orders), Decimal(0)))
    charges = money(sum((o.delivery_charge_inr for o in orders if o.delivery_charge_inr is not None), Decimal(0)))
    unverified = [o.supplier for o in orders if o.delivery_charge_inr is None]
    duty = [o.supplier for o in orders if o.import_duty_badge]
    label = "excl. GST"
    if duty:
        label += f"; import duty extra on {', '.join(duty)}"
    if unverified:
        label += f"; excl. unverified delivery charges ({', '.join(unverified)})"
    return OrderSummary(
        orders=orders,
        unfilled=unfilled,
        goods_subtotal_inr=goods,
        delivery_charges_inr=charges,
        unverified_charges=unverified,
        grand_total_inr=money(goods + charges),
        grand_total_label=label,
    )


# ---------------------------------------------------------------- export (CSV / Excel)

LINE_COLUMNS = [
    ("Line", "item_index"), ("MPN", "mpn"), ("Manufacturer", "manufacturer"), ("Requested qty", "requested_qty"),
    ("Order qty", "order_qty"), ("Distributor", "supplier"), ("Distributor part no.", "supplier_part_number"),
    ("Unit price", "unit_price"), ("Currency", "currency"), ("Total INR", "total_inr"), ("Price basis", "price_basis"),
    ("Import duty", "import_duty_badge"), ("Est. landed INR (your duty %)", "est_landed_inr"),
    ("Delivery to India", "delivery"), ("Latest arrival", "latest_arrival"), ("Not before", "earliest_arrival"),
    ("Stock", "stock_qty"),
    ("Product page (order here)", "product_url"), ("Source", "source_name"), ("Source tier", "source_tier"),
    ("Fetched at (UTC)", "fetched_at"),
    ("Alternative for", "alternative_for"), ("Alt. verdict", "alternative_verdict"), ("Quote (file, rows)", "quote_ref"),
]
ORDER_COLUMNS = ["Distributor", "Lines", "Subtotal INR (excl. GST)", "Delivery charge INR", "Delivery charge rule",
                 "Total INR", "Price basis", "Import duty", "Latest arrival"]  # latest, or "not before <date>" if unknown


def safe_cell(v: Any) -> Any:
    """Stop spreadsheet formula injection: text starting with = + - @ (or tab/CR) is shown as text."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + v
    return v


def _plain(v: Any) -> Any:
    if isinstance(v, datetime):
        return v.astimezone(UTC).strftime("%Y-%m-%d %H:%M")
    if isinstance(v, date):
        return v.isoformat()
    return safe_cell(v)


def _line_row(ln: OrderLine) -> list[Any]:
    row = [_plain(getattr(ln, f)) for _, f in LINE_COLUMNS]
    row[0] = ln.item_index + 1  # 1-based for people
    return row


def not_before(d: date | None) -> str:
    return f"not before {d.isoformat()} (delivery time not stated)" if d else "not stated"


def _order_row(o: DistributorOrder) -> list[Any]:
    return [_plain(v) for v in (
        o.supplier, len(o.lines), o.subtotal_inr, o.delivery_charge_inr if o.delivery_charge_inr is not None else "",
        o.delivery_charge_label, o.total_inr if o.total_inr is not None else "", o.price_basis,
        o.import_duty_badge or "", o.latest_arrival or not_before(o.earliest_arrival),
    )]


def notes(summary: OrderSummary, search_id: str) -> list[str]:
    used = {o.source_name for o in summary.orders}
    out = [
        f"Search {search_id}, exported {datetime.now(UTC):%Y-%m-%d %H:%M} UTC after human approval.",
        f"Grand total INR {summary.grand_total_inr:,.2f} ({summary.grand_total_label}).",
        "Order on each distributor's own site using the product page links. Nothing has been ordered.",
        "Prices and stock are from distributor APIs at 'Fetched at'; check them again before ordering.",
        LIST_PRICE_NOTE,
        f"'{IMPORT_DUTY_BADGE}': the buyer pays import duty on top. Landed cost (if shown) is only your own estimate.",
    ]
    quoted = [ln for o in summary.orders for ln in o.lines if ln.quote_ref]
    if quoted:
        out.append("Quote-file lines: order with that supplier as their quote says (no product page); "
                   "the quote's GST basis and delivery terms were not verified by this tool.")
    alts = [ln for o in summary.orders for ln in o.lines if ln.alternative_for]
    if alts:
        out.append("Alternative parts accepted by you: " + "; ".join(
            f"line {ln.item_index + 1} {ln.mpn} for {ln.alternative_for} ({ln.alternative_verdict})" for ln in alts)
            + ". Pin functions were not checked; check the pinout before ordering.")
    if "mouser" in used:
        out.append("Data from Mouser Electronics (mouser.in).")
    for s in sorted(used):
        if s in PRICE_BASIS:
            out.append(f"{s} price basis source: {PRICE_BASIS[s].source}")
        if s in DELIVERY_CHARGES:
            out.append(f"{s} delivery charge source: {DELIVERY_CHARGES[s].source}")
    return [safe_cell(n) for n in out]


def to_csv(summary: OrderSummary, search_id: str) -> bytes:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Order lines"])
    w.writerow([c for c, _ in LINE_COLUMNS])
    for o in summary.orders:
        for ln in o.lines:
            w.writerow(_line_row(ln))
    w.writerow([])
    w.writerow(["By distributor"])
    w.writerow(ORDER_COLUMNS)
    for o in summary.orders:
        w.writerow(_order_row(o))
    w.writerow([])
    w.writerow(["Not filled"])
    w.writerow(["Line", "MPN", "Qty", "Reason"])
    for u in summary.unfilled:
        w.writerow([u.item_index + 1, safe_cell(u.mpn), u.qty, safe_cell(u.reason)])
    w.writerow([])
    for n in notes(summary, search_id):
        w.writerow([n])
    return buf.getvalue().encode("utf-8-sig")  # BOM so Excel shows the rupee sign correctly


def to_xlsx(summary: OrderSummary, search_id: str) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()
    ws = wb.active
    ws.title = "Order lines"
    ws.append([c for c, _ in LINE_COLUMNS])
    url_col = [f for _, f in LINE_COLUMNS].index("product_url") + 1
    for o in summary.orders:
        for ln in o.lines:
            ws.append(_line_row(ln))
            if ln.product_url and ln.product_url.startswith("https://"):
                c = ws.cell(row=ws.max_row, column=url_col)
                c.hyperlink, c.font = ln.product_url, Font(color="0563C1", underline="single")
    ws2 = wb.create_sheet("By distributor")
    ws2.append(ORDER_COLUMNS)
    for o in summary.orders:
        ws2.append(_order_row(o))
    ws2.append([])
    ws2.append(["Goods subtotal INR", summary.goods_subtotal_inr])
    ws2.append(["Verified delivery charges INR", summary.delivery_charges_inr])
    ws2.append(["Grand total INR", summary.grand_total_inr, safe_cell(summary.grand_total_label)])
    ws3 = wb.create_sheet("Not filled")
    ws3.append(["Line", "MPN", "Qty", "Reason"])
    for u in summary.unfilled:
        ws3.append([u.item_index + 1, safe_cell(u.mpn), u.qty, safe_cell(u.reason)])
    ws4 = wb.create_sheet("Notes & sources")
    for n in notes(summary, search_id):
        ws4.append([n])
    for sheet in wb.worksheets:
        for cell in sheet[1]:
            cell.font = Font(bold=True)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
