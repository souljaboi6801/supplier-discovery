"""Alternatives (P6): rank candidate parts for a target by the code-only spec comparison.

Order: drop_in, then similar, then not_compatible; inside each, parts with no proven downgrade first (a proven
worse value on a "no worse" spec such as flash, RAM, current or dropout always ranks below), then by score.
A not_compatible part is kept in the list (so the user sees why it was ruled out) but is never offered.
"""

from __future__ import annotations

from collections.abc import Iterable

from supplier_agent.rag.compare import Comparison, compare_specs
from supplier_agent.rag.specs import PartSpec

_ORDER = {"drop_in": 0, "similar": 1, "not_compatible": 2}


def rank_candidates(target: PartSpec, pool: Iterable[PartSpec]) -> list[Comparison]:
    """Compare the target with every pool part of the same category (not itself) and sort best first."""
    out = [compare_specs(target, c) for c in pool if c.category == target.category and c.mpn != target.mpn]
    return sorted(out, key=lambda c: (_ORDER[c.verdict], c.downgraded, -c.score, c.candidate_mpn))


def offered(ranked: list[Comparison], k: int = 3) -> list[Comparison]:
    """What the user is shown as alternatives: the top k that are not ruled out."""
    return [c for c in ranked if c.verdict != "not_compatible"][:k]
