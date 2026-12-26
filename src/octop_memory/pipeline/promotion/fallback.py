"""M2.8 fallback rules — keep the review queue from rotting.

Two scheduled tasks the user can run via ``memory candidate fallback``:

1. **Stale needs_review → guarded promotion (D19)**
   An old draft may enter the same transactional write path at low
   confidence. Expiry grants no right to bypass evidence or replace a fact.

2. **Repeated rejections → re-escalate**
   Per design §8.3.3, when a candidate's normalized assertion has been
   rejected ``rejection_threshold`` times (default 2) in the past and
   re-appears as ``pending``, we flip it to ``needs_review`` rather
   than letting the rule path silently drop it again. The journal
   records the action so reviewers see the trail.

These functions are pure idempotent rule passes — no LLM calls. Safe to
run on a cron / Code Studio nightly task.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from octop_memory.domain.alias import normalize_alias
from octop_memory.pipeline.promotion import PromotionWorker
from octop_memory.types import (
    Candidate,
    JournalEntry,
)

if TYPE_CHECKING:
    from octop_memory.core import Memory


DEFAULT_STALE_DAYS = 7
DEFAULT_REJECTION_THRESHOLD = 2


@dataclass
class FallbackResult:
    """Aggregate of one ``run_fallback_pass`` invocation.

    ``stale_promoted`` are candidates auto-promoted from needs_review.
    ``re_escalated`` are pending candidates flipped to needs_review.
    """

    stale_promoted: list[str]
    re_escalated: list[str]


def run_fallback_pass(
    memory: Memory,
    *,
    now: datetime | None = None,
    stale_days: int = DEFAULT_STALE_DAYS,
    rejection_threshold: int = DEFAULT_REJECTION_THRESHOLD,
    limit: int = 200,
) -> FallbackResult:
    """Run both fallback tasks against the current memory namespace.

    Returns the aggregated :class:`FallbackResult`. Both tasks are
    idempotent — re-running the same day adds nothing once the queues
    are clean.
    """
    when = now or datetime.now(UTC)
    stale = _promote_stale_needs_review(
        memory,
        when=when,
        stale_days=stale_days,
        limit=limit,
    )
    re_esc = _re_escalate_repeated_rejections(
        memory,
        when=when,
        threshold=rejection_threshold,
        limit=limit,
    )
    return FallbackResult(stale_promoted=stale, re_escalated=re_esc)


# ---------------------------------------------------------------------------
# Task 1 — stale needs_review → auto-promote
# ---------------------------------------------------------------------------


def _promote_stale_needs_review(
    memory: Memory,
    *,
    when: datetime,
    stale_days: int,
    limit: int,
) -> list[str]:
    """Resolve stale drafts without changing the review state of blocked rows."""
    cutoff = when - timedelta(days=stale_days)
    worker = PromotionWorker(memory)
    promoted = []
    # Skip known targets cheaply. The worker rechecks after taking the writer
    # lock because a new proposal may arrive while processing this batch.
    pending: set[str] = getattr(memory.backend, "pending_codex_targets", set)()
    for cand in memory.list_candidates(status="needs_review", limit=limit):
        if cand.id in pending:
            continue
        anchor = cand.decided_at or cand.created_at
        if anchor.tzinfo is None:
            anchor = anchor.replace(tzinfo=UTC)
        if anchor <= cutoff and worker.promote_stale(cand, when=when):
            promoted.append(cand.id)
    return promoted


# Task 2 — repeated rejections → re-escalate to needs_review
# ---------------------------------------------------------------------------


def _re_escalate_repeated_rejections(
    memory: Memory,
    *,
    when: datetime,
    threshold: int,
    limit: int,
) -> list[str]:
    """Flip pending candidates whose assertion was rejected >= ``threshold`` times in the past.

    Implementation: scan all rejected candidates, build a frequency map
    of normalized assertions. For every pending candidate whose normalized
    assertion is in the map AND the count >= threshold, flip to
    needs_review and journal the escalation.
    """
    rejected = memory.list_candidates(status="rejected", limit=2_000)
    if not rejected:
        return []

    def key(c: Candidate) -> tuple[str, bool, str, str]:
        # Identical first-person text can refer to distinct people.
        name = "" if c.subject_is_owner else normalize_alias(c.subject_name)
        return c.subject_entity_type, c.subject_is_owner, name, normalize_alias(c.assertion)

    rejection_counts: dict[tuple[str, bool, str, str], int] = {}
    for r in rejected:
        if r.assertion.strip():
            sig = key(r)
            rejection_counts[sig] = rejection_counts.get(sig, 0) + 1

    if not rejection_counts:
        return []

    pending = memory.list_candidates(status="pending", limit=limit)
    escalated: list[str] = []
    for cand in pending:
        count = rejection_counts.get(key(cand), 0)
        if count < threshold:
            continue
        memory.update_candidate_status(
            cand.id,
            status="needs_review",
            decided_at=when,
            promotion_reason=(f"re-escalated: same assertion rejected {count} times previously"),
        )
        memory.append_journal(
            JournalEntry(
                id=str(uuid.uuid4()),
                timestamp=when,
                action="conflict",
                actor="rule",
                target_candidate_id=cand.id,
                note=f"re-escalated: prior_rejections={count} (threshold={threshold})",
            )
        )
        escalated.append(cand.id)
    return escalated


__all__ = [
    "DEFAULT_REJECTION_THRESHOLD",
    "DEFAULT_STALE_DAYS",
    "FallbackResult",
    "run_fallback_pass",
]
