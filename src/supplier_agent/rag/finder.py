"""The real AlternativeFinder for the graph: P6 pipeline + cited explanations, behind one call.

    find(mpn) -> category (stored spec, else Digi-Key's category) -> find_alternatives (shortlist, datasheets,
    checked specs, code verdicts) -> top k that are not not_compatible -> code headline + cited explanation each.

Verdicts and differences come from compare_specs (code). The explanation is the code-checked points of
rag/explain.py; if the explainer fails the candidate is still shown, without explanation.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from supplier_agent.graph.nodes.alternatives import MAX_ALTERNATIVES, FoundAlternatives
from supplier_agent.models import AltCandidate
from supplier_agent.rag.alternatives import offered
from supplier_agent.rag.compare import Comparison
from supplier_agent.rag.discovery import leaf_category, params
from supplier_agent.rag.explain import Explanation, explain, headline
from supplier_agent.rag.pipeline import (
    Deps,
    candidate_by_mpn,
    find_alternatives,
    stored_spec,
)

log = logging.getLogger(__name__)

# Digi-Key leaf category -> our spec category; interface parts split by their Protocol parameter.
DK_CATEGORIES = {
    "Microcontrollers": "mcu",
    "Voltage Regulators - Linear, Low Drop Out (LDO) Regulators": "ldo",
    "Single Diodes": "diode",
    "Digital Isolators": "digital_isolator",
}
PROTOCOLS = {"CANbus": "can_transceiver", "RS232": "rs232_transceiver"}


def category_from_digikey(product: dict[str, Any]) -> str | None:
    leaf = leaf_category(product)
    if leaf is None:
        return None
    name, ps = leaf[1], params(product)
    if name in DK_CATEGORIES:
        return DK_CATEGORIES[name]
    if name == "Drivers, Receivers, Transceivers":
        return PROTOCOLS.get((ps.get("Protocol") or {}).get("ValueText", ""))
    if name == "Instrumentation, Op Amps, Buffer Amps":
        amp = (ps.get("Amplifier Type") or {}).get("ValueText", "")
        return "instrumentation_amp" if amp == "Instrumentation" else None
    return None


def cite_text(e: Explanation) -> list[str]:
    return [f"{p.text} [{', '.join(f'{c.mpn} p.{c.page}' for c in p.citations)}]" for p in e.points]


class RagAlternativeFinder:
    def __init__(self, deps: Deps, n: int = 5, k: int = MAX_ALTERNATIVES, explain: bool = True) -> None:
        self.deps, self.n, self.k, self.explain = deps, n, k, explain

    async def category(self, mpn: str) -> tuple[str | None, str]:
        spec = stored_spec(self.deps.client, mpn)
        if spec is not None:
            return spec.category, ""
        exact = await self.deps.source.exact_products(mpn)
        if not exact:
            return None, "part not found on Digi-Key (needed to find candidates)"
        cat = category_from_digikey(exact[0])
        leaf = leaf_category(exact[0])
        return cat, "" if cat else f"category '{leaf[1] if leaf else '?'}' not supported for alternatives yet"

    async def find(self, mpn: str, manufacturer: str | None) -> FoundAlternatives:
        category, why = await self.category(mpn)
        if category is None:
            return FoundAlternatives(note=why)
        res = await find_alternatives(mpn, category, self.deps, n=self.n)
        failed = [f"{p.mpn}: {p.detail}" for p in res.prepared if p.status == "failed"]
        top = offered(res.ranked, k=self.k)
        if not top:
            note = res.note or (res.discovery.note if res.discovery and res.discovery.note else "")
            note = note or ("no candidate passed the checks" if res.ranked else "no candidates found")
            return FoundAlternatives(note="; ".join([note, *failed[:2]]))
        target = stored_spec(self.deps.client, mpn)
        out = []
        for c in top:
            out.append(await self._candidate(c, target, res))
        return FoundAlternatives(candidates=out)

    async def _candidate(self, c: Comparison, target: Any, res: Any) -> AltCandidate:
        found = candidate_by_mpn(res.discovery, c.candidate_mpn)
        points: list[str] = []
        if self.explain and target is not None:
            spec = stored_spec(self.deps.client, c.candidate_mpn)
            if spec is not None:
                try:
                    points = cite_text(await explain(c, target, spec, self.deps.chunks, self.deps.embedder,
                                                     self.deps.llm))
                except Exception as e:  # noqa: BLE001  show the checked candidate even without an explanation
                    log.warning("explanation for %s failed (%s)", c.candidate_mpn, type(e).__name__)
        return AltCandidate(
            mpn=c.candidate_mpn,
            manufacturer=found.manufacturer if found else None,
            verdict=c.verdict,  # type: ignore[arg-type]  offered() never returns not_compatible
            score=c.score,
            downgraded=c.downgraded,
            headline=headline(c),
            differences=list(c.differences),
            not_proven=list(c.not_checked),
            explanation=points,
        )


@asynccontextmanager
async def rag_finder(digikey: Any, explain: bool = True) -> AsyncIterator[RagAlternativeFinder]:
    """The finder with real dependencies (server side only: uses the Supabase service client). Reuses the search's
    Digi-Key client so both share one rate limiter and cache."""
    from supplier_agent.db import get_service_client
    from supplier_agent.llm import LLMGateway
    from supplier_agent.rag.chunks import FastEmbedder, SupabaseChunkStore
    from supplier_agent.rag.ingest import Fetcher, SupabaseDatasheetStore

    fetcher = Fetcher()
    try:
        yield RagAlternativeFinder(Deps(client=get_service_client(), source=digikey, fetcher=fetcher,
                                        datasheets=SupabaseDatasheetStore(), chunks=SupabaseChunkStore(),
                                        embedder=FastEmbedder(), llm=LLMGateway()), explain=explain)
    finally:
        await fetcher.aclose()
