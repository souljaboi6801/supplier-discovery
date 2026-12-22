"""Distributor terms that the APIs do NOT return: tax basis of prices and delivery time.

Every entry cites the distributor page it came from and when it was checked.
Unknown stays unknown (None): code never fills a gap with a guess (CLAUDE.md rule 1).
Re-check these pages when they are older than a few months.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal


@dataclass(frozen=True)
class PriceBasis:
    includes_gst: bool | None  # None = not stated by the distributor
    label: str  # shown next to every price, e.g. "excl. GST"
    import_duty_extra: bool | None  # True: buyer pays import duty on top (badge); None = not stated
    source: str
    checked: date


@dataclass(frozen=True)
class Delivery:
    min_days: int
    max_days: int
    business_days: bool  # True: skip Sat/Sun when counting
    label: str
    source: str
    checked: date


CHECKED = date(2026, 12, 17)
CHECKED_SG = date(2026, 12, 21)

PRICE_BASIS: dict[str, PriceBasis] = {
    "mouser": PriceBasis(
        includes_gst=False,
        label="excl. GST and import duty",
        import_duty_extra=True,
        source="https://www.mouser.in/saleterms/ (prices exclusive of taxes; GST/duty added at checkout or on delivery)",
        checked=CHECKED,
    ),
    "digikey": PriceBasis(
        includes_gst=False,
        label="excl. GST and import duty",
        import_duty_extra=True,
        source="https://www.digikey.in/en/terms-and-conditions (prices exclude duties/taxes; due at delivery)",
        checked=CHECKED,
    ),
    "element14": PriceBasis(
        includes_gst=False,
        label="excl. GST",
        # INFERRED, not stated outright: invoiced in INR by element14 India Pvt Ltd (the importer), and
        # its terms add taxes + transport/handling only. Confirm at checkout; set None if that is wrong.
        import_duty_extra=False,
        source="https://in.element14.com/terms-and-conditions (prices exclusive of taxes)",
        checked=CHECKED,
    ),
}
UNKNOWN_BASIS = PriceBasis(None, "GST basis not stated", None, "no source", CHECKED)
IMPORT_DUTY_BADGE = "+ import duty at delivery"
# Shown with every price list (CLI, API, export). The APIs return public, logged-out list prices; a logged-in
# distributor account can show its own price list (seen on digikey.in, 2026-12-22 spot-check).
LIST_PRICE_NOTE = "Prices are public list prices (excl. GST). Your distributor account may show different pricing."

# (source_name, ship-from country) -> delivery time to India for IN-STOCK items
DELIVERY: dict[tuple[str, str | None], Delivery] = {
    ("element14", "GB"): Delivery(
        4, 6, True, "4-6 business days (UK stock)",
        "in.element14.com product page, e.g. /dp/3006909: 'Delivery in 4-6 Business Days (UK stock)'", CHECKED,
    ),
    ("element14", "SG"): Delivery(
        3, 5, True, "3-5 business days (SG stock)",
        "in.element14.com product page /dp/3129604: 'Delivery in 3-5 Business Days (SG stock)'", CHECKED_SG,
    ),
    ("element14", "US"): Delivery(
        5, 7, True, "5-7 business days (US stock)",
        "in.element14.com product page /dp/2695348: 'Delivery in 5-7 Business Days (US stock)'", CHECKED_SG,
    ),
    # element14 backorders: the API gives no warehouse breakdown, so the ship-from country (and the
    # delivery time) is unknown. ranking.py then shows only 'not before today + lead time'.
    ("digikey", "US"): Delivery(
        4, 4, True, "about 4 days from the US; customs can add time",
        "https://www.digikey.in/en/help-support/delivery-information/delivery-time-and-cost "
        "('Most packages to India arrive in 4 days'); counted as business days to be safe", CHECKED,
    ),
    # Mouser: not stated ("Can Dispatch Immediately" only) -> unknown
}


def price_basis(source_name: str, distributor_type: str = "authorized") -> PriceBasis:
    if distributor_type != "authorized":
        return UNKNOWN_BASIS  # marketplace sellers set their own terms
    return PRICE_BASIS.get(source_name, UNKNOWN_BASIS)


def delivery(source_name: str, country: str | None, distributor_type: str = "authorized") -> Delivery | None:
    if distributor_type != "authorized":
        return None
    return DELIVERY.get((source_name, country))


def add_days(start: date, days: int, business: bool) -> date:
    if not business:
        return start + timedelta(days=days)
    d, left = start, days
    while left > 0:
        d += timedelta(days=1)
        if d.weekday() < 5:
            left -= 1
    return d


# ---------------------------------------------------------------- delivery charges (per order, per distributor)


@dataclass(frozen=True)
class DeliveryCharge:
    charge_inr: Decimal
    free_from_inr: Decimal | None  # order subtotal (excl. GST) at or above which delivery is free; None = never
    label: str
    source: str
    checked: date


DELIVERY_CHARGES: dict[str, DeliveryCharge] = {
    "element14": DeliveryCharge(
        Decimal(200), Decimal(7000), "Rs.200 below Rs.7,000, free from Rs.7,000",
        "https://in.element14.com/terms-and-conditions, section 7 'Standard delivery': 'delivery charge of "
        "Rs.200/- for orders below Rs.7,000/-' (the same sentence also says 'three hundred' in words)",
        CHECKED,
    ),
    "digikey": DeliveryCharge(
        Decimal(1200), Decimal(7000), "Rs.1,200 below Rs.7,000, free from Rs.7,000 (INR orders)",
        "https://www.digikey.in/en/help-support/delivery-information/delivery-time-and-cost",
        CHECKED,
    ),
    "mouser": DeliveryCharge(
        Decimal(1200), None, "Rs.1,200 flat rate (DHL)",
        "https://www.mouser.in/en/new-customers/ ('Rs.1200 OR $20 USD FLAT-RATE SHIPPING for DHL Delivery'; "
        "no free-delivery threshold stated)",
        CHECKED,
    ),
}
NOT_VERIFIED = "delivery charge not verified"


def delivery_charge(source_name: str, subtotal_inr: Decimal, distributor_type: str = "authorized"):
    """(charge in INR or None, label). None = no verified source page: never guessed."""
    rule = DELIVERY_CHARGES.get(source_name) if distributor_type == "authorized" else None
    if rule is None:
        return None, NOT_VERIFIED
    if rule.free_from_inr is not None and subtotal_inr >= rule.free_from_inr:
        return Decimal(0), f"free ({rule.label})"
    return rule.charge_inr, rule.label
