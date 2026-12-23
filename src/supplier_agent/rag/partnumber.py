"""Part-number decoding (P6 step 2): prove variant-specific specs from the datasheet's ordering-information scheme.

Like reading a car's VIN with the maker's own decoder card: STM32F103C8T6 is read field by field against the
card printed in the datasheet ("C = 48 pins", "8 = 64 Kbytes of Flash memory", "T = LQFP", "6 = ... -40 to 85 °C").

    scheme chunk(s) ("Example: STM32 F 103 C 8 T 7 xxx" + one heading per field, each with "code = meaning" lines)
    -> split the part number in that field order (longest listed code first; every fixed field must match)
    -> pin count / flash / package / temperature read from the meaning text, with page + verbatim line as quote

No LLM. The table is read from the datasheet, never written in code; if the part number does not fit the scheme
(different subfamily, unknown letter), nothing is decoded. Decoded values are tied to this part number
(variant_ok True) because the letter that selects them is in the part number itself.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from supplier_agent.rag.specs import PartSpec, SpecValue

DECODED_NOTE = "decoded from the part number with the datasheet's ordering information scheme"

_CODE_LINE = re.compile(r"^\s*([A-Za-z0-9]{1,8})\s*=\s*(.+?)\s*$")
_QUOTED_CODE = re.compile(r"^\s*[“\"']([A-Z0-9]{1,4})[”\"']\s+or\s+blank\s*$", re.IGNORECASE)
_STOP = re.compile(r"^(for a list|for further|note:|\d+\.\s)", re.IGNORECASE)
_EXAMPLE = re.compile(r"Example\s*:\s*(.+)$", re.IGNORECASE)


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s)
    s = re.sub(r"[\u2212\u2013\u2014\u2010\u2011]", "-", s)
    return re.sub(r"[®™©]", "", s)


@dataclass
class Line:
    text: str
    chunk: dict[str, Any]


@dataclass
class Field:
    heading: str
    codes: dict[str, Line] = field(default_factory=dict)  # code -> the line that defines it
    blank_ok: bool = False


@dataclass
class Scheme:
    example: list[str]
    fields: list[Field]
    page: int


def parse_scheme(chunks: list[dict[str, Any]]) -> Scheme | None:
    """Read 'Example: ...' and the headings/code lines after it. Chunks are read in id order; lines repeated by
    chunk overlap are read once."""
    lines: list[Line] = []
    for ch in sorted(chunks, key=lambda c: c["id"]):
        for raw in ch["content"].splitlines():
            t = _norm(raw).strip()
            if t and not any(t == ln.text for ln in lines[-12:]):
                lines.append(Line(t, ch))
    start = next((i for i, ln in enumerate(lines) if _EXAMPLE.search(ln.text)), None)
    if start is None:
        return None
    example = _EXAMPLE.search(lines[start].text).group(1).split()
    fields: list[Field] = []
    for ln in lines[start + 1:]:
        if _STOP.match(ln.text):
            break
        m, q = _CODE_LINE.match(ln.text), _QUOTED_CODE.match(ln.text)
        if q and fields:
            fields[-1].codes[q.group(1).upper()] = ln
            fields[-1].blank_ok = True
        elif m and fields:
            fields[-1].codes.setdefault(m.group(1), ln)
        elif not m and len(ln.text) < 60:
            fields.append(Field(heading=ln.text))
    fields = [f for f in fields if f.codes]
    if len(fields) < 4:
        return None
    return Scheme(example=example, fields=fields, page=lines[start].chunk["page"])


def _placeholder(code: str) -> bool:
    return bool(re.fullmatch(r"x+", code))  # 'xxx = programmed parts'


def split_part_number(mpn: str, scheme: Scheme) -> list[tuple[Field, str]] | None:
    """Consume the part number field by field. Fixed fields must match a listed code; a field marked
    '"A" or blank' may be empty; once the temperature (or last coded) field is read, the rest may be options."""
    rest = re.sub(r"[^A-Z0-9]", "", mpn.upper())
    out: list[tuple[Field, str]] = []
    for f in scheme.fields:
        codes = sorted((c for c in f.codes if not _placeholder(c)), key=len, reverse=True)
        hit = next((c for c in codes if rest.startswith(c.upper())), None)
        if hit is None:
            if f.blank_ok or not codes or _is_options(f):
                continue
            if rest == "" and out and _is_temperature(out[-1][0]):
                break
            return None
        out.append((f, hit))
        rest = rest[len(hit):]
        if rest == "":
            break
    if rest and not any(_is_options(f) for f in scheme.fields):
        return None
    return out if any(_is_temperature(f) for f, _ in out) else None


def _is_temperature(f: Field) -> bool:
    return "temperature" in f.heading.lower()


def _is_options(f: Field) -> bool:
    return "option" in f.heading.lower()


def _value(key: str, num: float | None, text: str | None, unit: str, as_printed: str, ln: Line) -> SpecValue:
    return SpecValue(key=key, value=num, text=text, unit=unit, as_printed=as_printed, page=ln.chunk["page"],
                     chunk_id=ln.chunk["id"], quote=ln.text, condition=DECODED_NOTE, variant_ok=True)


def decode(mpn: str, scheme: Scheme) -> dict[str, SpecValue]:
    parts = split_part_number(mpn, scheme)
    if parts is None:
        return {}
    out: dict[str, SpecValue] = {}
    for f, code in parts:
        ln = f.codes[code]
        meaning = _CODE_LINE.match(ln.text).group(2) if _CODE_LINE.match(ln.text) else ""
        h = f.heading.lower()
        if "pin count" in h or h == "pins":
            m = re.search(r"(\d+)\s*pins?", meaning, re.IGNORECASE)
            if m:
                out["pin_count"] = _value("pin_count", float(m.group(1)), None, "", m.group(0), ln)
        elif "flash" in h:
            m = re.search(r"(\d+)\s*(K|M)\s*bytes?", meaning, re.IGNORECASE)
            if m:
                kb = float(m.group(1)) * (1024 if m.group(2).upper() == "M" else 1)
                out["flash_kb"] = _value("flash_kb", kb, None, "KB", m.group(0), ln)
        elif h == "package":
            out["package"] = _value("package", None, meaning.rstrip("."), "text", meaning.rstrip("."), ln)
        elif _is_temperature(f):
            m = re.search(r"(-?\s*\d+)\s*(?:°\s*C)?\s*to\s*\+?(\d+)\s*°\s*C", meaning)
            if m:
                out["temp_min_c"] = _value("temp_min_c", float(m.group(1).replace(" ", "")), None, "°C",
                                           m.group(0), ln)
                out["temp_max_c"] = _value("temp_max_c", float(m.group(2)), None, "°C", m.group(0), ln)
    return out


@dataclass
class Merge:
    spec: PartSpec
    added: list[str] = field(default_factory=list)  # was missing or unproven
    confirmed: list[str] = field(default_factory=list)  # same value already proven
    conflicts: list[str] = field(default_factory=list)  # proven value disagreed: both dropped


def _same(a: SpecValue, b: SpecValue) -> bool:
    if a.unit == "text":
        return (a.text or "").strip().upper() == (b.text or "").strip().upper()
    return a.value is not None and b.value is not None and abs(a.value - b.value) < 1e-6


def merge_decoded(spec: PartSpec, decoded: dict[str, SpecValue]) -> Merge:
    """Decoded values fill gaps and replace unproven (variant_ok False) values. A proven extracted value that
    disagrees is not trusted either way: it is removed and the conflict is recorded in `rejected`."""
    new = spec.model_copy(deep=True)
    res = Merge(spec=new)
    for key, dv in decoded.items():
        old = new.values.get(key)
        if old is None or old.variant_ok is False:
            new.values[key] = dv
            new.missing = [m for m in new.missing if m != key]
            new.rejected.pop(key, None)
            res.added.append(key)
        elif _same(old, dv) or (key == "package" and old.text and dv.text and dv.text.upper() in old.text.upper()):
            res.confirmed.append(key)
        else:
            del new.values[key]
            new.rejected[key] = (f"conflict: datasheet text gave {old.as_printed} (p.{old.page}), part-number decoding "
                                 f"gave {dv.as_printed} (p.{dv.page})")
            res.conflicts.append(key)
    return res


# ---------------------------------------------------------------- device tables (SRAM per variant)

TABLE_NOTE = "read from the datasheet's device table, in the column for this part number"


def _cells(line: str) -> list[str]:
    return [c.strip() for c in line.split("|")]


def _kb(cell: str) -> float | None:
    m = re.fullmatch(r"(\d+(?:\.\d+)?)", cell.strip())
    return float(m.group(1)) if m else None


def _column_family(rows: list[list[str]], mpn: str, flash_kb: float | None) -> int | None:
    """ST layout: header 'STM32F103Cx' over flash sub-columns (64 | 128). The part's group is the header whose
    text before the 'x' starts the part number; inside the group, the sub-column whose flash equals the part's
    proven flash (a group with one column needs no flash)."""
    hdr = rows[0]
    up = re.sub(r"[^A-Z0-9]", "", mpn.upper())
    starts = [i for i, c in enumerate(hdr) if c]
    for i, cell in enumerate(hdr):
        m = re.fullmatch(r"([A-Z0-9]+)x", cell)
        if not m or not up.startswith(m.group(1)):
            continue
        end = next((j for j in starts if j > i), len(hdr))
        span = list(range(i, end))
        if len(span) == 1:
            return i
        flash_row = next((r for r in rows if r and r[0].lower().startswith("flash")), None)
        if flash_row is None or flash_kb is None:
            return None
        hits = [j for j in span if j < len(flash_row) and _kb(flash_row[j]) == flash_kb]
        return hits[0] if len(hits) == 1 else None
    return None


def _column_suffix(rows: list[list[str]], mpn: str) -> int | None:
    """GigaDevice layout: 'GD32F103xx' header, then a row of suffix codes (C8, CB, ...)."""
    up = re.sub(r"[^A-Z0-9]", "", mpn.upper())
    for r, row in enumerate(rows[:2]):
        for cell in row:
            m = re.fullmatch(r"([A-Z0-9]+?)(x{2,})", cell)
            if not m or not up.startswith(m.group(1)) or r + 1 >= len(rows):
                continue
            code = up[len(m.group(1)):len(m.group(1)) + len(m.group(2))].upper()
            hits = [j for j, c in enumerate(rows[r + 1]) if c.upper() == code]
            if len(hits) == 1:
                return hits[0]
    return None


def sram_from_tables(mpn: str, chunks: list[dict[str, Any]], flash_kb: float | None) -> SpecValue | None:
    """SRAM (KB) for this exact part from a device table chunk; None unless exactly one column is the part's."""
    for ch in sorted(chunks, key=lambda c: c["id"]):
        if ch.get("kind") != "table":
            continue
        lines = ch["content"].splitlines()[1:]  # first line is 'Table (page N):'
        rows = [_cells(ln) for ln in lines]
        if not rows:
            continue
        sram_i = next((i for i, r in enumerate(rows) if r and r[0].upper().startswith("SRAM")), None)
        if sram_i is None:
            continue
        col = _column_suffix(rows, mpn)
        if col is None:
            col = _column_family(rows, mpn, flash_kb)
        if col is None:
            continue
        sram = rows[sram_i]
        value = _kb(sram[col]) if col < len(sram) else None
        if value is None and col < len(sram) and sram[col] == "":
            # merged cell over the group: exactly one value in the group's columns
            hdr, starts = rows[0], [i for i, c in enumerate(rows[0]) if c]
            group_start = max((i for i in starts if i <= col), default=col)
            group_end = next((j for j in starts if j > group_start), len(hdr))
            vals = [_kb(sram[j]) for j in range(group_start, min(group_end, len(sram))) if sram[j]]
            value = vals[0] if len(vals) == 1 and vals[0] is not None else None
        if value is None:
            continue
        return SpecValue(key="ram_kb", value=value, unit="KB", as_printed=f"{value:g} KB", page=int(ch["page"]),
                         chunk_id=int(ch["id"]), quote=lines[sram_i].strip(), condition=TABLE_NOTE,
                         variant_ok=True)
    return None
