"""Candidate discovery (P6 step 4a): find possible alternatives with Digi-Key's parametric search.

Like asking the shop assistant for "the same shoe size and style, in stock": the target's own Digi-Key parameters
(package, core, output voltage, ...) become filters in the same Digi-Key category, then a cheap shortlist:

    target's Digi-Key product -> leaf category + identity parameter value ids -> parametric search (in stock)
    -> drop the target and its packing variants, and parts the distributor lists with LESS of a "no worse" spec
    -> rank by family closeness (shared part-number prefix, same series), then stock -> top N

Distributor parameters only choose which datasheets to read; they are never used for a verdict. Every shortlisted
part still goes through datasheet extraction and compare_specs (Tier 1 numbers for price/stock stay separate).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Protocol

# Digi-Key parameter names that define "the same kind of part" per category (filters, if the target has them).
IDENTITY: dict[str, list[str]] = {
    "mcu": ["Package / Case", "Core Processor"],
    "ldo": ["Package / Case", "Voltage - Output (Min/Fixed)", "Output Type"],
    "diode": ["Package / Case"],
    "can_transceiver": ["Package / Case", "Protocol"],
    "instrumentation_amp": ["Package / Case", "Amplifier Type"],
    "digital_isolator": ["Package / Case", "Number of Channels"],
    "rs232_transceiver": ["Package / Case", "Protocol", "Number of Drivers/Receivers"],
}

# Digi-Key parameters where a lower value is a downgrade: a candidate listed lower is not worth a datasheet read.
NO_LESS: dict[str, list[str]] = {
    "mcu": ["Program Memory Size", "RAM Size"],
    "ldo": ["Current - Output"],
    "diode": ["Current - Average Rectified (Io)", "Voltage - DC Reverse (Vr) (Max)"],
}

_SCALE = {"": 1.0, "K": 1e3, "M": 1e6, "G": 1e9, "m": 1e-3, "µ": 1e-6, "u": 1e-6, "n": 1e-9, "p": 1e-12}


def dk_number(text: str) -> float | None:
    """First quantity in a Digi-Key value: '64KB (64K x 8)' -> 64000, '20K x 8' -> 20000, '800mA' -> 0.8,
    '1A' -> 1. Only for comparing two values of the same parameter, so the base unit does not matter."""
    t = unicodedata.normalize("NFKC", text or "").replace("μ", "µ")
    m = re.search(r"(\d+(?:\.\d+)?)\s*([KMGmµunp]?)", t)
    if not m:
        return None
    return float(m.group(1)) * _SCALE[m.group(2)]


def _norm_mpn(mpn: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", mpn.upper())


def leaf_category(product: dict[str, Any]) -> tuple[int, str] | None:
    cat = product.get("Category")
    while cat and cat.get("ChildCategories"):
        cat = cat["ChildCategories"][0]
    return (int(cat["CategoryId"]), cat["Name"]) if cat else None


def params(product: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {p["ParameterText"]: p for p in product.get("Parameters") or []}


def identity_filters(category: str, target: dict[str, Any]) -> list[tuple[str, int, str]]:
    """(name, ParameterId, ValueId) for each identity parameter the target has (skips '-' = not listed)."""
    ps = params(target)
    out = []
    for name in IDENTITY.get(category, ["Package / Case"]):
        p = ps.get(name)
        if p and p.get("ValueText") not in (None, "", "-"):
            out.append((name, int(p["ParameterId"]), str(p["ValueId"])))
    return out


def _series(p: dict[str, Any]) -> str:
    s = p.get("Series")
    name = ((s.get("Name") if isinstance(s, dict) else s) or "").strip()
    return "" if name in ("-", "*") else name  # Digi-Key writes '-' when there is no series


def _common_prefix(a: str, b: str) -> int:
    n = 0
    for x, y in zip(a, b, strict=False):
        if x != y:
            break
        n += 1
    return n


@dataclass
class Candidate:
    mpn: str
    manufacturer: str
    datasheet_url: str | None
    product_url: str | None
    stock: int
    family_match: int  # shared part-number prefix length with the target
    same_series: bool
    distributor_params: dict[str, str] = field(default_factory=dict)  # for display only, never for a verdict
    source: str = "digikey parametric search"


@dataclass
class Discovery:
    target_mpn: str
    category: str
    dk_category: str | None = None
    filters: list[str] = field(default_factory=list)  # "Package / Case = 48-LQFP"
    found: int = 0
    candidates: list[Candidate] = field(default_factory=list)
    skipped: dict[str, str] = field(default_factory=dict)  # mpn -> why not shortlisted
    note: str = ""


def shortlist(category: str, target: dict[str, Any], products: list[dict[str, Any]], n: int = 5,
              disc: Discovery | None = None) -> Discovery:
    disc = disc or Discovery(target_mpn=target["ManufacturerProductNumber"], category=category)
    t_mpn = _norm_mpn(target["ManufacturerProductNumber"])
    t_ps = params(target)
    t_base = _norm_mpn((target.get("BaseProductNumber") or {}).get("Name") or "") or t_mpn
    pool: list[Candidate] = []
    seen: set[str] = set()
    for p in products:
        mpn = p["ManufacturerProductNumber"]
        key = _norm_mpn(mpn)
        if key in seen:
            continue
        seen.add(key)
        if key.startswith(t_mpn):
            disc.skipped[mpn] = "the target itself (or a packing variant of it)"
            continue
        ps = params(p)
        worse = []
        for name in NO_LESS.get(category, []):
            tv, cv = dk_number((t_ps.get(name) or {}).get("ValueText", "")), dk_number((ps.get(name) or {}).get("ValueText", ""))
            if tv is not None and cv is not None and cv < tv:
                worse.append(f"{name}: {ps[name]['ValueText']} vs {t_ps[name]['ValueText']} (distributor listing)")
        if worse:
            disc.skipped[mpn] = "; ".join(worse)
            continue
        c_base = _norm_mpn((p.get("BaseProductNumber") or {}).get("Name") or "") or key
        pool.append(Candidate(
            mpn=mpn, manufacturer=(p.get("Manufacturer") or {}).get("Name", ""),
            datasheet_url=p.get("DatasheetUrl") or None, product_url=p.get("ProductUrl") or None,
            stock=int(p.get("QuantityAvailable") or 0),
            family_match=max(_common_prefix(t_base, c_base), _common_prefix(t_mpn, key)),
            same_series=bool(_series(p)) and _series(p) == _series(target),
            distributor_params={k: v.get("ValueText", "") for k, v in ps.items()},
        ))
    pool.sort(key=lambda c: (-c.family_match, not c.same_series, -c.stock, c.mpn))
    disc.candidates = pool[:n]
    for c in pool[n:]:
        disc.skipped[c.mpn] = f"below the top {n} (family match {c.family_match}, stock {c.stock})"
    return disc


class ParametricSource(Protocol):
    async def exact_products(self, mpn: str) -> list[dict[str, Any]]: ...
    async def search_parametric(self, category_id: int, filters: dict[int, list[str]], keywords: str = "",
                                limit: int = 50) -> dict[str, Any]: ...


async def find_candidates(mpn: str, category: str, source: ParametricSource, n: int = 5,
                          min_results: int = 3) -> Discovery:
    """Parametric search with the target's identity filters; if fewer than `min_results` other parts come back,
    drop the last filter once (never the package) and say so."""
    disc = Discovery(target_mpn=mpn, category=category)
    exact = await source.exact_products(mpn)
    if not exact:
        disc.note = "target not listed on Digi-Key: no parametric search possible"
        return disc
    target = exact[0]
    leaf = leaf_category(target)
    if leaf is None:
        disc.note = "Digi-Key gave no category for the target"
        return disc
    disc.dk_category = leaf[1]
    filters = identity_filters(category, target)
    while True:
        data = await source.search_parametric(leaf[0], {pid: [vid] for _, pid, vid in filters})
        products = data.get("Products") or []
        others = [p for p in products if not _norm_mpn(p["ManufacturerProductNumber"]).startswith(_norm_mpn(mpn))]
        if len(others) >= min_results or len(filters) <= 1:
            break
        dropped = filters.pop()
        disc.note = f"relaxed: dropped filter {dropped[0]} (fewer than {min_results} results)"
    ps = params(target)
    disc.filters = [f"{name} = {ps[name]['ValueText']}" for name, _, _ in filters]
    disc.found = int(data.get("ProductsCount") or len(products))
    return shortlist(category, target, products, n, disc)
