"""Rank offers for one request item. Code only, never the LLM.

Eligible when:
  - exact MPN match (variants are a different part)
  - manufacturer matches, if the request names one
  - has a price, convertible to INR
  - enough stock now, or a known lead time that fits the deadline (or no deadline)

MOQ / order multiples are NOT a hard filter: the order quantity is raised and
the total cost shows the effect, with a reason attached.

Order: authorized distributors always before non-authorized sellers (a much
cheaper unauthorized offer is a counterfeit risk, not a bargain). Within each
group: effective cost = total INR x (1 + penalties), lowest first; ties: more stock.
Penalties: backorder (+10%); non-authorized (+15/25%) only orders them among themselves.
Score = cheapest eligible effective cost / this offer's (1.0 = cheapest overall).
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from decimal import Decimal

from supplier_agent.models import RankedOffer, RequestItem, SupplierRecord
from supplier_agent.pricing import money, order_quantity, unit_price_at
from supplier_agent.terms import IMPORT_DUTY_BADGE, add_days, delivery, price_basis

PENALTY = {"unknown": Decimal("0.25"), "broker": Decimal("0.15"), "backorder": Decimal("0.10")}


# Common short names / old names -> canonical key. Short names match ONLY via this table.
MANUFACTURER_ALIASES = {
    "ti": "texasinstruments", "texasinstruments": "texasinstruments", "nationalsemiconductor": "texasinstruments",
    "st": "stmicroelectronics", "stm": "stmicroelectronics", "stmicro": "stmicroelectronics",
    "stmicroelectronics": "stmicroelectronics",
    "adi": "analogdevices", "analogdevices": "analogdevices", "analogdevicesinc": "analogdevices",
    "lineartechnology": "analogdevices", "maxim": "analogdevices", "maximintegrated": "analogdevices",
    "on": "onsemi", "onsemi": "onsemi", "onsemiconductor": "onsemi", "fairchild": "onsemi",
    "fairchildsemiconductor": "onsemi",
    "microchip": "microchip", "microchiptechnology": "microchip", "atmel": "microchip",
    "nxp": "nxp", "nxpsemiconductors": "nxp", "nxpusainc": "nxp", "freescale": "nxp",
    "infineon": "infineon", "infineontechnologies": "infineon", "ir": "infineon", "internationalrectifier": "infineon",
    "cypress": "infineon", "cypresssemiconductor": "infineon",
    "renesas": "renesas", "renesaselectronics": "renesas", "intersil": "renesas", "idt": "renesas",
    "diodes": "diodes", "diodesinc": "diodes", "diodesincorporated": "diodes",
    "nexperia": "nexperia", "vishay": "vishay", "rohm": "rohm", "rohmsemiconductor": "rohm",
    "silabs": "siliconlabs", "siliconlabs": "siliconlabs", "siliconlaboratories": "siliconlabs",
    "espressif": "espressif", "espressifsystems": "espressif",
    "xilinx": "amd", "amd": "amd", "amdxilinx": "amd",
}


def _maker_key(name: str) -> str:
    key = re.sub(r"[^a-z0-9]", "", name.lower())
    return MANUFACTURER_ALIASES.get(key, key)


def same_manufacturer(a: str | None, b: str | None) -> bool:
    """'TI' == 'Texas Instruments' == 'TEXAS INSTRUMENTS'; 'STMicro' == 'STMicroelectronics'.

    Substring matching only for names of 5+ characters, so 'TI' never matches 'Littelfuse'.
    """
    if not a or not b:
        return False
    ka, kb = _maker_key(a), _maker_key(b)
    if not ka or not kb:
        return False
    if ka == kb:
        return True
    short, long_ = sorted((ka, kb), key=len)
    return len(short) >= 5 and short in long_


def landed_estimate(total: Decimal | None, duty_extra: bool | None, duty_pct: Decimal | None):
    """User-requested estimate only. None when no % was set, no total, or the duty basis is unknown."""
    if duty_pct is None or total is None or duty_extra is None:
        return None, None
    if not duty_extra:
        return total, "estimate: excl. GST; no import duty on top (distributor sells in India)"
    return money(total * (1 + duty_pct / 100)), f"estimate: excl. GST, incl. your {duty_pct}% import duty estimate"


def evaluate(
    record: SupplierRecord,
    item: RequestItem,
    fx: dict[str, Decimal],
    deadline: date | None,
    today: date,
    duty_pct: Decimal | None = None,
) -> tuple[RankedOffer, Decimal | None]:
    """One offer -> RankedOffer (unranked) and its effective cost for sorting."""
    reasons: list[str] = []
    eligible = True

    def reject(reason: str) -> None:
        nonlocal eligible
        eligible = False
        reasons.append(reason)

    if record.confidence < 1:
        reject(f"Not an exact match: listed as {record.mpn}")
    if item.manufacturer and not same_manufacturer(item.manufacturer, record.manufacturer):
        reject(f"Manufacturer {record.manufacturer or 'unknown'} is not {item.manufacturer}")

    # price at quantity
    q = order_quantity(item.qty, record.moq, record.order_multiple, record.price_breaks)
    brk = unit_price_at(record.price_breaks, q)
    unit = total_inr = rate = None
    if brk is None:
        reject("No price listed")
    else:
        rate = fx.get(brk.currency.upper())
        if rate is None:
            reject(f"Cannot convert {brk.currency} to INR right now")
        else:
            unit = brk.unit_price
            total_inr = money(unit * q * rate)
    if q > item.qty:
        why = []
        if record.moq and record.moq > item.qty:
            why.append(f"MOQ {record.moq}")
        if record.order_multiple and record.order_multiple > 1:
            why.append(f"multiples of {record.order_multiple}")
        if not why:
            why.append("first price break")
        reasons.append(f"Must order {q} ({', '.join(why)})")

    # availability: stock now (or lead time), then delivery time to India (terms.py)
    stock = record.stock_qty or 0
    backorder = False
    deliv = delivery(record.source_name, record.country, record.distributor_type)
    start: date | None = today
    if stock < item.qty:
        lead = record.lead_time_days
        have = f"only {stock} in stock" if record.stock_qty is not None else "stock unknown"
        if lead is None:
            reject(f"Not enough stock ({have}) and no lead time given")
            start = None
        else:
            backorder = True
            start = today + timedelta(days=lead)
            reasons.append(f"Backorder: {have}, {lead}-day lead time")

    latest = earliest = None
    if start is not None:
        earliest = start  # a true lower bound even when the delivery time is not stated
        if deliv is None:
            if deadline and start > deadline:
                reject(f"Lead time misses deadline {deadline.isoformat()}")
            elif deadline:
                reasons.append(f"Delivery time to India not stated by {record.supplier_name}: check before relying on the deadline")
            if backorder:
                reasons.append(f"Arrives no earlier than {start.isoformat()} (lead time; delivery time to India not stated)")
        else:
            earliest = add_days(start, deliv.min_days, deliv.business_days)
            latest = add_days(start, deliv.max_days, deliv.business_days)
            if deadline and earliest > deadline:
                reject(f"Arrives after deadline {deadline.isoformat()} ({'lead time + ' if backorder else ''}delivery {deliv.label})")
            elif deadline and latest > deadline:
                reasons.append(f"May arrive after deadline {deadline.isoformat()} (delivery {deliv.label})")

    penalty = Decimal(0)
    if record.distributor_type in ("unknown", "broker"):
        penalty += PENALTY[record.distributor_type]
        reasons.append(f"Seller is not an authorized distributor ({record.distributor_type})")
    if backorder:
        penalty += PENALTY["backorder"]

    rec = record.model_copy(update={"unit_price_at_qty": unit, "total_inr_at_qty": total_inr})
    basis = price_basis(record.source_name, record.distributor_type)
    landed, landed_label = landed_estimate(total_inr, basis.import_duty_extra, duty_pct)
    offer = RankedOffer(
        record=rec,
        requested_qty=item.qty,
        order_qty=q,
        fx_rate_to_inr=rate,
        price_basis=basis.label,
        prices_include_gst=basis.includes_gst,
        import_duty_badge=IMPORT_DUTY_BADGE if basis.import_duty_extra else None,
        est_landed_inr=landed,
        est_landed_label=landed_label,
        delivery_label=deliv.label if deliv else None,
        delivery_days_max=deliv.max_days if deliv else None,
        latest_arrival=latest,
        earliest_arrival=earliest,
        eligible=eligible,
        reasons=reasons,
    )
    effective = total_inr * (1 + penalty) if (eligible and total_inr is not None) else None
    return offer, effective


def rank_offers(
    records: list[SupplierRecord],
    item: RequestItem,
    fx: dict[str, Decimal],
    deadline: date | None = None,
    today: date | None = None,
    duty_pct: Decimal | None = None,
) -> list[RankedOffer]:
    """Eligible offers first, best first (rank 1..n); then ineligible by total.

    Ranking uses source prices only; `duty_pct` just adds the separate landed-cost estimate.
    """
    today = today or date.today()
    evaluated = [evaluate(r, item, fx, deadline, today, duty_pct) for r in records]

    good = [(o, e) for o, e in evaluated if o.eligible and e is not None]
    good.sort(
        key=lambda oe: (oe[0].record.distributor_type != "authorized", oe[1], -(oe[0].record.stock_qty or 0))
    )
    cheapest = min((e for _, e in good), default=None)
    ranked = []
    for i, (o, e) in enumerate(good, start=1):
        score = float(cheapest / e) if e else 1.0
        ranked.append(o.model_copy(update={"rank": i, "score": round(score, 4)}))

    bad = [o for o, e in evaluated if not (o.eligible and e is not None)]
    bad.sort(key=lambda o: (o.record.total_inr_at_qty is None, o.record.total_inr_at_qty or 0))
    return ranked + bad
