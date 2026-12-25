"""Owner and participant identities remain separate throughout the promotion lifecycle."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from octop_memory import Memory
from octop_memory.pipeline.extractor import CandidateExtractor
from octop_memory.pipeline.lifecycle.dreaming import run_entity_dreaming
from octop_memory.pipeline.promotion import PromotionWorker
from octop_memory.pipeline.promotion.fallback import run_fallback_pass
from octop_memory.pipeline.promotion.llm_hook import ModelEscalationHook
from octop_memory.ports.llm import MockLLMClient
from octop_memory.types import Candidate


@pytest.fixture(params=["sqlite", "postgres"])
def memory(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Memory]:
    config = (
        {"db_path": str(tmp_path / "roles.sqlite")}
        if request.param == "sqlite"
        else {"dsn": request.getfixturevalue("postgres_dsn")}
    )
    with closing(Memory("roles_" + uuid4().hex, request.param, config)) as store:
        try:
            yield store
        finally:
            if request.param == "postgres":
                store.backend.purge_namespace()


def _extract(memory: Memory, *, owner: bool, label: str = "Sport") -> Candidate:
    subject = {"name": "Riley", "entity_type": "Person", "role": "owner" if owner else "participant"}
    event = memory.add_raw("I play tennis.", event_type="user_message", payload={"speaker": subject})
    item = {
        "candidate_type": "Fact",
        "assertion": event.content,
        "verbatim_quote": event.content,
        "quote_event_id": event.id,
        "source_refs": [event.id],
        "subject": subject,
        "topics": [label],
        "confidence": "high",
        "importance": "medium",
        "recommended_action": "promote",
    }
    llm = MockLLMClient(default_response=json.dumps({"candidates": [item]}))
    [candidate] = CandidateExtractor(llm=llm).extract([event]).candidates
    return candidate


@pytest.mark.parametrize("owner_first", [True, False])
def test_same_name_and_assertion_survive_by_role_and_share_only_topics(memory: Memory, owner_first: bool) -> None:
    owner, participant = _extract(memory, owner=True), _extract(memory, owner=False)
    batch = [owner, participant] if owner_first else [participant, owner]
    memory.add_candidates(batch)
    worker = PromotionWorker(memory)
    assert worker.promote(batch).promoted == 2
    people = memory.list_entities(entity_type="Person")
    assert {(e.canonical_name, e.is_owner) for e in people} == {("Riley", True), ("Riley", False)}
    assert len(people) == 2
    for person in people:
        [alias] = memory.list_aliases(entity_id=person.id)
        assert alias.entity_type == "Person" and alias.is_owner is person.is_owner
        [atom] = memory.list_atoms(entity_id=person.id)
        assert atom.candidate_id == (owner.id if person.is_owner else participant.id)
        [topic] = memory.topics_for_atom(atom.id)
        assert topic.name == "Sport" and topic.atom_count == 2
    duplicate = _extract(memory, owner=False, label="Training")
    memory.add_candidate(duplicate)
    assert worker.promote([duplicate]).merged == 1
    assert len(memory.list_atoms()) == 2
    for person in people:
        [atom] = memory.list_atoms(entity_id=person.id)
        expected = {"Sport"} if person.is_owner else {"Sport", "Training"}
        assert {t.name for t in memory.topics_for_atom(atom.id)} == expected
    assert run_entity_dreaming(memory) == 2
    assert not memory.list_journal(action="entity_review")


def test_owner_never_becomes_an_alias_suggestion_or_selected_target_for_a_participant(memory: Memory) -> None:
    owner = _extract(memory, owner=True)
    memory.add_candidate(owner)
    assert PromotionWorker(memory).promote([owner]).promoted == 1
    [account] = memory.list_entities(entity_type="User")
    participant = replace(_extract(memory, owner=False), subject_name="R.", target_entity_id=account.id)
    memory.add_candidate(participant)
    llm = MockLLMClient(default_response=json.dumps({"entity_id": account.id}))
    worker = PromotionWorker(memory, llm_hook=ModelEscalationHook(llm))
    with pytest.raises(ValueError, match="account role"):
        worker.approve(participant, entity_id=account.id)
    assert worker.promote([participant]).promoted == 1
    assert not llm.calls
    assert len(memory.list_atoms(entity_id=account.id)) == 1


def test_old_draft_retains_role_and_rejections_are_scoped_to_the_person(memory: Memory) -> None:
    owner = _extract(memory, owner=True)
    participant = _extract(memory, owner=False)
    stale = replace(owner, status="needs_review", decided_at=datetime.now(UTC) - timedelta(days=9))
    memory.add_candidate(stale)
    memory.add_candidate(replace(owner, id="rejected", status="rejected"))
    memory.add_candidate(participant)
    result = run_fallback_pass(memory, rejection_threshold=1)
    assert result.stale_promoted == [owner.id]
    assert result.re_escalated == []
    [account] = memory.list_entities(entity_type="User")
    assert account.is_owner
    [alias] = memory.list_aliases(entity_id=account.id)
    assert alias.is_owner
    assert PromotionWorker(memory).promote_pending().promoted == 1
    assert len(memory.list_atoms()) == 2


@pytest.mark.parametrize("owner", [True, False])
def test_summary_respects_identity_and_page_keywords_do_not_retag_the_atom(memory: Memory, owner: bool) -> None:
    from octop_memory.pipeline.page.regenerator import regenerate_page

    candidate = _extract(memory, owner=owner)
    memory.add_candidate(candidate)
    assert PromotionWorker(memory).promote([candidate]).promoted == 1
    [atom] = memory.list_atoms()
    llm = MockLLMClient(default_response=json.dumps({"summary_markdown": "Plays tennis", "topics": ["Tennis"]}))
    assert regenerate_page(memory, atom.entity_id, llm=llm).success
    prompt = llm.calls[0].prompt
    role = "owner" if owner else "participant"
    assert f"account_role: {role}" in prompt and "entity_type: Person" in prompt
    assert [t.name for t in memory.topics_for_atom(atom.id)] == ["Sport"]


def test_unassigned_facts_are_never_treated_as_one_entity(memory: Memory) -> None:
    from octop_memory.domain.identity import UNASSIGNED_ENTITY_ID
    from octop_memory.pipeline.lifecycle import run_consolidation
    from octop_memory.pipeline.page.regenerator import regenerate_page

    for label in ("Airport", "Hotel"):
        memory.store("I check in at noon.", topic=label)
    memory.apply_entity_page_user_edit(UNASSIGNED_ENTITY_ID, summary_markdown="## My Notes\nKeep both.")
    assert run_consolidation(memory).atoms_deprecated == 0
    assert len(memory.list_atoms()) == 2
    llm = MockLLMClient(raise_on_call=True)
    result = regenerate_page(memory, UNASSIGNED_ENTITY_ID, llm=llm)
    assert result.success and "Keep both." in result.summary_markdown
    assert not llm.calls
    candidate = replace(_extract(memory, owner=False), subject_name="General", subject_entity_type="Fact")
    memory.add_candidate(candidate)
    result = PromotionWorker(memory, llm_hook=ModelEscalationHook(llm)).promote([candidate])
    assert result.promoted == 1
    assert result.decisions[0].atom.entity_id != UNASSIGNED_ENTITY_ID
    assert not llm.calls


def test_manual_replay_matches_evidence_only_and_never_resets_topic_edits(memory: Memory) -> None:
    from octop_memory.domain.identity import UNASSIGNED_ENTITY_ID

    original = memory.store("I check in at noon.", topic="Airport")
    [source] = memory.list_candidates()
    memory.store("I check in at noon.", topic="Hotel")
    draft = replace(source, id="replay", status="pending", decided_by=None, decided_at=None)
    memory.add_candidate(draft)
    assert original.atom_id
    memory.set_atom_topics(original.atom_id, ["Travel"])
    worker = PromotionWorker(memory)
    decision = worker.promote([draft]).decisions[0]
    assert decision.outcome.kind == "merge" and decision.outcome.matched_atom_id == original.atom_id
    assert [t.name for t in memory.topics_for_atom(original.atom_id)] == ["Travel"]
    assert memory.deprecate_atom(original.atom_id)
    stale = replace(draft, id="retired")
    memory.add_candidate(stale)
    assert worker.promote([stale]).needs_review == 1
    assert not run_fallback_pass(memory, stale_days=0).stale_promoted
    assert len(memory.list_atoms()) == 1
    assert not memory.list_aliases(entity_id=UNASSIGNED_ENTITY_ID)
