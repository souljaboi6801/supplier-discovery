from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from supplier_agent.models import PriceBreak, RequestItem, SupplierRecord
from supplier_agent.pricing import order_quantity, unit_price_at
from supplier_agent.ranking import rank_offers, same_manufacturer
from supplier_agent.sources import digikey, element14, mouser
from tests.conftest import load_fixture

NOW = datetime(2026, 12, 17, tzinfo=UTC)
TODAY = date(2026, 12, 17)
INR = {"INR": Decimal(1)}


def pb(*pairs, cur="INR"):
    return [PriceBreak(qty=q, unit_price=Decimal(p), currency=cur) for q, p in pairs]


def rec(**kw) -> SupplierRecord:
    base = {
        "supplier_name": "X", "distributor_type": "authorized", "mpn": "PART1", "manufacturer": "Acme",
        "price_breaks": pb((1, "10"), (10, "8"), (100, "5")), "stock_qty": 1000, "moq": 1,
        "lead_time_days": 70, "source_tier": 1, "source_name": "x", "supplier_part_number": "sku", "fetched_at": NOW,
    }
    return SupplierRecord(**{**base, **kw})


# ---------------------------------------------------------------- pricing


@pytest.mark.parametrize(
    "qty,moq,mult,expected",
    [(7, 1, 1, 7), (7, 10, 1, 10), (7, 1, 5, 10), (12, 5, 5, 15), (3, None, None, 3)],
)
def test_order_quantity(qty, moq, mult, expected):
    assert order_quantity(qty, moq, mult, pb((1, "1"))) == expected


def test_order_quantity_raised_to_first_break():
    assert order_quantity(2, 1, 1, pb((5, "1"), (10, "0.9"))) == 5


def test_unit_price_at_picks_largest_break_not_above_qty():
    breaks = pb((1, "10"), (10, "8"), (100, "5"))
    assert unit_price_at(breaks, 9).unit_price == Decimal(10)
    assert unit_price_at(breaks, 10).unit_price == Decimal(8)
    assert unit_price_at(breaks, 5000).unit_price == Decimal(5)
    assert unit_price_at(pb((5, "1")), 2) is None


@pytest.mark.parametrize(
    "a,b",
    [
        ("Texas Instruments", "TEXAS INSTRUMENTS"), ("TI", "Texas Instruments"), ("ST", "STMICROELECTRONICS"),
        ("STMicro", "STMicroelectronics"), ("ADI", "Analog Devices Inc."), ("Maxim", "Analog Devices"),
        ("ON Semi", "onsemi"), ("onsemi", "ON Semiconductor"), ("Atmel", "Microchip Technology"),
        ("Diodes Inc.", "DIODES INC."), ("Espressif", "Espressif Systems"),
    ],
)
def test_same_manufacturer(a, b):
    assert same_manufacturer(a, b)


@pytest.mark.parametrize(
    "a,b", [("Texas Instruments", "GOODWORK"), ("TI", "Littelfuse"), ("ST", "Microchip"), ("ON", "Nexperia"), (None, "x")]
)
def test_different_manufacturer(a, b):
    assert not same_manufacturer(a, b)


# ---------------------------------------------------------------- ranking rules


def test_price_break_and_total_computed_in_code():
    [o] = rank_offers([rec()], RequestItem(mpn="PART1", qty=50), INR, today=TODAY)
    assert o.order_qty == 50
    assert o.record.unit_price_at_qty == Decimal(8)
    assert o.record.total_inr_at_qty == Decimal("400.00")
    assert o.eligible and o.rank == 1 and o.score == 1.0


def test_fx_conversion():
    r = rec(price_breaks=pb((1, "2.00"), cur="USD"))
    [o] = rank_offers([r], RequestItem(mpn="PART1", qty=3), {"INR": Decimal(1), "USD": Decimal("85.5")}, today=TODAY)
    assert o.record.total_inr_at_qty == Decimal("513.00")
    assert o.fx_rate_to_inr == Decimal("85.5")


def test_missing_fx_rate_is_ineligible():
    r = rec(price_breaks=pb((1, "2"), cur="GBP"))
    [o] = rank_offers([r], RequestItem(mpn="PART1", qty=1), INR, today=TODAY)
    assert not o.eligible and "Cannot convert GBP" in o.reasons[0]


def test_moq_raises_quantity_with_reason_not_rejection():
    [o] = rank_offers([rec(moq=100)], RequestItem(mpn="PART1", qty=10), INR, today=TODAY)
    assert o.eligible and o.order_qty == 100
    assert o.record.total_inr_at_qty == Decimal("500.00")
    assert any("Must order 100 (MOQ 100)" in r for r in o.reasons)


def test_stock_shortage_vs_deadline():
    short = rec(stock_qty=5, lead_time_days=30)
    item = RequestItem(mpn="PART1", qty=10)
    [ok] = rank_offers([short], item, INR, deadline=date(2027, 2, 1), today=TODAY)
    assert ok.eligible and any("Backorder" in r for r in ok.reasons)
    [late] = rank_offers([short], item, INR, deadline=date(2026, 12, 31), today=TODAY)
    assert not late.eligible and any("misses deadline" in r for r in late.reasons)
    [unknown] = rank_offers([short.model_copy(update={"lead_time_days": None})], item, INR, today=TODAY)
    assert not unknown.eligible


def test_no_price_and_variant_and_manufacturer_rejected():
    item = RequestItem(mpn="PART1", qty=1, manufacturer="Acme")
    offers = rank_offers(
        [rec(price_breaks=[]), rec(confidence=0.5, mpn="PART1X"), rec(manufacturer="Other Co")], item, INR, today=TODAY
    )
    assert not any(o.eligible for o in offers)
    text = " | ".join(r for o in offers for r in o.reasons)
    assert "No price" in text and "Not an exact match" in text and "Other Co is not Acme" in text


def test_authorized_first_then_cost_then_stock():
    cheap_unknown = rec(distributor_type="unknown", price_breaks=pb((1, "1")), supplier_part_number="a")
    authorized = rec(price_breaks=pb((1, "10")), supplier_part_number="b")
    more_stock = rec(price_breaks=pb((1, "10")), stock_qty=5000, supplier_part_number="c")
    backorder = rec(price_breaks=pb((1, "9.5")), stock_qty=0, supplier_part_number="d")  # 9.5 * 1.10 > 10
    offers = rank_offers(
        [cheap_unknown, authorized, more_stock, backorder], RequestItem(mpn="PART1", qty=1), INR, today=TODAY
    )
    assert [o.record.supplier_part_number for o in offers] == ["c", "b", "d", "a"]
    assert [o.rank for o in offers] == [1, 2, 3, 4]
    assert offers[3].score == 1.0  # cheapest overall, but ranked last
    assert offers[0].score == pytest.approx(1.25 / 10)  # vs cheapest effective cost (1 x 1.25)


# ---------------------------------------------------------------- real recorded offers


def recorded(mpn: str):
    m = {"NE555P": "ne555p", "STM32F103C8T6": "stm32f103c8t6"}[mpn]
    return (
        mouser.parse_search_response(mpn, load_fixture("mouser", m), NOW)
        + digikey.parse_keyword_response(mpn, load_fixture("digikey", f"kw_{m}"), NOW)
        + element14.parse_search_response(mpn, load_fixture("element14", m), "in.element14.com", NOW)
    )


def test_real_ne555p_goodwork_marketplace_not_first():
    offers = rank_offers(recorded("NE555P"), RequestItem(mpn="NE555P", qty=100), INR, today=TODAY)
    goodwork = next(o for o in offers if o.record.manufacturer == "GOODWORK")
    authorized = [o for o in offers if o.eligible and o.record.distributor_type == "authorized"]
    assert authorized and all(o.rank < goodwork.rank for o in authorized)
    assert goodwork.score == 1.0  # it IS the cheapest...
    assert any("not an authorized distributor" in r for r in goodwork.reasons)  # ...with a warning


def test_real_ne555p_naming_manufacturer_excludes_goodwork():
    item = RequestItem(mpn="NE555P", qty=100, manufacturer="Texas Instruments")
    offers = rank_offers(recorded("NE555P"), item, INR, today=TODAY)
    eligible = [o for o in offers if o.eligible]
    assert eligible and all("texas" in o.record.manufacturer.lower() for o in eligible)


def test_real_stm32_mouser_out_of_stock_misses_deadline():
    item = RequestItem(mpn="STM32F103C8T6", qty=100)
    offers = rank_offers(recorded("STM32F103C8T6"), item, INR, deadline=date(2027, 1, 31), today=TODAY)
    by_src = {o.record.source_name: o for o in offers}
    assert not by_src["mouser"].eligible  # 0 stock, 280-day lead time
    assert by_src["digikey"].eligible and by_src["element14"].eligible
    best = offers[0]
    assert best.rank == 1 and best.record.total_inr_at_qty == min(
        o.record.total_inr_at_qty for o in offers if o.eligible
    )


# ---------------------------------------------------------------- delivery time + GST (terms.py)


def e14_uk(**kw):
    return rec(source_name="element14", supplier_name="element14", country="GB", **kw)


def test_in_stock_but_delivery_misses_deadline():
    # Thu 2026-12-17 + 4-6 business days (UK stock) -> earliest Wed 12-23, latest Fri 12-25
    item = RequestItem(mpn="PART1", qty=10)
    [late] = rank_offers([e14_uk()], item, INR, deadline=date(2026, 12, 22), today=TODAY)
    assert not late.eligible and "Arrives after deadline" in late.reasons[-1]
    [tight] = rank_offers([e14_uk()], item, INR, deadline=date(2026, 12, 24), today=TODAY)
    assert tight.eligible and any("May arrive after deadline" in r for r in tight.reasons)
    [ok] = rank_offers([e14_uk()], item, INR, deadline=date(2027, 1, 31), today=TODAY)
    assert ok.eligible and ok.reasons == []
    assert ok.delivery_label == "4-6 business days (UK stock)" and ok.latest_arrival == date(2026, 12, 25)


def test_backorder_adds_lead_time_and_delivery():
    item = RequestItem(mpn="PART1", qty=10)
    short = e14_uk(stock_qty=0, lead_time_days=30)  # 12-17 + 30 = 01-16 (Sat) + 4..6 business days
    [o] = rank_offers([short], item, INR, deadline=date(2027, 1, 31), today=TODAY)
    assert o.eligible and o.latest_arrival == date(2027, 1, 25)  # Sat 01-16 + 6 business days = Mon 01-25
    [o2] = rank_offers([short], item, INR, deadline=date(2027, 1, 20), today=TODAY)
    assert not o2.eligible


def test_unknown_delivery_is_said_not_guessed():
    mouser = rec(source_name="mouser", supplier_name="Mouser Electronics", country="US")
    [o] = rank_offers([mouser], RequestItem(mpn="PART1", qty=1), INR, deadline=date(2027, 1, 31), today=TODAY)
    assert o.eligible and o.delivery_label is None and o.latest_arrival is None
    assert any("Delivery time to India not stated by Mouser" in r for r in o.reasons)
    [o2] = rank_offers([mouser], RequestItem(mpn="PART1", qty=1), INR, today=TODAY)  # no deadline: no noise
    assert o2.reasons == []


@pytest.mark.parametrize(
    "source,dtype,label,incl",
    [
        ("mouser", "authorized", "excl. GST and import duty", False),
        ("digikey", "authorized", "excl. GST and import duty", False),
        ("element14", "authorized", "excl. GST", False),
        ("digikey", "unknown", "GST basis not stated", None),  # Marketplace seller
    ],
)
def test_every_offer_has_a_gst_label(source, dtype, label, incl):
    [o] = rank_offers([rec(source_name=source, distributor_type=dtype)], RequestItem(mpn="PART1", qty=1), INR, today=TODAY)
    assert (o.price_basis, o.prices_include_gst) == (label, incl)


def test_add_business_days_skips_weekend():
    from supplier_agent.terms import add_days

    assert add_days(date(2026, 12, 18), 1, True) == date(2026, 12, 21)  # Fri + 1 -> Mon
    assert add_days(date(2026, 12, 18), 1, False) == date(2026, 12, 19)


# ---------------------------------------------------------------- import duty badge + landed estimate


def test_duty_badge_only_where_buyer_pays_duty():
    item = RequestItem(mpn="PART1", qty=1)
    badges = {
        src: rank_offers([rec(source_name=src)], item, INR, today=TODAY)[0].import_duty_badge
        for src in ("mouser", "digikey", "element14")
    }
    assert badges == {"mouser": "+ import duty at delivery", "digikey": "+ import duty at delivery", "element14": None}


def test_landed_estimate_off_by_default():
    [o] = rank_offers([rec(source_name="mouser")], RequestItem(mpn="PART1", qty=50), INR, today=TODAY)
    assert o.est_landed_inr is None and o.est_landed_label is None


def test_landed_estimate_is_separate_and_does_not_change_ranking():
    item = RequestItem(mpn="PART1", qty=50)  # 50 x 8 = 400
    mouser = rec(source_name="mouser", supplier_part_number="m", price_breaks=pb((1, "7.9")))  # 395 -> 434.50
    e14 = rec(source_name="element14", supplier_part_number="e", country="GB", price_breaks=pb((1, "8")))  # 400
    without = rank_offers([mouser, e14], item, INR, today=TODAY)
    with_duty = rank_offers([mouser, e14], item, INR, today=TODAY, duty_pct=Decimal(10))
    assert [o.record.supplier_part_number for o in without] == [o.record.supplier_part_number for o in with_duty]
    m, e = with_duty
    assert m.record.supplier_part_number == "m"  # still #1 on source price, though landed is higher
    assert m.est_landed_inr == Decimal("434.50") and "your 10% import duty estimate" in m.est_landed_label
    assert e.est_landed_inr == Decimal("400.00") and "no import duty" in e.est_landed_label
    assert m.record.total_inr_at_qty == Decimal("395.00")  # source total untouched


def test_landed_estimate_none_when_duty_basis_unknown():
    mkt = rec(source_name="digikey", distributor_type="unknown")
    [o] = rank_offers([mkt], RequestItem(mpn="PART1", qty=1), INR, today=TODAY, duty_pct=Decimal(10))
    assert o.import_duty_badge is None and o.est_landed_inr is None


def test_duty_pct_bounds():
    from supplier_agent.models import SearchRequest

    with pytest.raises(ValueError):
        SearchRequest(items=[RequestItem(mpn="X", qty=1)], import_duty_pct=Decimal(150))


def test_element14_sg_stock_delivery_is_cited():
    sg = rec(source_name="element14", supplier_name="element14", country="SG")
    [o] = rank_offers([sg], RequestItem(mpn="PART1", qty=10), INR, today=TODAY)
    # Thu 12-17 + 3..5 business days -> Tue 12-22 .. Thu 12-24
    assert o.delivery_label == "3-5 business days (SG stock)"
    assert (o.earliest_arrival, o.latest_arrival) == (date(2026, 12, 22), date(2026, 12, 24))


def test_backorder_without_warehouse_gives_only_a_lower_bound():
    # element14 out of stock: the API has no warehouse breakdown -> country None -> delivery time unknown
    bo = rec(source_name="element14", supplier_name="element14", country=None, stock_qty=0, lead_time_days=30)
    item = RequestItem(mpn="PART1", qty=10)
    [o] = rank_offers([bo], item, INR, deadline=date(2027, 1, 31), today=TODAY)
    assert o.eligible and o.delivery_label is None and o.latest_arrival is None
    assert o.earliest_arrival == date(2027, 1, 16)  # today + lead time, nothing guessed on top
    assert any("Arrives no earlier than 2027-01-16" in r for r in o.reasons)
    [late] = rank_offers([bo], item, INR, deadline=date(2027, 1, 10), today=TODAY)
    assert not late.eligible


def test_element14_us_stock_delivery_is_cited():
    us = rec(source_name="element14", supplier_name="element14", country="US")
    [o] = rank_offers([us], RequestItem(mpn="PART1", qty=10), INR, today=TODAY)
    assert o.delivery_label == "5-7 business days (US stock)" and o.latest_arrival == date(2026, 12, 28)
