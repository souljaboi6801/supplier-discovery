"""Tier 3 user files: read a BOM (CSV or Excel) into RequestItems.

Every cell is data, never instructions: the BOM path never goes through the LLM, each
MPN must pass the same pattern as typed requests (so a cell like '=HYPERLINK(...)' is
rejected), quantities must be whole numbers, and every problem names its row.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from supplier_agent.guardrails import INJECTION_RE, MAX_QTY, MPN_RE
from supplier_agent.models import RequestItem

MAX_BYTES = 2 * 1024 * 1024  # 2 MB is far more than a 200-line BOM needs
MAX_LINES = 200  # same cap as SearchRequest.items
MAX_ROWS_SCANNED = 2000  # stop reading huge sheets early
HEADER_SEARCH_ROWS = 15  # BOMs often start with title rows

# normalised header text -> field
COLUMNS = {
    "mpn": "mpn", "manufacturerpartnumber": "mpn", "mfrpartnumber": "mpn", "mfrpartno": "mpn",
    "mfrpn": "mpn", "mfgpartnumber": "mpn", "mfgpn": "mpn", "manufacturerpn": "mpn",
    "partnumber": "mpn", "partno": "mpn", "pn": "mpn",
    "mfrpart": "mpn", "mfgpart": "mpn", "manufacturerpart": "mpn", "mfrpartnum": "mpn",  # "Mfr Part #"
    "manufacturerpartno": "mpn", "mfrno": "mpn",
    "qty": "qty", "quantity": "qty", "qtyrequired": "qty", "orderqty": "qty", "requiredqty": "qty",
    "manufacturer": "manufacturer", "manufacturername": "manufacturer", "mfr": "manufacturer",
    "mfg": "manufacturer", "make": "manufacturer", "brand": "manufacturer",
}
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


class BomError(ValueError):
    """The file as a whole cannot be used (wrong type, too big, no header...)."""


@dataclass
class BomParse:
    items: list[RequestItem] = field(default_factory=list)
    rows: list[int] = field(default_factory=list)  # source row number of each item (1-based, as in Excel)
    problems: list[str] = field(default_factory=list)  # row-level problems; those rows are skipped


def _norm_header(v: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(v or "").lower())


def _text(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)  # Excel stores an all-digit MPN as a number
    return CONTROL_RE.sub("", str(v)).strip()


def _qty(v: Any) -> int | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return int(v) if v.is_integer() else None
    s = re.sub(r"[,\s_]", "", _text(v))
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None
    return int(d) if d == d.to_integral_value() else None


def _rows_csv(data: bytes) -> list[list[Any]]:
    for enc in ("utf-8-sig", "cp1252"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:  # pragma: no cover - cp1252 decodes almost anything
        raise BomError("could not read the CSV text encoding (save it as UTF-8)")
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    rows = []
    for i, row in enumerate(csv.reader(io.StringIO(text), dialect)):
        if i >= MAX_ROWS_SCANNED:
            break
        rows.append(row)
    return rows


def _rows_xlsx(data: bytes) -> list[list[Any]]:
    import openpyxl  # uses defusedxml when installed (it is a dependency)

    try:
        wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)  # cached values, no formulas
    except Exception:  # noqa: BLE001 - zip/XML/openpyxl raise many types; all mean "not a usable .xlsx"
        raise BomError("could not open the Excel file (use .xlsx or .csv)") from None
    try:
        ws = wb.worksheets[0]  # first sheet only
        rows = []
        for i, row in enumerate(ws.iter_rows(values_only=True)):
            if i >= MAX_ROWS_SCANNED:
                break
            rows.append(list(row))
        return rows
    finally:
        wb.close()


def parse_bom(data: bytes, filename: str) -> BomParse:
    if len(data) > MAX_BYTES:
        raise BomError(f"file is larger than {MAX_BYTES // (1024 * 1024)} MB")
    name = filename.lower()
    if name.endswith(".csv"):
        rows = _rows_csv(data)
    elif name.endswith(".xlsx"):
        rows = _rows_xlsx(data)
    else:
        raise BomError("only .csv and .xlsx files are accepted")

    header_at, cols = None, {}
    for r, row in enumerate(rows[:HEADER_SEARCH_ROWS]):
        found: dict[str, int] = {}
        for c, v in enumerate(row):
            f = COLUMNS.get(_norm_header(v))
            if f and f not in found:
                found[f] = c
        if "mpn" in found and "qty" in found:
            header_at, cols = r, found
            break
    if header_at is None:
        raise BomError("no header row with a part number column (e.g. 'MPN', 'Mfr Part #') and a 'Qty' column")

    out = BomParse()
    for r, row in enumerate(rows[header_at + 1 :], start=header_at + 2):  # 1-based row numbers

        def cell(f: str, row=row) -> Any:
            c = cols.get(f)
            return row[c] if c is not None and c < len(row) else None

        mpn, raw_qty = _text(cell("mpn")), cell("qty")
        if not mpn and _text(raw_qty) == "":
            continue  # blank line
        if INJECTION_RE.search(mpn) or INJECTION_RE.search(_text(cell("manufacturer"))):
            out.problems.append(f"row {r}: text looks like instructions, not a part number; ignored")
            continue
        if not MPN_RE.match(mpn):
            out.problems.append(f"row {r}: part number {mpn[:40]!r} is not a valid MPN")
            continue
        qty = _qty(raw_qty)
        if qty is None or not 1 <= qty <= MAX_QTY:
            out.problems.append(f"row {r}: quantity {_text(raw_qty)[:20]!r} must be a whole number 1-{MAX_QTY:,}")
            continue
        mfr = _text(cell("manufacturer"))[:64] or None
        out.items.append(RequestItem(mpn=mpn, qty=qty, manufacturer=mfr))
        out.rows.append(r)
    if not out.items:
        raise BomError("no usable lines in the BOM" + (f": {'; '.join(out.problems[:5])}" if out.problems else ""))
    if len(out.items) > MAX_LINES:
        raise BomError(f"BOM has {len(out.items)} lines; at most {MAX_LINES} per search (split the file)")
    return out
