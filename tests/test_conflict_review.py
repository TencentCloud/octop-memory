"""Conservative triage of old conflicts on both relational backends."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import pytest

from octop_memory import Memory
from octop_memory.domain.retention import MANUAL_DOCUMENTS_RECALL_KEY
from octop_memory.pipeline.lifecycle import conflict_review
from octop_memory.pipeline.lifecycle.conflict_review import ConflictReview, review_conflicts
from octop_memory.pipeline.promotion.checks import PromotionOutcome
from octop_memory.types import AtomCard, Candidate, JournalEntry


@pytest.fixture(params=["sqlite", "postgres"])
def memory(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Memory]:
    config = (
        {"db_path": str(tmp_path / "review.sqlite")}
        if request.param == "sqlite"
        else {"dsn": request.getfixturevalue("postgres_dsn")}
    )
    with closing(Memory("review_" + uuid4().hex, request.param, config)) as store:
        try:
            yield store
        finally:
            if request.param == "postgres":
                store.backend.purge_namespace()


def _draft(memory: Memory, text: str, **payload: str) -> Candidate:
    event = memory.add_raw(text, event_type="user_message", host="chat", user="owner")
    return Candidate(
        id=uuid4().hex,
        raw_event_ids=[event.id],
        quote_event_id=event.id,
        verbatim_quote=text,
        assertion=text,
        candidate_type="Fact",
        status="pending",
        title=text,
        subject_name="User",
        subject_entity_type="Person",
        subject_is_owner=True,
        target_entity_id=None,
        importance="medium",
        confidence="high",
        recommended_action="promote",
        promotion_reason="",
        extractor_version="v2.8",
        created_at=event.timestamp,
        payload=payload,
    )


def _existing(memory: Memory, text: str = "Project Cedar requires signed releases.", **payload: str) -> AtomCard:
    draft = _draft(memory, text, **payload)
    memory.add_candidate(draft)
    atom = memory.promote_candidates([draft]).decisions[0].atom
    assert atom
    return atom


def _hold(memory: Memory, atom: AtomCard, draft: Candidate, *, journal: bool = True) -> Candidate:
    """Reproduce the older worker, which recorded a target even for a tentative conflict."""
    draft.status = "conflict"
    draft.target_entity_id = atom.entity_id
    draft.promotion_reason = "Old comparison contains confidential text"
    memory.add_candidate(draft)
    if journal:
        memory.append_journal(
            JournalEntry(
                id=uuid4().hex,
                timestamp=draft.created_at,
                action="conflict",
                actor="rule",
                target_entity_id=atom.entity_id,
                target_atom_id=atom.id,
                target_candidate_id=draft.id,
            )
        )
    return draft


def test_review_is_read_only_and_does_not_authorize_coexistence(memory: Memory) -> None:
    old = _existing(memory)
    other = _hold(memory, old, _draft(memory, "Project Maple requires signed releases."))
    unresolved = _hold(memory, old, _draft(memory, "The new default has changed to email."))
    before = memory.list_atoms(), memory.list_candidates(), memory.list_journal()
    ids = [other.id, unresolved.id]
    result = review_conflicts(memory, candidate_ids=ids)
    assert result == (
        ConflictReview(other.id, "coexistence_review", "distinct_objects", old.entity_id, old.id),
        ConflictReview(unresolved.id, "needs_review", "no_current_rule_match"),
    )
    assert review_conflicts(memory, candidate_ids=ids) == result
    assert (memory.list_atoms(), memory.list_candidates(), memory.list_journal()) == before
    assert "confidential" not in repr(result) and "Maple" not in repr(result)


def test_same_evidence_does_not_override_a_conflict(memory: Memory) -> None:
    old = _existing(memory, "I allow visitors.")
    repeat = _hold(memory, old, _draft(memory, old.assertion))
    contrary = _hold(memory, old, _draft(memory, "I do not allow visitors."))
    assert review_conflicts(memory, candidate_ids=[repeat.id, contrary.id]) == (
        ConflictReview(repeat.id, "duplicate", "verified_repeat", old.entity_id, old.id),
        ConflictReview(contrary.id, "conflict", "direct_opposition", old.entity_id, old.id),
    )
    assert memory.list_atoms() == [old]


def test_real_change_is_never_suggested_as_an_independent_fact(memory: Memory) -> None:
    labels = {"scope": "Newsletter", "aspect": "title color"}
    old = _existing(memory, "Newsletter title color is blue.", value="blue", **labels)
    draft = _hold(
        memory, old, _draft(memory, "Newsletter title color is red.", value="red", relation="change", **labels)
    )
    assert review_conflicts(memory) == (
        ConflictReview(draft.id, "conflict", "different_values", old.entity_id, old.id),
    )


@pytest.mark.parametrize("where", ["old", "new", "invalid", "missing", "manual"])
def test_missing_unverified_or_revoked_source_is_never_reported_as_independent(memory: Memory, where: str) -> None:
    old = _existing(memory)
    draft = _draft(memory, "Project Maple requires signed releases.")
    if where == "invalid":
        draft.verbatim_quote = "not in this source"
    elif where == "missing":
        draft.raw_event_ids.append("missing-event")
    elif where == "manual":
        memory.set_meta(MANUAL_DOCUMENTS_RECALL_KEY, json.dumps({"demoted_raw_ids": old.raw_event_ids}))
    else:
        memory.add_raw(
            "Forget " + (old if where == "old" else draft).assertion,
            event_type="user_message",
            host="chat",
            user="owner",
        )
    _hold(memory, old, draft)
    (result,) = review_conflicts(memory)
    assert result.verdict == "evidence_blocked"
    assert result.entity_id is None and result.matched_atom_id is None


def test_no_retired_or_unverified_historical_target_can_be_replaced(memory: Memory) -> None:
    old = _existing(memory)
    stale = _hold(memory, old, _draft(memory, "Project Maple requires signed releases."))
    orphan = _hold(memory, old, _draft(memory, "Project Elm requires signed releases."), journal=False)
    assert memory.deprecate_atom(old.id)
    assert review_conflicts(memory, candidate_ids=[stale.id, orphan.id]) == (
        ConflictReview(stale.id, "needs_review", "stale_target"),
        ConflictReview(orphan.id, "needs_review", "unverified_target"),
    )


def test_absent_or_different_owner_prevents_a_suggestion(memory: Memory) -> None:
    old = _existing(memory)
    draft = _draft(memory, "Project Maple requires signed releases.")
    draft.subject_name = "Other"
    draft.subject_is_owner = False
    _hold(memory, old, draft)
    assert review_conflicts(memory) == (ConflictReview(draft.id, "unresolved_entity", "candidate_owner"),)
    assert memory.update_candidate_status(draft.id, status="conflict", target_entity_id=None)
    assert review_conflicts(memory) == (ConflictReview(draft.id, "unresolved_entity", "candidate_owner"),)


def test_batch_limit_applies_even_to_missing_repeated_or_decided_rows(memory: Memory) -> None:
    old = _existing(memory)
    draft = _hold(memory, old, _draft(memory, "Project Maple requires signed releases."))
    ids = iter(["unknown", old.candidate_id, draft.id, draft.id, "tail"])
    assert review_conflicts(memory, candidate_ids=ids, limit=4) == review_conflicts(memory, limit=1)
    assert next(ids) == "tail"
    for limit in (-1, 0, 101, True):
        with pytest.raises(ValueError):
            review_conflicts(memory, limit=limit)
    assert memory.update_candidate_status(draft.id, status="rejected")
    assert review_conflicts(memory, candidate_ids=[draft.id]) == ()


def test_withdrawal_during_rule_comparison_vetoes_a_suggestion(memory: Memory, monkeypatch: pytest.MonkeyPatch) -> None:
    old = _existing(memory)
    draft = _hold(memory, old, _draft(memory, "Project Maple requires signed releases."))

    def withdraw(*args: object, **kwargs: object) -> PromotionOutcome | None:
        memory.add_raw("Forget " + draft.assertion, event_type="user_message", host="chat", user="owner")
        return None

    monkeypatch.setattr(conflict_review, "check_conflict", withdraw)
    assert review_conflicts(memory) == (ConflictReview(draft.id, "evidence_blocked", "changed_evidence"),)


def test_a_new_match_is_not_the_recorded_conflict(memory: Memory) -> None:
    old = _existing(memory)
    text = "Project Maple requires signed releases."
    held = _hold(memory, old, _draft(memory, text))
    _existing(memory, text)
    assert review_conflicts(memory) == (ConflictReview(held.id, "needs_review", "changed_match"),)


def test_wide_entity_abstains_if_rule_comparison_would_truncate(
    memory: Memory, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = _existing(memory)
    held = _hold(memory, old, _draft(memory, "Project Maple requires signed releases."))

    def simulate_full_scan(*, entity_id: str, limit: int) -> list[AtomCard]:
        assert entity_id == old.entity_id
        assert limit == 201
        return [old] * limit

    monkeypatch.setattr(memory, "list_atoms", simulate_full_scan)
    assert review_conflicts(memory) == (ConflictReview(held.id, "needs_review", "comparison_limit"),)
