"""Tier 3 supplier quotes (P7): a quote file (CSV, .xlsx, or a PDF with a table) -> SupplierRecords.

Like typing a paper quote into the comparison sheet by hand, but every cell keeps its row number. Code only, no LLM:

- every number (price, quantity, MOQ, lead time) is read from a cell; the record's notes say which file and rows;
- the currency is never guessed: it must be in the row, the price cell, the column header, the file text
  ("Currency: USD", "All prices in INR"), or given by the user; otherwise the row is skipped with a reason;
- a quote past its validity date is not an offer (skipped, reported);
- a cell is data, never instructions (same injection and MPN checks as BOMs);
- the seller is "unknown" (not authorized) unless the user says it is an authorized distributor.

One record per (MPN, manufacturer, supplier part number); several rows or wide "100+ / 1000+" columns become
price breaks. Ranking, the output guardrail and the review step treat quote records like API records.
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import PurePath
from typing import Any

from supplier_agent.guardrails import INJECTION_RE, MAX_QTY, MPN_RE
from supplier_agent.models import PriceBreak, SupplierRecord
from supplier_agent.sources.files import (
    MAX_BYTES,
    MAX_ROWS_SCANNED,
    BomError,
    _norm_header,
    _qty,
    _rows_csv,
    _text,
)
from supplier_agent.sources.files import _rows_xlsx as _rows_xlsx_first_sheet

HEADER_SEARCH_ROWS = 25  # quotes start with letterheads and addresses
MAX_PDF_PAGES = 20
SOURCE_NAME = "quote"

COLUMNS = {
    **{k: "mpn" for k in (
        "mpn", "manufacturerpartnumber", "mfrpartnumber", "mfrpartno", "mfrpn", "mfgpartnumber", "mfgpn",
        "manufacturerpn", "partnumber", "partno", "pn", "mfrpart", "mfgpart", "manufacturerpart", "mfrpartnum",
        "manufacturerpartno", "mfrno", "part", "itemcode", "partcode")},
    **{k: "qty" for k in (
        "qty", "quantity", "quotedqty", "qtyquoted", "breakqty", "qtybreak", "pricebreak", "quoteqty", "reqqty")},
    **{k: "moq" for k in ("moq", "minimumorderqty", "minimumorderquantity", "minorder", "minorderqty", "minqty")},
    **{k: "multiple" for k in ("spq", "ordermultiple", "multiple", "mult", "packqty", "packsize", "standardpack")},
    **{k: "price" for k in (
        "unitprice", "price", "unitcost", "rate", "priceeach", "eachprice", "priceperunit", "priceunit", "unitrate",
        "cost", "unitpriceinr", "unitpriceusd", "unitpriceeur", "unitpricegbp", "rateinr", "rateusd")},
    **{k: "currency" for k in ("currency", "curr", "ccy", "cur")},
    **{k: "lead" for k in (
        "leadtime", "lead", "delivery", "leadtimeweeks", "leadtimedays", "deliverytime", "availability",
        "leadtimewks", "deliveryweeks", "deliverydays")},
    **{k: "stock" for k in ("stock", "stockqty", "available", "qtyavailable", "inventory", "onhand")},
    **{k: "manufacturer" for k in ("manufacturer", "manufacturername", "mfr", "mfg", "make", "brand")},
    **{k: "spn" for k in (
        "supplierpartnumber", "supplierpn", "sku", "ourpartno", "vendorpartno", "supplierpartno", "yourref")},
    **{k: "valid" for k in ("validuntil", "validity", "validtill", "expiry", "expires", "quotevalidity")},
}
CURRENCY_CODES = {"INR", "USD", "EUR", "GBP", "SGD", "JPY", "CNY", "HKD", "TWD", "AUD", "CAD", "CHF"}
SYMBOLS = [("₹", "INR"), ("Rs.", "INR"), ("Rs", "INR"), ("US$", "USD"), ("S$", "SGD"), ("$", "USD"), ("€", "EUR"),
           ("£", "GBP"), ("¥", "JPY")]
# "$" alone is USD only when no other dollar is named; S$/US$ are checked first.
WIDE_PRICE = re.compile(r"^\s*(?:unit\s*)?(?:price|cost|rate)?\s*(?:@|at|for|qty)?\s*([\d,]+)\s*(\+|pcs|units|up)?\s*$",
                        re.IGNORECASE)
FILE_CURRENCY = re.compile(r"(?:currency\s*[:\-]?\s*|all\s+prices\s+(?:are\s+)?in\s+|prices\s+in\s+)"
                           r"(INR|USD|EUR|GBP|SGD|JPY|CNY|HKD)\b", re.IGNORECASE)
FILE_SUPPLIER = re.compile(r"^\s*(?:supplier|vendor|from|quoted\s+by|company)\s*[:\-]\s*(.{2,60}?)\s*$",
                           re.IGNORECASE | re.MULTILINE)
FILE_VALID = re.compile(r"valid\s*(?:until|till|thru|through|to)?\s*[:\-]?\s*(\d{4}-\d{2}-\d{2}|\d{1,2}[/.\-]\d{1,2}[/.\-]"
                        r"\d{4}|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})", re.IGNORECASE)


class QuoteError(BomError):
    """The quote file as a whole cannot be used."""


@dataclass
class QuoteParse:
    records: list[SupplierRecord] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)  # row-level; those rows are skipped
    supplier: str = ""
    valid_until: date | None = None


# ---------------------------------------------------------------- cell readers


def _decimal(v: Any) -> Decimal | None:
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, int | float):
        return Decimal(str(v))
    s = _text(v)
    for sym, _ in SYMBOLS:
        s = s.replace(sym, "")
    s = re.sub(r"\b(?:" + "|".join(CURRENCY_CODES) + r")\b", "", s, flags=re.IGNORECASE)
    s = re.sub(r"[,\s]|/(?:pc|pcs|ea|each|unit)\b|(?:per|each|ea)\b", "", s, flags=re.IGNORECASE)
    if not re.fullmatch(r"\d+(?:\.\d+)?", s):
        return None
    try:
        return Decimal(s)
    except InvalidOperation:  # pragma: no cover - regex above guards this
        return None


def currency_in(text: str) -> str | None:
    t = _text(text)
    m = re.search(r"\b(" + "|".join(CURRENCY_CODES) + r")\b", t, re.IGNORECASE)
    if m:
        return m.group(1).upper()
    for sym, code in SYMBOLS:
        if sym in t:
            return code
    return None


def lead_days(v: Any, header: str = "") -> tuple[int | None, bool]:
    """(days, ex_stock). '4 weeks' -> 28; '6-8 wks' -> 56 (the later end); 'ex-stock' -> (0, True); a bare number
    needs the unit in the header ('Lead time (weeks)'); otherwise None (not guessed)."""
    s = _text(v).lower()
    if not s:
        return None, False
    if re.search(r"\b(?:ex[\s-]?stock|in\s+stock|from\s+stock|stock|immediate|ready)\b", s):
        return 0, True
    m = re.search(r"(\d+)\s*(?:-|to|–)\s*(\d+)\s*(weeks?|wks?|w|days?|d)\b", s)
    if m:
        n, unit = int(m.group(2)), m.group(3)
    else:
        m = re.search(r"(\d+)\s*(weeks?|wks?|w|days?|d)\b", s)
        if m:
            n, unit = int(m.group(1)), m.group(2)
        elif re.fullmatch(r"\d+", s):
            h = header.lower()
            unit = "w" if re.search(r"week|wk", h) else "d" if re.search(r"day", h) else ""
            if not unit:
                return None, False
            n = int(s)
        else:
            return None, False
    return (n * 7 if unit.startswith("w") else n), False


def parse_date(s: Any) -> date | None:
    if isinstance(s, datetime):
        return s.date()
    if isinstance(s, date):
        return s
    t = _text(s)
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d %b %Y", "%d %B %Y"):
        try:
            return datetime.strptime(t, fmt).date()
        except ValueError:
            continue
    return None  # US-style 01/02/2027 is read day-first above; anything else is not guessed


# ---------------------------------------------------------------- file readers


def _rows_pdf(data: bytes) -> tuple[list[list[list[Any]]], str]:
    """(tables, page text). Each table is a list of rows; rows carry 'p{page}' in the problems via their table."""
    import pdfplumber

    tables, text = [], []
    try:
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            for page in pdf.pages[:MAX_PDF_PAGES]:
                text.append(page.extract_text() or "")
                for t in page.extract_tables():
                    # wrapped cells come as "Texas\nInstruments": keep the space
                    tables.append([[re.sub(r"\s*\n\s*", " ", c) if isinstance(c, str) else c for c in row]
                                   for row in t][:MAX_ROWS_SCANNED])
    except Exception:  # noqa: BLE001 - pdfminer raises many types; all mean "not a usable PDF"
        raise QuoteError("could not read the PDF (save the quote as PDF with a table, .xlsx or .csv)") from None
    return tables, "\n".join(text)


def _find_header(rows: list[list[Any]]) -> tuple[int, dict[str, int], dict[int, int]] | None:
    """(header row, field -> column, column -> break qty for wide price columns)."""
    for r, row in enumerate(rows[:HEADER_SEARCH_ROWS]):
        found: dict[str, int] = {}
        wide: dict[int, int] = {}
        for c, v in enumerate(row):
            raw = _text(v)
            f = COLUMNS.get(_norm_header(raw))
            if f is None and re.search(r"price|cost|rate", raw, re.IGNORECASE) and currency_in(raw):
                f = "price"  # "Unit Price (USD)"
            if f and f not in found:
                found[f] = c
                continue
            m = WIDE_PRICE.match(raw)
            if m and (m.group(2) or re.search(r"price|cost|rate|@", raw, re.IGNORECASE)):
                q = _qty(m.group(1))
                if q:
                    wide[c] = q
        if "mpn" in found and ("price" in found or wide):
            return r, found, wide
    return None


# ---------------------------------------------------------------- main


def parse_quote(data: bytes, filename: str, supplier: str | None = None, currency: str | None = None,
                authorized: bool = False, today: date | None = None, now: datetime | None = None) -> QuoteParse:
    if len(data) > MAX_BYTES:
        raise QuoteError(f"file is larger than {MAX_BYTES // (1024 * 1024)} MB")
    today = today or date.today()
    now = now or datetime.now(UTC)
    name = filename.lower()
    is_pdf = name.endswith(".pdf")
    if name.endswith(".csv"):
        tables, text = [_rows_csv(data)], ""
    elif name.endswith(".xlsx"):
        tables, text = [_rows_xlsx_first_sheet(data)], ""
    elif name.endswith(".pdf"):
        tables, text = _rows_pdf(data)
    else:
        raise QuoteError("only .csv, .xlsx and .pdf quotes are accepted")
    if currency and currency.upper() not in CURRENCY_CODES:
        raise QuoteError(f"unknown currency {currency!r}")

    # file-level text: letterhead / notes rows above the table (and PDF page text)
    head_text = "\n".join(" ".join(_text(c) for c in row if _text(c)) for t in tables for row in t[:HEADER_SEARCH_ROWS])
    all_text = f"{text}\n{head_text}"
    out = QuoteParse()
    m = FILE_SUPPLIER.search(all_text)
    stem = PurePath(filename).stem[:60]
    out.supplier = (supplier or (m.group(1).strip() if m else "") or stem).strip()
    if INJECTION_RE.search(out.supplier):
        out.supplier = stem
    fm = FILE_CURRENCY.search(all_text)
    file_currency = fm.group(1).upper() if fm else None
    vm = FILE_VALID.search(all_text)
    out.valid_until = parse_date(vm.group(1)) if vm else None
    if out.valid_until and out.valid_until < today:
        raise QuoteError(f"quote expired on {out.valid_until.isoformat()}: ask the supplier for a fresh quote")

    found_header = False
    groups: dict[tuple[str, str, str], dict[str, Any]] = {}
    for t_index, rows in enumerate(tables):
        hit = _find_header(rows)
        if hit is None:
            continue
        found_header = True
        header_at, cols, wide = hit
        header_row = rows[header_at]
        where = f"table {t_index + 1} " if len(tables) > 1 else ""
        for r, row in enumerate(rows[header_at + 1:], start=header_at + 2):
            label = f"{where}row {r}"

            def cell(f: str, row=row, cols=cols) -> Any:
                c = cols.get(f)
                return row[c] if c is not None and c < len(row) else None

            mpn = _text(cell("mpn"))
            if is_pdf:  # a wrapped PDF cell breaks the part number mid-token ("STM32F103C8T\n6"): no space inside
                mpn = "".join(mpn.split())
            if not mpn:
                continue
            texts = [_text(cell(f)) for f in ("mpn", "manufacturer", "spn")]
            if any(INJECTION_RE.search(x) for x in texts):
                out.problems.append(f"{label}: text looks like instructions, not a quote line; ignored")
                continue
            if not MPN_RE.match(mpn):
                out.problems.append(f"{label}: part number {mpn[:40]!r} is not a valid MPN")
                continue
            if _text(cell("valid")):
                until = parse_date(cell("valid"))
                if until and until < today:
                    out.problems.append(f"{label}: {mpn} quote line expired on {until.isoformat()}")
                    continue

            # prices: one per row (qty + price) and/or wide break columns
            pairs: list[tuple[int, Any, str]] = []
            if "price" in cols:
                q = _qty(cell("qty")) if "qty" in cols else None
                q = q or _qty(cell("moq")) or 1
                pairs.append((q, cell("price"), _text(header_row[cols["price"]])))
            for c, q in wide.items():
                if c < len(row) and _text(row[c]):
                    pairs.append((q, row[c], _text(header_row[c])))
            breaks, row_problem = [], ""
            for q, raw_price, head in pairs:
                price = _decimal(raw_price)
                if price is None:
                    if _text(raw_price):
                        row_problem = f"price {_text(raw_price)[:20]!r} is not a number"
                    continue
                cur = (currency_in(_text(cell("currency"))) or currency_in(_text(raw_price)) or currency_in(head)
                       or file_currency or (currency.upper() if currency else None))
                if cur is None:
                    row_problem = "currency not stated (row, cell, header or file); give it with the upload"
                    continue
                if not 1 <= q <= MAX_QTY:
                    row_problem = f"quantity {q} out of range"
                    continue
                breaks.append(PriceBreak(qty=q, unit_price=price, currency=cur))
            if not breaks:
                out.problems.append(f"{label}: {mpn}: {row_problem or 'no price'}")
                continue
            lead, ex_stock = lead_days(cell("lead"), _text(header_row[cols["lead"]]) if "lead" in cols else "")
            stock = _qty(cell("stock"))
            if stock is None and ex_stock:
                stock = max(b.qty for b in breaks)  # quoted from stock: at least the quoted quantity
            key = (mpn.upper(), _text(cell("manufacturer")).lower(), _text(cell("spn")))
            g = groups.setdefault(key, {"mpn": mpn, "manufacturer": _text(cell("manufacturer")) or None,
                                        "spn": _text(cell("spn")) or None, "breaks": {}, "rows": [], "moq": None,
                                        "multiple": None, "lead": None, "stock": None})
            for b in breaks:
                g["breaks"][(b.qty, b.currency)] = b
            g["rows"].append(label)
            moq, mult = _qty(cell("moq")), _qty(cell("multiple"))
            if moq:
                g["moq"] = min(g["moq"] or moq, moq)
            if mult:
                g["multiple"] = mult
            if lead is not None:
                g["lead"] = max(g["lead"] or 0, lead)
            if stock is not None:
                g["stock"] = max(g["stock"] or 0, stock)
    if not found_header:
        raise QuoteError("no quote table found: need a part number column (e.g. 'MPN', 'Part No') and a price "
                         "column (e.g. 'Unit Price', '100+')")

    valid = f"; valid until {out.valid_until.isoformat()}" if out.valid_until else ""
    for g in groups.values():
        currencies = {c for _, c in g["breaks"]}
        if len(currencies) > 1:
            out.problems.append(f"{g['mpn']}: prices in several currencies ({', '.join(sorted(currencies))}); skipped")
            continue
        out.records.append(SupplierRecord(
            supplier_name=out.supplier,
            distributor_type="authorized" if authorized else "unknown",
            mpn=g["mpn"],
            manufacturer=g["manufacturer"],
            price_breaks=sorted(g["breaks"].values(), key=lambda b: b.qty),
            stock_qty=g["stock"],
            moq=g["moq"],
            order_multiple=g["multiple"],
            lead_time_days=g["lead"],
            source_tier=3,
            source_name=SOURCE_NAME,
            supplier_part_number=g["spn"],
            fetched_at=now,
            notes=f"quote file '{PurePath(filename).name[:80]}' {', '.join(g['rows'][:6])}{valid}",
        ))
    return out
