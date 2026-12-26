"""Codex proposals must respect withdrawals and preserve valid legacy approval targets."""

import json
from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from octop_memory import Memory, MemoryService
from octop_memory.pipeline.promotion import PromotionWorker
from octop_memory.pipeline.promotion.fallback import run_fallback_pass
from octop_memory.pipeline.promotion.llm_hook import ModelEscalationHook
from octop_memory.pipeline.recall import evidence
from octop_memory.ports.llm import MockLLMClient
from octop_memory.types import Candidate, CodexFact


@pytest.fixture(params=["sqlite", "postgres"])
def memory(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Memory]:
    config = (
        {"db_path": str(tmp_path / "withdrawals.sqlite")}
        if request.param == "sqlite"
        else {"dsn": request.getfixturevalue("postgres_dsn")}
    )
    with closing(Memory("withdraw_" + uuid4().hex, request.param, config)) as store:
        try:
            yield store
        finally:
            if request.param == "postgres":
                store.backend.purge_namespace()


def _fact(memory: Memory, text: str, user: str = "writer") -> CodexFact:
    event = memory.add_raw(
        text,
        event_type="user_message",
        host="codex",
        user=user,
        session_id="codex:one",
        payload={"turn_id": uuid4().hex, "codex_review": True},
    )
    return CodexFact(event.id, "Preference", "用户习惯阅读中文版周报。", text, "user", "report language", "中文")


def test_withdrawn_turn_is_not_evidence_even_on_retry(memory: Memory) -> None:
    fact = _fact(memory, "我平时看中文周报。")
    [draft] = memory.propose_codex_facts([fact], caller="writer")
    control = _fact(memory, "Forget " + fact.quote)
    for blocked in (fact, control):
        with pytest.raises(ValueError, match="unavailable"):
            memory.propose_codex_facts([blocked], caller="writer")
        with pytest.raises(ValueError, match="unavailable"):
            memory.propose_quote(blocked.event_id, blocked.quote, caller="writer", kind="Preference")
    assert [c.id for c in memory.list_candidates()] == [draft.id]
    # A later statement is fresh evidence. Do not fold it back into the hidden draft.
    fresh = _fact(memory, fact.quote)
    [new] = memory.propose_codex_facts([fresh], caller="writer")
    assert new.id != draft.id and new.raw_event_ids == [fresh.event_id]


@pytest.mark.parametrize("action", ["withdraw", "retire"])
def test_history_lookup_cannot_keep_a_newly_hidden_atom(
    memory: Memory, monkeypatch: pytest.MonkeyPatch, action: str
) -> None:
    fact = _fact(memory, "我平时看中文周报。")
    [draft] = memory.propose_codex_facts([fact], caller="writer")
    atom = PromotionWorker(memory).approve(draft).atom
    assert atom is not None
    raw = memory.add_raw("周报上次是周六写的。", session_id="old", event_type="user_message")
    service = MemoryService(memory, config={"recall": {"raw_policy": "always"}})
    assert [s.source_id for s in service.recall("周报", thread_id="new").snippets] == [atom.id]
    search = evidence.search_evidence

    def hide_during_lookup(*args: Any, **kwargs: Any) -> Any:
        hits = search(*args, **kwargs)
        if action == "withdraw":
            _fact(memory, "Forget " + fact.quote)
        else:
            memory.deprecate_atom(atom.id)
        return hits

    monkeypatch.setattr(evidence, "search_evidence", hide_during_lookup)
    result = service.recall("周报", thread_id="new", include_evidence=True)
    assert [s.source_id for s in result.snippets] == [raw.id]
    assert atom.assertion not in result.rendered


def test_review_uses_the_complete_persisted_proposal(memory: Memory) -> None:
    worker = PromotionWorker(memory)
    first = _fact(memory, "我平时看中文周报。")
    [snapshot] = memory.propose_codex_facts([first], caller="writer")
    repeat = replace(_fact(memory, "周报我一直看中文。"), relation="repeat", target_id=snapshot.id)
    [updated] = memory.propose_codex_facts([repeat], caller="writer")
    assert updated == memory.get_candidate(snapshot.id)
    assert updated.raw_event_ids == [first.event_id, repeat.event_id]
    with pytest.raises(ValueError, match="changed"):
        worker.approve(snapshot)
    _fact(memory, "Forget " + repeat.quote)
    with pytest.raises(ValueError, match="withdrawn"):
        worker.approve(updated)
    with pytest.raises(ValueError, match="changed"):
        worker.approve(snapshot)
    assert worker.promote([snapshot]).needs_review == 1
    assert not memory.list_atoms()
    assert not memory.related_codex_facts("writer", ["周报"])
    assert memory.get_candidate(snapshot.id) == updated


@pytest.mark.parametrize("verdict", ["new", "repeat", "conflict", "exception"])
def test_repeat_during_model_comparison_invalidates_the_decision(memory: Memory, verdict: str) -> None:
    other = _fact(memory, "用户习惯阅读英文版周报。")
    old = memory.propose_quote(other.event_id, other.quote, caller="writer", kind="Preference")
    original = PromotionWorker(memory).approve(old).atom
    first = _fact(memory, "我平时看中文周报。")
    [snapshot] = memory.propose_codex_facts([first], caller="writer")
    repeat = replace(_fact(memory, "周报我一直看中文。"), relation="repeat", target_id=snapshot.id)

    def interleave(prompt: str) -> str:
        assert snapshot.assertion in prompt
        memory.propose_codex_facts([repeat], caller="writer")
        return "pair"

    model = MockLLMClient(key_fn=interleave, default_response=json.dumps({"relation": verdict}))
    result = PromotionWorker(memory, llm_hook=ModelEscalationHook(model)).promote([snapshot])
    assert result.needs_review == result.llm_calls == len(model.calls) == 1
    assert memory.list_atoms() == [original]
    saved = memory.get_candidate(snapshot.id)
    assert saved and saved.status == "needs_review" and saved.raw_event_ids == [first.event_id, repeat.event_id]
    assert saved.promotion_reason == snapshot.promotion_reason


@pytest.mark.parametrize("legacy", [False, True], ids=["receipt", "pre-receipt"])
def test_retry_cannot_return_a_withdrawn_secondary_citation(
    memory: Memory, monkeypatch: pytest.MonkeyPatch, legacy: bool
) -> None:
    first = _fact(memory, "我平时看中文周报。")
    [draft] = memory.propose_codex_facts([first], caller="writer")
    repeat = replace(_fact(memory, "周报我一直看中文。"), relation="repeat", target_id=draft.id)
    [updated] = memory.propose_codex_facts([repeat], caller="writer")
    if legacy:
        # Simulate an installation with fixed candidate slots but no reconciliation receipts.
        get_meta = memory.get_meta
        monkeypatch.setattr(memory, "get_meta", lambda key: None if key.startswith("codex.facts.") else get_meta(key))
    _fact(memory, "Forget " + repeat.quote)
    with pytest.raises(ValueError, match="unavailable"):
        memory.propose_codex_facts([first], caller="writer")
    assert memory.list_candidates() == [updated]


def test_repeat_receipt_cannot_replay_a_withdrawn_original(memory: Memory) -> None:
    first = _fact(memory, "我平时看中文周报。")
    [draft] = memory.propose_codex_facts([first], caller="writer")
    repeat = replace(_fact(memory, "周报我一直看中文。"), relation="repeat", target_id=draft.id)
    memory.propose_codex_facts([repeat], caller="writer")
    _fact(memory, "Forget " + first.quote)
    with pytest.raises(ValueError, match="unavailable"):
        memory.propose_codex_facts([repeat], caller="writer")


def test_legacy_quote_retry_checks_appended_evidence(memory: Memory) -> None:
    first = _fact(memory, "我平时看中文周报。")
    draft = memory.propose_quote(first.event_id, first.quote, caller="writer", kind="Preference")
    repeat = _fact(memory, "周报我一直看中文。")
    memory.backend.append_codex_evidence(draft, None, repeat.event_id, repeat.quote)
    _fact(memory, "Forget " + repeat.quote)
    with pytest.raises(ValueError, match="unavailable"):
        memory.propose_quote(first.event_id, first.quote, caller="writer", kind="Preference")


def test_change_arriving_after_fallback_scan_preserves_its_target(
    memory: Memory, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = _fact(memory, "我平时看中文周报。")
    [draft] = memory.propose_codex_facts([first], caller="writer")
    change = replace(
        _fact(memory, "我的周报以后使用英文。"),
        assertion="用户习惯阅读英文版周报。",
        value="英文",
        relation="change",
        target_id=draft.id,
    )
    promote_stale = PromotionWorker.promote_stale

    def interleave(worker: PromotionWorker, candidate: Candidate, *, when: datetime) -> bool:
        # The new conflict commits after selection, before the expiry transaction begins.
        [conflict] = memory.propose_codex_facts([change], caller="writer")
        assert conflict.payload["codex_target"] == draft.id
        return promote_stale(worker, candidate, when=when)

    monkeypatch.setattr(PromotionWorker, "promote_stale", interleave)
    assert not run_fallback_pass(memory, now=draft.created_at + timedelta(days=10)).stale_promoted
    assert memory.get_candidate(draft.id) == draft
    assert not memory.list_atoms()
    [saved] = memory.list_candidates(status="conflict")
    promoted = PromotionWorker(memory).approve(saved).atom
    assert promoted and promoted.assertion == change.assertion


@pytest.mark.parametrize("live", [False, True], ids=["draft", "atom"])
def test_reconciliation_filters_every_citation(memory: Memory, live: bool) -> None:
    first = _fact(memory, "我平时看中文周报。")
    [draft] = memory.propose_codex_facts([first], caller="writer")
    atom = PromotionWorker(memory).approve(draft).atom if live else None
    target = atom.id if atom else draft.id
    repeat = replace(_fact(memory, "周报我一直看中文。"), relation="repeat", target_id=target)
    [old] = memory.propose_codex_facts([repeat], caller="writer")
    assert old.id == draft.id
    _fact(memory, "Forget " + repeat.quote, user="someone-else")
    [visible] = memory.related_codex_facts("writer", ["周报"])
    assert visible["target_id"] == target
    assert not {"raw_event_ids", "quote_event_id", "verbatim_quote"}.intersection(visible)
    _fact(memory, "Forget " + repeat.quote)
    assert memory.related_codex_facts("writer", ["周报"]) == []
    # A stale target supplied directly cannot append new evidence to a withdrawn fact.
    stale = replace(_fact(memory, first.quote), relation="repeat", target_id=target)
    memory.propose_codex_facts([stale], caller="writer")
    stored = memory.get_candidate(draft.id)
    assert stored and stored.raw_event_ids == [first.event_id, repeat.event_id]
    if atom:
        original = memory.get_atom(atom.id)
        assert original and original.raw_event_ids == stored.raw_event_ids and not original.deprecated_at


@pytest.mark.parametrize("legacy_quote", [True, False], ids=["unlabelled-atom", "draft"])
def test_legacy_target_stays_reviewable_after_expiry(memory: Memory, legacy_quote: bool) -> None:
    worker = PromotionWorker(memory)
    first = _fact(memory, "我平时看中文周报。")
    if legacy_quote:
        old = memory.propose_quote(first.event_id, first.quote, caller="writer", kind="Preference")
        atom = worker.approve(old).atom
        assert atom
        target = atom.id
    else:
        [old] = memory.propose_codex_facts([first], caller="writer")
        target = old.id
    # Older host-facts/v2 recorded the target but no relation field.
    change = _fact(memory, "我的周报以后使用英文。")
    conflict = replace(
        old,
        id=str(uuid4()),
        status="conflict",
        extractor_version="host-facts/v2",
        raw_event_ids=[change.event_id],
        quote_event_id=change.event_id,
        verbatim_quote=change.quote,
        assertion="用户习惯阅读英文版周报。",
        payload={"scope": first.scope, "aspect": first.aspect, "value": "英文", "codex_target": target},
    )
    memory.add_candidate(conflict)
    assert not run_fallback_pass(memory, now=conflict.created_at + timedelta(days=11)).stale_promoted
    saved = memory.get_candidate(conflict.id)
    assert saved and saved.status == "conflict"
    approved = worker.approve(saved).atom
    assert approved and [a.id for a in memory.list_atoms()] == [approved.id]
