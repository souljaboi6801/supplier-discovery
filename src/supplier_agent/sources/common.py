"""Small helpers shared by all provider parsers."""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from typing import Any


def normalise_mpn(mpn: str) -> str:
    """'  stm32f103 c8t6 ' -> 'STM32F103C8T6'.

    Trailing dots are dropped: element14 marks duplicate listings as 'LM358DR2G.'.
    """
    return re.sub(r"\s+", "", mpn).upper().rstrip(".")


def first_int(value: Any) -> int | None:
    """First integer in a value: '60300 In Stock' -> 60300, '1,234' -> 1234."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    m = re.search(r"\d[\d,]*", str(value))
    return int(m.group().replace(",", "")) if m else None


def positive_int(value: Any) -> int | None:
    """Like first_int, but 0 means 'unknown' -> None."""
    n = first_int(value)
    return n if n else None


def to_decimal(value: Any) -> Decimal | None:
    """Exact Decimal from a float/int/str ('₹1,234.50' -> Decimal('1234.50'))."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return Decimal(str(value))
    text = re.sub(r"[^\d.]", "", str(value).replace(",", ""))
    try:
        return Decimal(text) if text else None
    except InvalidOperation:
        return None


def pick_matches(query: str, items: list[dict[str, Any]], mpn_of) -> tuple[list[dict[str, Any]], bool]:
    """Exact MPN matches if any, else all items. Returns (items, is_exact)."""
    exact = [i for i in items if normalise_mpn(mpn_of(i) or "") == query]
    return (exact, True) if exact else (items, False)
