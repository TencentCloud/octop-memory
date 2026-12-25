"""Codex proposals must respect withdrawals and preserve valid legacy approval targets."""

from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from octop_memory import Memory
from octop_memory.pipeline.promotion import PromotionWorker
from octop_memory.pipeline.promotion.fallback import run_fallback_pass
from octop_memory.types import CodexFact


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
