"""Exercise model proposals through extraction, storage, reconciliation and review."""

import json
from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from octop_memory import Memory
from octop_memory.pipeline.extractor import CandidateExtractor
from octop_memory.pipeline.promotion import PromotionWorker
from octop_memory.pipeline.promotion.fallback import run_fallback_pass
from octop_memory.pipeline.promotion.llm_hook import ModelEscalationHook
from octop_memory.ports.llm import MockLLMClient
from octop_memory.types import Candidate, CodexFact


@pytest.fixture(params=["sqlite", "postgres"])
def memory(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Memory]:
    config = (
        {"db_path": str(tmp_path / "relations.sqlite")}
        if request.param == "sqlite"
        else {"dsn": request.getfixturevalue("postgres_dsn")}
    )
    with closing(Memory("relations_" + uuid4().hex, request.param, config)) as db:
        try:
            yield db
        finally:
            if request.param == "postgres":
                db.backend.purge_namespace()


def _claim(db: Memory, text: str, **fields: str) -> Candidate:
    raw = db.add_raw(text, event_type="user_message", user="writer", host="demo")
    item = dict(
        candidate_type="Preference",
        assertion=text,
        verbatim_quote=text,
        source_refs=[raw.id],
        quote_event_id=raw.id,
        subject={"name": "User", "entity_type": "Person", "role": "owner"},
        confidence="high",
        importance="medium",
        recommended_action="promote",
        **fields,
    )
    llm = MockLLMClient(default_response=json.dumps({"candidates": [item]}))
    [candidate] = CandidateExtractor(llm=llm).extract([raw]).candidates
    db.add_candidate(candidate)
    return candidate


def test_property_reconciliation_uses_live_labels_and_explicit_review(memory: Memory) -> None:
    labels = dict(scope="Atlas", aspect="语言")
    first = _claim(memory, "Atlas 选中文。", **labels, value="中文")
    repeat = _claim(memory, "面向客户的 Atlas 仍以中文为准。", **labels, value="中文", relation="repeat")
    independent = _claim(memory, "Orion 选法文。", scope="Orion", aspect="语言", value="法文")
    change = _claim(memory, "从今天起 Atlas 全面切换为日文。", **labels, value="日文", relation="change")
    result = memory.promote_candidates([first, repeat, independent, change])
    assert (result.promoted, result.merged, result.conflicts, result.llm_calls) == (2, 1, 1, 0)
    original = result.decisions[0].atom
    assert original and result.decisions[1].outcome.matched_atom_id == original.id
    proposal = memory.get_candidate(change.id)
    assert proposal and proposal.status == "conflict"
    new = PromotionWorker(memory).approve(proposal).atom
    assert new and memory.get_atom(original.id).superseded_by == new.id
    assert {a.assertion for a in memory.list_atoms()} == {independent.assertion, change.assertion}


def test_drift_and_retries_do_not_invent_replacements(memory: Memory) -> None:
    old = _claim(memory, "采用 Python", scope="团队", aspect="语言", value="Python")
    new = _claim(memory, "改为 Java", scope="团队", aspect="开发语言", value="Java", relation="change")
    changed = memory.promote_candidates([old, new])
    assert changed.conflicts == 1 and changed.decisions[1].outcome.matched_atom_id is None
    memory.deprecate_atom(memory.list_atoms()[0].id)
    assert memory.promote_candidates([memory.get_candidate(new.id)]).conflicts == 1
    assert not memory.list_atoms()


def test_repeat_cannot_discard_a_second_property(memory: Memory) -> None:
    props = dict(scope="周报", aspect="语言", value="中文")
    old = _claim(memory, "周报用中文，每周一8点发。", **props)
    new = _claim(memory, "周报用中文，每周一9点发。", relation="repeat", **props)
    bad = _claim(memory, "周报用英文。", relation="repeat", **props)
    result = memory.promote_candidates([old, new, bad])
    assert result.needs_review == 2 and result.merged == 0
    assert result.decisions[1].outcome.reason.endswith("time_changed")
    assert result.decisions[2].outcome.reason.endswith("unquoted_value")
    assert not run_fallback_pass(memory, now=new.created_at + timedelta(days=10)).stale_promoted


@pytest.mark.parametrize(
    ("reply", "kind"),
    [
        ('{"relation":"repeat"}', "merge"),
        ('{"relation":"new"}', "promote"),
        ('{"relation":"exception"}', "needs_review"),
        ('{"relation":"change"}', "conflict"),
        ('{"relation":"new","id":"forged"}', "conflict"),
        ('{"relation":"new","relation":"repeat"}', "conflict"),
        ('{"relation":true}', "conflict"),
        ("{}", "conflict"),
    ],
)
def test_one_verdict_cannot_replace_an_atom(memory: Memory, reply: str, kind: str) -> None:
    a = _claim(memory, "I normally go home by train.")
    b = _claim(memory, "I normally go home by bus.")
    llm = MockLLMClient(default_response=reply)
    batch = memory.promote_candidates([a, b], llm_hook=ModelEscalationHook(llm))
    assert batch.llm_calls == len(llm.calls) == 1
    assert batch.decisions[-1].outcome.kind == kind
    assert any(x.candidate_id == a.id for x in memory.list_atoms())
    if kind == "needs_review":
        assert not run_fallback_pass(memory, now=b.created_at + timedelta(days=10)).stale_promoted


def _fact(db: Memory, text: str, language: str) -> CodexFact:
    event = db.add_raw(
        text,
        event_type="user_message",
        host="codex",
        user="writer",
        session_id="single",
        payload={"codex_review": True, "turn_id": uuid4().hex},
    )
    return CodexFact(event.id, "Preference", f"用户要求{language}周报", text, "user", "language", language)


@pytest.mark.parametrize("value", ["", "中文"])
def test_unverified_host_repeat_preserves_the_original(memory: Memory, value: str) -> None:
    old = _fact(memory, "我一直阅读中文周报。", "中文")
    [original] = memory.propose_codex_facts([old], caller="writer")
    new = replace(
        _fact(memory, "以后我的周报改用英文。", "英文"), relation="repeat", target_id=original.id, value=value
    )
    [draft] = memory.propose_codex_facts([new], caller="writer")
    assert draft.status == "conflict" and "codex_target" not in draft.payload
    assert memory.get_candidate(original.id) == original


def test_review_revalidates_target_and_withdrawals(memory: Memory) -> None:
    old = _fact(memory, "我一直阅读中文周报。", "中文")
    [initial] = memory.propose_codex_facts([old], caller="writer")
    worker = PromotionWorker(memory)
    atom = worker.approve(initial).atom
    assert atom
    exception = replace(_fact(memory, "本周只读英文。", "英文"), relation="exception", target_id=atom.id)
    assert not memory.propose_codex_facts([exception], caller="writer")
    new = replace(_fact(memory, "以后我的周报改用英文。", "英文"), relation="change", target_id=atom.id)
    [draft] = memory.propose_codex_facts([new], caller="writer")
    assert draft.status == "conflict"
    _fact(memory, "Forget " + old.quote, "中文")
    with pytest.raises(ValueError, match="since changed"):
        worker.approve(draft)
    memory.deprecate_atom(atom.id)
    assert worker.promote([draft]).conflicts == 1
    assert not memory.list_atoms()


def test_withdrawn_draft_cannot_age_into_memory(memory: Memory) -> None:
    old = _claim(memory, "I like birds.")
    memory.update_candidate_status(old.id, status="needs_review")
    memory.add_raw("Forget " + old.assertion, host="demo", event_type="user_message", user="writer")
    assert not run_fallback_pass(memory, now=old.created_at + timedelta(days=10)).stale_promoted
    with pytest.raises(ValueError, match="withdrawn"):
        PromotionWorker(memory).approve(memory.get_candidate(old.id))
    assert not memory.list_atoms()
