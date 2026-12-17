"""parse_request: free text -> SearchRequest.

The LLM only *reads* the text. Code then checks every value against the text:
an MPN or quantity that is not literally in the user's message is dropped.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from typing import Protocol

from pydantic import BaseModel, Field

from supplier_agent.models import RequestItem, SearchRequest
from supplier_agent.sources.common import normalise_mpn

MAX_DEADLINE_DAYS = 730


class ParsedItem(BaseModel):
    mpn: str = Field(description="Manufacturer part number exactly as written by the user")
    qty: int = Field(description="Quantity in pieces as a whole number; expand shorthand like 1k -> 1000")
    manufacturer: str | None = Field(description="Manufacturer, only if the user named one, else null")


class ParsedRequest(BaseModel):
    items: list[ParsedItem]
    deadline: str | None = Field(description="Date the parts are needed by, YYYY-MM-DD, else null")


class StructuredLLM(Protocol):
    async def structured(self, schema, messages, max_tokens: int = ...): ...


SYSTEM = """You extract an electronic-components purchase request from the user's message.
Return every part the user asks for with its manufacturer part number (MPN) copied exactly
as written, the quantity, and the manufacturer only if the user names one.
Quantities are whole numbers of pieces: expand shorthand, so "1k" = 1000, "2.5k" = 2500, "1,000" = 1000.
If the user gives a date or a relative deadline, convert it to YYYY-MM-DD using today's date: {today}.
Do not invent parts, quantities or dates. If something is missing, leave it out or use null."""


async def parse_free_text(llm: StructuredLLM, text: str, today: date) -> tuple[SearchRequest | None, list[str]]:
    parsed: ParsedRequest = await llm.structured(
        ParsedRequest,
        [("system", SYSTEM.format(today=today.isoformat())), ("user", text)],
        max_tokens=1500,
    )
    return validate_parsed(text, parsed, today)


def quantities_in(text: str) -> set[int]:
    """Every quantity literally present: '1,000', '1000', '2.5k', '3K', '10 pcs'."""
    found: set[int] = set()
    for m in re.finditer(r"(?<![\w.])(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*([kK])?(?![\w])", text):
        number, k = m.group(1).replace(",", ""), m.group(2)
        value = float(number) * (1000 if k else 1)
        if value.is_integer():
            found.add(int(value))
    # numbers glued to unit words like "100pcs" / "100x"
    for m in re.finditer(r"(\d+)\s*(?:pcs|pc|units|nos|x)\b", text, re.IGNORECASE):
        found.add(int(m.group(1)))
    return found


def validate_parsed(text: str, parsed: ParsedRequest, today: date) -> tuple[SearchRequest | None, list[str]]:
    notes: list[str] = []
    haystack = normalise_mpn(text)
    qtys = quantities_in(text)
    items: list[RequestItem] = []

    for p in parsed.items:
        mpn = p.mpn.strip()
        if not mpn or normalise_mpn(mpn) not in haystack:
            notes.append(f"Dropped part '{mpn}': not found in your message")
            continue
        if p.qty <= 0 or p.qty not in qtys:
            notes.append(f"Dropped {mpn}: quantity {p.qty} is not in your message")
            continue
        maker = p.manufacturer
        if maker and maker.lower() not in text.lower():
            notes.append(f"Ignored manufacturer '{maker}' for {mpn}: not in your message")
            maker = None
        items.append(RequestItem(mpn=mpn, qty=p.qty, manufacturer=maker))

    deadline = None
    if parsed.deadline:
        try:
            d = date.fromisoformat(parsed.deadline)
        except ValueError:
            notes.append(f"Ignored deadline '{parsed.deadline}': not a date")
        else:
            if today <= d <= today + timedelta(days=MAX_DEADLINE_DAYS):
                deadline = d
            else:
                notes.append(f"Ignored deadline {d.isoformat()}: in the past or too far ahead")

    if not items:
        notes.append("No valid part number with a quantity was found")
        return None, notes
    return SearchRequest(items=items, deadline=deadline), notes
