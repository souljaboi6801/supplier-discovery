"""Alternatives pipeline (P6 step 4b): target -> shortlist -> datasheets -> checked specs -> verdicts.

Like a recruiter's funnel: the job board (Digi-Key parametric search) gives a shortlist; each shortlisted part's
references (datasheet) are fetched and read with the same checks as every other part; only then is it compared.

    find_candidates (distributor shortlist, no verdicts)
    -> per candidate: stored spec, else fetch datasheet (cached, robots.txt, %PDF) -> chunk + embed
       -> extract_part (LLM points, code checks) -> prove variants from the part number (code)
    -> compare_specs + rank_candidates (code)

Every step's outcome is kept per candidate, so a part that could not be read says why instead of vanishing.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from supplier_agent.rag.alternatives import rank_candidates
from supplier_agent.rag.chunks import Embedder, ingest_row
from supplier_agent.rag.compare import Comparison
from supplier_agent.rag.discovery import (
    Candidate,
    Discovery,
    ParametricSource,
    find_candidates,
)
from supplier_agent.rag.ingest import Candidate as Link
from supplier_agent.rag.ingest import direct_links, fetch_datasheet
from supplier_agent.rag.partnumber import (
    Merge,
    decode,
    merge_decoded,
    parse_scheme,
    sram_from_tables,
)
from supplier_agent.rag.specs import PartSpec, StructuredLLM, extract_part, params_for


@dataclass
class Deps:
    client: Any  # Supabase service client (part_specs, datasheets, datasheet_chunks)
    source: ParametricSource  # Digi-Key
    fetcher: Any  # ingest.Fetcher
    datasheets: Any  # ingest.DatasheetStore
    chunks: Any  # chunks.SupabaseChunkStore (ChunkStore + SpecStore)
    embedder: Embedder
    llm: StructuredLLM


@dataclass
class Prepared:
    mpn: str
    status: str  # stored | extracted | failed
    detail: str = ""
    spec: PartSpec | None = None


@dataclass
class AlternativesResult:
    target_mpn: str
    category: str
    discovery: Discovery | None = None
    prepared: list[Prepared] = field(default_factory=list)
    ranked: list[Comparison] = field(default_factory=list)
    note: str = ""


# ---------------------------------------------------------------- proving variants (code only)


def prove_variants(client: Any, spec: PartSpec) -> tuple[dict[str, Any], Merge] | None:
    """Ordering-information scheme (pins, flash, package, temperature) and, for MCUs, the device-table column
    (SRAM). Returns (decoded values, merge) or None if nothing could be read for this part number."""
    decoded: dict[str, Any] = {}
    hits = (client.table("datasheet_chunks").select("id,page").eq("mpn", spec.mpn)
            .ilike("content", "%Example:%").execute().data)
    for page in sorted({h["page"] for h in hits}):
        chunks = (client.table("datasheet_chunks").select("id,mpn,page,kind,content").eq("mpn", spec.mpn)
                  .in_("page", [page, page + 1]).execute().data)
        scheme = parse_scheme([c for c in chunks if c.get("kind") != "table"])
        if scheme is not None:
            decoded = decode(spec.mpn, scheme)
            if decoded:
                break
    if spec.category == "mcu":
        flash = decoded.get("flash_kb") or spec.values.get("flash_kb")
        flash_kb = flash.value if flash is not None and flash.variant_ok is not False else None
        tables = (client.table("datasheet_chunks").select("id,page,kind,content").eq("mpn", spec.mpn)
                  .eq("kind", "table").ilike("content", "%SRAM%").execute().data)
        sram = sram_from_tables(spec.mpn, tables, flash_kb)
        if sram is not None:
            decoded["ram_kb"] = sram
    if not decoded:
        return None
    return decoded, merge_decoded(spec, decoded)


SHARED_NOTE = "same datasheet PDF as {mpn}: family-wide value read there"


def share_family_values(client: Any, spec: PartSpec) -> list[str]:
    """Fill family-wide (non-variant) parameters this extraction missed from parts stored with the identical PDF
    (same sha256): core, supply range, clock, ... are the same text on the same page. Variant parameters are never
    shared. Returns the keys added (the spec is changed in place)."""
    me = client.table("datasheets").select("sha256").eq("mpn", spec.mpn).execute().data
    if not me or not me[0].get("sha256"):
        return []
    siblings = [r["mpn"] for r in client.table("datasheets").select("mpn").eq("sha256", me[0]["sha256"]).execute().data
                if r["mpn"] != spec.mpn]
    added: list[str] = []
    for sib in siblings:
        other = stored_spec(client, sib)
        if other is None or other.category != spec.category:
            continue
        for p in params_for(spec.category):
            v = other.values.get(p.key)
            if p.variant or p.key in spec.values or v is None or v.variant_ok is False:
                continue
            spec.values[p.key] = v.model_copy(update={"condition": SHARED_NOTE.format(mpn=sib)})
            spec.rejected.pop(p.key, None)
            spec.missing = [m for m in spec.missing if m != p.key]
            added.append(p.key)
    return added


def save_spec(client: Any, spec: PartSpec) -> None:
    client.table("part_specs").upsert({"mpn": spec.mpn, "spec": spec.model_dump(mode="json"),
                                       "datasheet_id": spec.datasheet_id}, on_conflict="mpn").execute()


def stored_spec(client: Any, mpn: str) -> PartSpec | None:
    rows = client.table("part_specs").select("spec").eq("mpn", mpn).execute().data
    return PartSpec.model_validate(rows[0]["spec"]) if rows else None


# ---------------------------------------------------------------- one part


async def prepare_part(mpn: str, manufacturer: str | None, category: str, datasheet_url: str | None,
                       deps: Deps) -> Prepared:
    """Stored spec if there is one; otherwise datasheet -> chunks -> checked spec -> proven variants."""
    spec = stored_spec(deps.client, mpn)
    if spec is not None:
        if spec.category != category:
            return Prepared(mpn, "failed", f"stored spec is category {spec.category}, not {category}")
        return Prepared(mpn, "stored", spec=spec)

    links = [Link(u, "digikey") for u in direct_links(datasheet_url or "")]
    if not links:
        return Prepared(mpn, "failed", "no datasheet link in the distributor listing")
    got = await fetch_datasheet(mpn, manufacturer, links, deps.fetcher, deps.datasheets)
    if got.status == "failed":
        return Prepared(mpn, "failed", f"datasheet: {got.error}")
    rows = await deps.chunks.rows_to_ingest([mpn], False)
    for row in rows:  # newly downloaded: chunk + embed (already ingested rows are not listed)
        out = await ingest_row(row, deps.chunks, deps.embedder)
        if out.status != "ingested":
            return Prepared(mpn, "failed", f"chunking: {out.error}")
    ds = deps.client.table("datasheets").select("id,status").eq("mpn", mpn).execute().data
    if not ds or ds[0]["status"] != "ingested":
        return Prepared(mpn, "failed", "datasheet stored but not chunked")
    try:
        spec = await extract_part(mpn, category, deps.chunks, deps.embedder, deps.llm)
    except Exception as e:  # noqa: BLE001 - LLM budget/quota, Supabase, provider errors: report, keep going
        return Prepared(mpn, "failed", f"spec extraction: {type(e).__name__}: {e}")
    spec.datasheet_id = ds[0]["id"]
    proven = prove_variants(deps.client, spec)
    if proven is not None:
        spec = proven[1].spec
    shared = share_family_values(deps.client, spec)
    save_spec(deps.client, spec)
    extra = f"; {len(shared)} family-wide from the same PDF" if shared else ""
    return Prepared(mpn, "extracted", f"{len(spec.values)} values kept, {len(spec.rejected)} refused{extra}", spec)


# ---------------------------------------------------------------- whole flow


async def find_alternatives(mpn: str, category: str, deps: Deps, n: int = 5) -> AlternativesResult:
    res = AlternativesResult(target_mpn=mpn, category=category)
    target = stored_spec(deps.client, mpn)
    disc = await find_candidates(mpn, category, deps.source, n=n)
    res.discovery = disc
    if target is None:
        exact = await deps.source.exact_products(mpn)
        url = exact[0].get("DatasheetUrl") if exact else None
        mfr = (exact[0].get("Manufacturer") or {}).get("Name") if exact else None
        prep = await prepare_part(mpn, mfr, category, url, deps)
        if prep.spec is None:
            res.note = f"target spec not available: {prep.detail}"
            return res
        target = prep.spec
    for c in disc.candidates:
        res.prepared.append(await prepare_part(c.mpn, c.manufacturer, category, c.datasheet_url, deps))
    pool = [p.spec for p in res.prepared if p.spec is not None]
    res.ranked = rank_candidates(target, pool)
    return res


def candidate_by_mpn(disc: Discovery | None, mpn: str) -> Candidate | None:
    return next((c for c in (disc.candidates if disc else []) if c.mpn == mpn), None)
