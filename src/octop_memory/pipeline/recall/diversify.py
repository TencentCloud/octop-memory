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

import re
from collections import Counter
from collections.abc import Iterable

from octop_memory.pipeline.recall.budget import BudgetBucket, BudgetState, estimate_tokens
from octop_memory.pipeline.recall.rerank import RankedSnippet, RerankCandidate
from octop_memory.pipeline.recall.suppress import near_duplicate
from octop_memory.types import AtomCard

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


# Repeated named phrases can connect two sessions, e.g. beginning and
# finishing the same book. Only use visible text from this recall.
_TITLE = re.compile(
    r'(?=(\b[A-Z][A-Za-z]{2,47} [A-Z][A-Za-z]{2,47}\b|《[^《》\n]{2,64}》|“[^“”\n]{3,64}”|"[^"\n]{3,64}"))'
)


def _related_sessions(first: RankedSnippet, ranked: list[RankedSnippet]) -> set[str]:
    seed = first.candidate
    if not (seed.entity_id and seed.origin_session) or seed.vector_rank is None or seed.lexical_rank is None:
        return set()
    titles = set(_TITLE.findall(seed.text))
    if not titles:
        return set()
    return {
        c.source_id
        for hit in ranked
        if (c := hit.candidate).entity_id == seed.entity_id
        and c.origin_session
        and c.origin_session != seed.origin_session
        and not titles.isdisjoint(_TITLE.findall(c.text))
    }


def _dual_hit(candidate: RerankCandidate, limit: int) -> bool:
    return (
        candidate.lexical_rank is not None
        and candidate.lexical_rank < limit
        and candidate.vector_rank is not None
        and candidate.vector_rank < limit
    )


def select_for_prompt(
    ranked: list[RankedSnippet],
    *,
    cap: int,
    limit: int,
    threshold: float,
    budget: BudgetState,
    origins: dict[str, str],
    labels: dict[str, str] | None = None,
    prefer_independent: bool = False,
    named_owners: tuple[str, ...] = (),
    prior_ids: frozenset[str] = frozenset(),
) -> list[RankedSnippet]:
    """Charge diversity, duplicate and token budgets only to visible facts.

    For aggregate questions, an alternative session can outrank another
    snippet about the same event if the two scores are close enough.
    Hybrid retrieval can favor a new citation over another interpretation
    of an already selected message. Never raise a limit to fill a gap.
    """
    if cap < 1:
        raise ValueError(f"cap must be >= 1, got {cap}")
    labels = labels or {}
    # For aggregate requests, do not reinforce a shortlist dominated by one session.
    if prior_ids and origins and len({origins[k] for k in prior_ids if origins.get(k)}) < 2:
        prior_ids = frozenset()
    kept: list[RankedSnippet] = []
    counts: Counter[str] = Counter()
    used: set[str] = set()
    covered: set[int] = set()
    cited: set[str] = set()
    shown_raw: set[str] = set()
    related: set[str] = set()
    linked: set[tuple[str, str]] = set()
    remaining = list(enumerate(ranked))
    remaining.reverse()
    prefer_other_owner = prefer_independent and cap >= limit > 1 and len(named_owners) > 1

    def adjusted(hit: RankedSnippet) -> float:
        score = hit.score
        candidate = hit.candidate
        # Protect both leading results. Use corroboration to complete the
        # evidence set only after the initial pair has actually been shown.
        complete = prefer_independent and len(kept) >= 2
        if origins.get(candidate.source_id) in used:
            # A second event in this session may answer a different part
            # of the question. Index hints alone cannot establish coverage.
            redundant = candidate.visible_terms <= covered
            # Two independent retrieval channels agree on a requested
            # owner. Keep a diversity penalty, but do not bury a second
            # fact merely because it was mentioned in the same session.
            if complete and candidate.entity_id in named_owners and _dual_hit(candidate, limit):
                score -= 0.10
            else:
                score -= 0.30 if prefer_independent and not named_owners and redundant else 0.18
        atom = candidate.raw_payload
        if prefer_independent and isinstance(atom, AtomCard) and not cited.isdisjoint(atom.raw_event_ids):
            score -= 0.10
        elif linked and (candidate.entity_id, candidate.origin_session) in linked:
            score += 0.10
        elif candidate.source_id in related and not any(
            candidate.origin_session == h.candidate.origin_session for h in kept
        ):
            score += 0.18
        if (
            complete
            and candidate.source_id in prior_ids
            and "rerank" in hit.factors
            and _dual_hit(candidate, limit)
            and not (origins.get(candidate.source_id) and candidate.entity_id in named_owners)
            and isinstance(atom, AtomCard)
            and atom.raw_event_ids
            and atom.quote_event_id not in cited
            and cited.isdisjoint(atom.raw_event_ids)
            and candidate.origin_session
            and any(candidate.origin_session == h.candidate.origin_session for h in kept)
        ):
            # Support an independent message that was already near the top.
            score += 0.10
        return score

    while remaining and len(kept) < limit:
        index, hit = remaining.pop()
        c = hit.candidate
        if c.scope_key is not None and counts[c.scope_key] >= cap:
            continue
        if c.layer == "raw" and c.source_id in cited:
            continue
        atom = c.raw_payload
        if isinstance(atom, AtomCard) and (
            atom.quote_event_id in shown_raw or not shown_raw.isdisjoint(atom.raw_event_ids)
        ):
            continue
        text = c.text.strip()
        # Identical values for two requested owners are separate evidence.
        prefix = labels.get(c.scope_key or "", "")
        if not text or any(
            near_duplicate(text, p.candidate.text, threshold)
            for p in kept
            if not (prefix and p.candidate.scope_key in labels and p.candidate.scope_key != c.scope_key)
        ):
            continue
        if (
            prefer_other_owner
            and len(kept) == limit - 1
            and c.entity_id in named_owners
            and counts[c.entity_id] == len(kept)
            and remaining
        ):
            # Try a second requested owner once, after skipping rejected
            # rows. Keep this hit as the fallback if no alternative fits.
            prefer_other_owner = False
            others = set(named_owners) - {c.entity_id}
            remaining.append((index, hit))
            remaining.sort(key=lambda item: item[1].candidate.entity_id in others)
            continue
        # Atom and raw share a single allowance. In mixed searches they
        # can occur together, so debit each visible body from the same pot.
        bucket: BudgetBucket = "page_headline" if c.layer == "page_headline" else "atom"
        if not budget.try_charge(bucket, estimate_tokens(prefix + text)):
            continue
        kept.append(hit)
        if prefer_independent and len(kept) == 2 and limit > 2:
            related = _related_sessions(kept[0], ranked)
        if c.scope_key is not None:
            counts[c.scope_key] += 1
        if origin := origins.get(c.source_id):
            used.add(origin)
            covered.update(c.visible_terms)
        elif (
            len(kept) <= 2
            and c.origin_session
            and c.entity_id
            and c.entity_id in named_owners
            and c.lexical_rank is not None
            and c.vector_rank is not None
            and "rerank" in hit.factors
        ):
            # Only the first two visible hits can support a related message.
            # Later results cannot keep expanding a session down the list.
            linked.add((c.entity_id, c.origin_session))
        if c.layer == "raw":
            shown_raw.add(c.source_id)
        elif isinstance(atom, AtomCard):
            cited.add(atom.quote_event_id)
            cited.update(atom.raw_event_ids)
        if len(kept) < limit and (used or (prefer_independent and cited)):
            # Only a visible hit changes the weights. Rejected candidates
            # need no further sort. Break ties by original priority.
            remaining.sort(key=lambda item: (adjusted(item[1]), -item[0]))
    return kept


__all__ = ["DEFAULT_PER_ENTITY_CAP", "diversify", "select_for_prompt"]
