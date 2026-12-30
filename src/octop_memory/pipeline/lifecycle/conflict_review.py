"""Read-only triage of recorded conflicts using the current promotion rules.

A finding is a hint for a reviewer, never authority to accept a draft, merge
evidence or retire an atom. The original decision and its journal stay intact.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from itertools import islice
from typing import TYPE_CHECKING, Literal

from octop_memory.domain.alias import normalize_alias
from octop_memory.domain.identity import UNASSIGNED_ENTITY_ID
from octop_memory.domain.retention import eligible_origins, withdrawal_target
from octop_memory.pipeline.promotion.checks import check_conflict, check_entity, check_evidence, check_value
from octop_memory.pipeline.promotion.comparison import different_objects, different_values, direct_opposition
from octop_memory.pipeline.recall.suppress import manual_recall_policy

if TYPE_CHECKING:
    from octop_memory.core import Memory
    from octop_memory.types import Candidate


@dataclass(frozen=True)
class ConflictReview:
    """Opaque references and fixed reason codes only. Never include quotes or free-form model output."""

    candidate_id: str
    verdict: Literal[
        "coexistence_review", "conflict", "duplicate", "evidence_blocked", "unresolved_entity", "needs_review"
    ]
    reason: str
    entity_id: str | None = None
    matched_atom_id: str | None = None


def review_conflicts(
    memory: Memory,
    *,
    candidate_ids: Iterable[str] | None = None,
    limit: int = 20,
) -> tuple[ConflictReview, ...]:
    """Review the most recent conflicts or a caller-selected batch in this namespace.

    Consume at most `limit` IDs including repeats and missing or resolved drafts.
    Use explicit batches of IDs to walk a backlog. No cursor, journal or state is written.
    """
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("limit must be an integer between 1 and 100")
    if candidate_ids is None:
        candidates = memory.list_candidates(status="conflict", limit=limit)
    else:
        candidates = [
            row
            for key in dict.fromkeys(islice(candidate_ids, limit))
            if (row := memory.get_candidate(key)) is not None and row.status == "conflict"
        ]
    return tuple(_review(memory, row) for row in candidates)


def _blocked(memory: Memory, candidate: Candidate, demoted: set[str]) -> bool:
    return bool(
        candidate.payload.get("manual_revision")
        or withdrawal_target(candidate.assertion)
        or withdrawal_target(candidate.verbatim_quote)
        or not demoted.isdisjoint(candidate.raw_event_ids)
        or check_evidence(candidate, evidence_store=memory)
    )


def _review(memory: Memory, candidate: Candidate) -> ConflictReview:
    key = candidate.id
    demoted = set(manual_recall_policy(memory).get("demoted_raw_ids", ()))
    if _blocked(memory, candidate, demoted):
        return ConflictReview(key, "evidence_blocked", "candidate_evidence")
    entity_id = candidate.target_entity_id
    if (
        not entity_id
        or entity_id == UNASSIGNED_ENTITY_ID
        or check_entity(candidate, resolver=memory).entity_id != entity_id
    ):
        return ConflictReview(key, "unresolved_entity", "candidate_owner")
    if check_value(candidate):
        return ConflictReview(key, "needs_review", "low_value")
    # A new match must never stand in for a missing or no-longer-eligible historical one.
    history = memory.list_journal(action="conflict", target_candidate_id=key, limit=1)
    if not history or not history[0].target_atom_id:
        return ConflictReview(key, "needs_review", "unverified_target")
    target = memory.get_atom(history[0].target_atom_id)
    if target is None or target.deprecated_at or target.superseded_by:
        return ConflictReview(key, "needs_review", "stale_target")
    if history[0].target_entity_id != entity_id or target.entity_id != entity_id:
        return ConflictReview(key, "unresolved_entity", "target_owner")
    original = memory.get_candidate(target.candidate_id)
    if (
        not original
        or original.status != "promoted"
        or original.assertion != target.assertion
        or original.verbatim_quote != target.verbatim_quote
        or original.quote_event_id != target.quote_event_id
        or original.raw_event_ids != target.raw_event_ids
        or _blocked(memory, original, demoted)
        or target.id not in eligible_origins(memory.backend, [target])
    ):
        return ConflictReview(key, "evidence_blocked", "target_evidence")
    if original.target_entity_id != entity_id or check_entity(original, resolver=memory).entity_id != entity_id:
        return ConflictReview(key, "unresolved_entity", "target_owner")
    # check_conflict scans up to 200 unlabelled facts. Do not infer independence
    # from the absence of a match when that scan could have been truncated.
    if len(memory.list_atoms(entity_id=entity_id, limit=201)) > 200:
        return ConflictReview(key, "needs_review", "comparison_limit")
    outcome = check_conflict(candidate, entity_id=entity_id, atom_lookup=memory)
    if outcome and outcome.matched_atom_id and outcome.matched_atom_id != target.id:
        return ConflictReview(key, "needs_review", "changed_match")
    # A concurrent reviewer or a withdrawal can invalidate any opinion on this pair.
    if (
        memory.get_candidate(key) != candidate
        or memory.get_atom(target.id) != target
        or memory.get_candidate(original.id) != original
    ):
        return ConflictReview(key, "needs_review", "changed_record")
    demoted = set(manual_recall_policy(memory).get("demoted_raw_ids", ()))
    if _blocked(memory, candidate, demoted) or _blocked(memory, original, demoted):
        return ConflictReview(key, "evidence_blocked", "changed_evidence")
    if direct_opposition(normalize_alias(candidate.assertion), normalize_alias(target.assertion)):
        return ConflictReview(key, "conflict", "direct_opposition", entity_id, target.id)
    if different_values(candidate, target, original.payload.get("value")):
        return ConflictReview(key, "conflict", "different_values", entity_id, target.id)
    if outcome is not None:
        if outcome.kind == "merge":
            return ConflictReview(key, "duplicate", "verified_repeat", entity_id, target.id)
        if outcome.confirmed_target:
            return ConflictReview(key, "conflict", "property_change", entity_id, target.id)
        return ConflictReview(key, "needs_review", "ambiguous_comparison")
    # A missing rule match alone is not evidence of independence. Require
    # positive evidence from both assertions and both of their own sources.
    if different_objects(candidate, target):
        return ConflictReview(key, "coexistence_review", "distinct_objects", entity_id, target.id)
    return ConflictReview(key, "needs_review", "no_current_rule_match")
