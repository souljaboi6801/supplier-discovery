"""Pure helpers: API responses -> table rows and review choices (no Streamlit here, so they are unit-tested).

Every number shown is copied from the API response as a string; the UI computes nothing.
"""

from __future__ import annotations

from typing import Any

STATUS = {
    "queued": "Queued",
    "running": "Searching distributors…",
    "awaiting_review": "Waiting for your review",
    "approved": "Approved",
    "rejected": "Rejected",
    "failed": "Failed",
}
DONE = {"awaiting_review", "approved", "rejected", "failed"}


def inr(v: Any) -> str:
    if v in (None, ""):
        return "—"
    try:
        return f"₹{float(v):,.2f}"
    except (TypeError, ValueError):
        return str(v)


def offer_row(o: dict[str, Any]) -> dict[str, Any]:
    r = o["record"]
    return {
        "Rank": o.get("rank") or "—",
        "Supplier": r["supplier_name"],
        "Authorized": "yes" if r.get("distributor_type") == "authorized" else "NO",
        "Total (INR)": inr(r.get("total_inr_at_qty")),
        "Unit price": f"{r.get('unit_price_at_qty')} {r['price_breaks'][0]['currency']}"
        if r.get("unit_price_at_qty") is not None and r.get("price_breaks") else "—",
        "Order qty": o.get("order_qty"),
        "Stock": r.get("stock_qty") if r.get("stock_qty") is not None else "unknown",
        "Delivery": o.get("delivery_label") or "not stated",
        "Latest arrival": o.get("latest_arrival") or (f"not before {o['earliest_arrival']}" if o.get("earliest_arrival")
                                                     else "—"),
        "Price basis": o.get("price_basis") + (f" [{o['import_duty_badge']}]" if o.get("import_duty_badge") else ""),
        "Source": f"{r['source_name']} (tier {r['source_tier']})",
        "Why / watch out": "; ".join(o.get("reasons") or []),
    }


def offer_rows(result: dict[str, Any], eligible_only: bool = False) -> list[dict[str, Any]]:
    return [offer_row(o) for o in result.get("offers", []) if o.get("eligible") or not eligible_only]


def choice_label(o: dict[str, Any]) -> str:
    r = o["record"]
    return f"#{o.get('rank')} {r['supplier_name']} — {inr(r.get('total_inr_at_qty'))} ({o['offer_id']})"


def choices(index: int, result: dict[str, Any], alternatives: list[dict[str, Any]]) -> list[tuple[str, str | None]]:
    """Options for one line at review. None = 'use the best offer of the part you asked for' (the API default).
    Alternatives are listed separately and labelled; one is used only if picked (never the default)."""
    eligible = [o for o in result.get("offers", []) if o.get("eligible")]
    opts: list[tuple[str, str | None]] = []
    if eligible:
        opts.append((f"Best offer: {choice_label(eligible[0])}", None))
        opts += [(choice_label(o), o["offer_id"]) for o in eligible[1:]]
    else:
        opts.append(("No deliverable offer: leave this line unfilled", None))
    for a in alternatives:
        if a["item_index"] != index:
            continue
        cand = a["candidate"]
        for o in a["result"].get("offers", []):
            if o.get("eligible"):
                opts.append((f"ALTERNATIVE {cand['mpn']} ({cand['verdict'].replace('_', '-')}): {choice_label(o)}",
                             o["offer_id"]))
    return opts


def selections(picked: dict[int, str | None]) -> dict[int, str]:
    return {i: oid for i, oid in picked.items() if oid}


def link_rows(links: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{
        "Line": ln["item_index"] + 1,
        "MPN": ln["mpn"] + (f" (alternative for {ln['alternative_for']}, {ln['alternative_verdict']})"
                            if ln.get("alternative_for") else ""),
        "Supplier": ln["supplier"],
        "Order qty": ln["order_qty"],
        "Total (INR)": inr(ln.get("total_inr")),
        "Price basis": ln.get("price_basis"),
        "Delivery": ln.get("delivery") or "not stated",
        "Order here": ln.get("url") or ln.get("source") or "see quote",
    } for ln in links]


def history_label(row: dict[str, Any]) -> str:
    what = ", ".join(row.get("items") or []) or row.get("bom_file") or (row.get("query") or "")[:50] or "search"
    when = (row.get("created_at") or "")[:16].replace("T", " ")
    return f"{when}  {what}  [{STATUS.get(row['status'], row['status'])}]"
