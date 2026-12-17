"""Quantity and price-break maths. Pure functions, no I/O."""

from __future__ import annotations

import math
from decimal import ROUND_HALF_UP, Decimal

from supplier_agent.models import PriceBreak

PAISA = Decimal("0.01")


def order_quantity(qty: int, moq: int | None, multiple: int | None, breaks: list[PriceBreak]) -> int:
    """Smallest quantity the distributor will actually sell that covers `qty`.

    Raised to the MOQ and to the first price break, then rounded up to the
    order multiple.
    """
    q = max(qty, moq or 1)
    if breaks:
        q = max(q, min(b.qty for b in breaks))
    if multiple and multiple > 1:
        q = math.ceil(q / multiple) * multiple
    return q


def unit_price_at(breaks: list[PriceBreak], qty: int) -> PriceBreak | None:
    """The price break that applies at `qty` (largest break quantity <= qty)."""
    applicable = [b for b in breaks if b.qty <= qty]
    return max(applicable, key=lambda b: b.qty) if applicable else None


def money(value: Decimal) -> Decimal:
    return value.quantize(PAISA, rounding=ROUND_HALF_UP)
