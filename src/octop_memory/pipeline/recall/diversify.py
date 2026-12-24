"""Diversifier — cap snippets per entity (M4.6).

Stops one prolific entity from monopolising the prompt budget: if
recall hits 8 atoms about ``Hermes`` and 1 about ``OpenClaw``, we
don't want all 8 Hermes atoms before any OpenClaw context. Default
cap is **3 snippets per entity** (design doc §9 "5-factor linear + same entity ≤ 3").

The diversifier consumes a pre-sorted ``list[RankedSnippet]``
(reranker output) and returns a re-ordered subset that respects the
cap. Internally it does a single pass with a per-entity counter:

- Accept a snippet if its entity has not yet hit the cap.
- Otherwise skip it but keep iterating (later candidates from other
  entities still have a chance).
- Snippets without an entity (raw events) are never capped — they
  pass through freely.

Output preserves the original score ordering. Stable on ties.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable

from octop_memory.pipeline.recall.budget import BudgetBucket, BudgetState, estimate_tokens
from octop_memory.pipeline.recall.rerank import RankedSnippet
from octop_memory.pipeline.recall.suppress import near_duplicate

DEFAULT_PER_ENTITY_CAP = 3
"""Max snippets per entity per recall call. Tunable per-call via the
``cap`` argument; rarely a good idea to lower below 2 because then
multi-fact entities get under-represented."""


def diversify(
    ranked: Iterable[RankedSnippet],
    *,
    cap: int = DEFAULT_PER_ENTITY_CAP,
    limit: int | None = None,
) -> list[RankedSnippet]:
    """Trim ``ranked`` so no single entity has more than ``cap`` snippets.

    Args:
        ranked: pre-sorted (DESC by score) list from the reranker.
        cap: max snippets per ``entity_id``. Snippets with
            ``entity_id is None`` (raw events) are exempt.
        limit: optional hard cap on the returned list length.

    Returns a new list; input is not mutated.
    """
    if cap < 1:
        raise ValueError(f"cap must be >= 1, got {cap}")

    counts: dict[str, int] = {}
    accepted: list[RankedSnippet] = []
    for s in ranked:
        eid = s.candidate.entity_id
        if eid is not None:
            current = counts.get(eid, 0)
            if current >= cap:
                continue
            counts[eid] = current + 1
        accepted.append(s)
        if limit is not None and len(accepted) >= limit:
            break
    return accepted


def select_for_prompt(
    ranked: list[RankedSnippet],
    *,
    cap: int,
    limit: int,
    threshold: float,
    budget: BudgetState,
    origins: dict[str, str],
    labels: dict[str, str] | None = None,
) -> list[RankedSnippet]:
    """Charge diversity, duplicate and token budgets only to visible facts.

    For aggregate questions, an alternative session can outrank another
    snippet about the same event if the two scores are close enough.
    Unknown origins carry no penalty. Never raise a limit to fill a gap.
    """
    if cap < 1:
        raise ValueError(f"cap must be >= 1, got {cap}")
    labels = labels or {}
    kept: list[RankedSnippet] = []
    counts: Counter[str] = Counter()
    used: set[str] = set()
    remaining = list(reversed(ranked))

    def adjusted(hit: RankedSnippet) -> float:
        return hit.score - (0.18 if origins.get(hit.candidate.source_id) in used else 0.0)

    while remaining and len(kept) < limit:
        if used:
            # Stable ties retain the original (score, id) order.
            best = max(reversed(range(len(remaining))), key=lambda i: adjusted(remaining[i]))
            hit = remaining.pop(best)
        else:
            hit = remaining.pop()
        c = hit.candidate
        if c.entity_id is not None and counts[c.entity_id] >= cap:
            continue
        text = c.text.strip()
        # Identical values for two requested owners are separate evidence.
        prefix = labels.get(c.entity_id or "", "")
        if not text or any(
            near_duplicate(text, p.candidate.text, threshold)
            for p in kept
            if not (prefix and p.candidate.entity_id in labels and p.candidate.entity_id != c.entity_id)
        ):
            continue
        bucket: BudgetBucket = c.layer if c.layer in ("atom", "page_headline") else "raw"
        if not budget.try_charge(bucket, estimate_tokens(prefix + text)):
            continue
        kept.append(hit)
        if c.entity_id is not None:
            counts[c.entity_id] += 1
        if origin := origins.get(c.source_id):
            used.add(origin)
    return kept


__all__ = ["DEFAULT_PER_ENTITY_CAP", "diversify", "select_for_prompt"]
