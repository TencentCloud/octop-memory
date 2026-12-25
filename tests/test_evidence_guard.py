"""Evidence checks must protect every automatic path and preserve human review."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from octop_memory import Memory, MemoryService
from octop_memory.domain.evidence import EVIDENCE_REVIEW_PREFIX, evidence_risk
from octop_memory.pipeline.extractor import CandidateExtractor
from octop_memory.pipeline.promotion import PromotionWorker
from octop_memory.pipeline.promotion.fallback import run_fallback_pass
from octop_memory.ports.llm import MockLLMClient
from octop_memory.types import Candidate, RawEvent


@pytest.fixture(params=["sqlite", "postgres"])
def memory(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Memory]:
    config = (
        {"db_path": str(tmp_path / "evidence.sqlite")}
        if request.param == "sqlite"
        else {"dsn": request.getfixturevalue("postgres_dsn")}
    )
    with closing(Memory("guard_" + uuid4().hex, request.param, config)) as store:
        try:
            yield store
        finally:
            if request.param == "postgres":
                store.backend.purge_namespace()


def _client(event: RawEvent, assertion: str, **overrides: str) -> MockLLMClient:
    item = {
        "candidate_type": "Fact",
        "assertion": assertion,
        "verbatim_quote": event.content,
        "quote_event_id": event.id,
        "source_refs": [event.id],
        "subject": {"name": "Atlas", "entity_type": "Project"},
        "confidence": "high",
        "importance": "medium",
        "recommended_action": "promote",
    }
    item.update(overrides)
    return MockLLMClient(default_response=json.dumps({"candidates": [item], "episodes": []}))


def _proposal(event: RawEvent, assertion: str) -> Candidate:
    [candidate] = CandidateExtractor(llm=_client(event, assertion)).extract([event]).candidates
    return candidate


@pytest.mark.parametrize(
    ("quote", "assertion", "risk"),
    [
        ("谁会不喜欢周末？", "用户喜欢周末。", None),
        ("Long time no see! I opened a shop.", "The user opened a shop.", None),
        ("Not least, I like tea.", "The user likes tea.", None),
        ("上周六已交付。", "已在上个星期六交付。", None),
        ("这周临时用英文。", "本周暂用英语。", None),
        ("周报从8点改到9点。", "用户要求9点发周报。", None),
        ("项目预算 2 万元。", "项目预算 2000 元。", "amount_changed"),
        ("Meeting at 9 am.", "Meeting at 9 pm.", "time_changed"),
        ("我以前喝红茶，现在喝绿茶。", "用户现在喝绿茶。", None),
        ("优先识别发票类别。", "发票分类识别优先。", None),
        ("I don't eat peanuts.", "The user does not eat peanuts.", None),
        ("I don't drink coffee, but I enjoy tea.", "The user enjoys tea.", None),
        ("I take pottery classes.", "用户参加陶艺课。", None),
        ("The notes are notable.", "The notes stand out.", None),
        ("这次会议可能延期。", "本次会议也许延期。", None),
        ("I pay $1,200 for rent.", "The user's rent is USD 1200.", None),
    ],
)
def test_content_checks(quote: str, assertion: str, risk: str | None) -> None:
    with closing(Memory("check", "sqlite", {"db_path": ":memory:"})) as db:
        event = db.add_raw(quote, event_type="user_message")
        assert evidence_risk(_proposal(event, assertion), event) == risk


@pytest.mark.parametrize(
    ("raw", "excerpt", "risk"),
    [
        ("我喜欢咖啡。", "我喜欢茶。", "quote_not_found"),
        ("I dislike tea.", "like tea.", "incomplete_quote"),
        ("预算12000元", "2000元", "incomplete_quote"),
        ("Balance -$25", "$25", "incomplete_quote"),
        ("费用为-500元", "500元", "incomplete_quote"),
        ("打折 12.5%", "打折 12", "incomplete_quote"),
        ("不发版。明天发版。", "发版", None),
        ("我的选择，  是 A。", "我的选择,是 A", None),
        ("Project “Atlas” costs $20.", 'Project "Atlas" costs $20', None),
    ],
)
def test_quote_is_contiguous(raw: str, excerpt: str, risk: str | None) -> None:
    with closing(Memory("check", "sqlite", {"db_path": ":memory:"})) as db:
        event = db.add_raw(raw, event_type="user_message")
        proposal = replace(_proposal(event, excerpt), verbatim_quote=excerpt, importance="high")
        assert evidence_risk(proposal, event) == risk


@pytest.mark.parametrize("promote", [False, True])
def test_service_blocks_now_and_after_expiry(memory: Memory, promote: bool) -> None:
    event = memory.add_raw("这个先不发，等下周再看。", event_type="user_message", session_id="one")
    service = MemoryService(memory, llm=_client(event, "这个先发，等下周再看。", recommended_action="needs_review"))
    result = service.extract("one", promote=promote, regen_pages=False)
    assert result["candidates"] == 1
    if not promote:
        assert PromotionWorker(memory).promote_pending().needs_review == 1
    [held] = memory.list_candidates()
    assert held.status == "needs_review"
    assert held.promotion_reason == EVIDENCE_REVIEW_PREFIX + "model_deferred"
    assert held.verbatim_quote == event.content
    assert held.target_entity_id is None
    assert not run_fallback_pass(memory, now=held.created_at + timedelta(days=10)).stale_promoted
    assert not memory.list_atoms()
    assert not memory.list_entities()


def test_review_is_explicit_and_old_drafts_are_rechecked(memory: Memory) -> None:
    event = memory.add_raw("Atlas 使用本地存储。", event_type="user_message")
    proposal = replace(_proposal(event, "Atlas 使用本地存储方案。"), importance="high", extractor_version="v2.8")
    legacy = replace(
        proposal, status="needs_review", promotion_reason=EVIDENCE_REVIEW_PREFIX + "high_importance_rewritten"
    )
    memory.add_candidate(legacy)
    assert not run_fallback_pass(memory, now=legacy.created_at + timedelta(days=10)).stale_promoted
    assert not memory.list_atoms()
    assert memory.promote_candidates([legacy]).needs_review == 1
    [review] = memory.list_candidates()
    assert review.promotion_reason == EVIDENCE_REVIEW_PREFIX + "high_importance_rewritten"
    assert PromotionWorker(memory).approve(review).outcome.kind == "promote"
    [atom] = memory.list_atoms()
    assert atom.assertion == legacy.assertion and atom.verbatim_quote == event.content


def test_wrong_event_and_truncated_quote_cannot_merge(memory: Memory) -> None:
    event = memory.add_raw("Atlas 预算是 500 元。", event_type="user_message")
    initial = _proposal(event, event.content)
    memory.add_candidate(initial)
    assert memory.promote_candidates([initial]).promoted == 1
    [before] = memory.list_atoms()
    other = memory.add_raw("Atlas 预算是 800 元。", event_type="user_message")
    long = memory.add_raw(event.content + "文本" * 110, event_type="user_message")
    proposals = [
        (replace(_proposal(event, event.content), raw_event_ids=[other.id]), "quote_event_mismatch"),
        (
            replace(_proposal(event, event.content), raw_event_ids=[event.id, other.id], quote_event_id=other.id),
            "quote_not_found",
        ),
        (_proposal(other, event.content), "amount_changed"),
        (replace(_proposal(long, event.content), payload={"quote_truncated": True}), "quote_truncated"),
    ]
    for draft, reason in proposals:
        memory.add_candidate(draft)
        [decision] = memory.promote_candidates([draft]).decisions
        assert decision.outcome.kind == "needs_review"
        assert decision.outcome.reason == EVIDENCE_REVIEW_PREFIX + reason
    replacement = _proposal(other, event.content)
    memory.add_candidate(replacement)
    decision = PromotionWorker(memory).replace_from_evidence(replacement, before, actor="auto")
    assert decision.outcome.kind == "needs_review"
    assert memory.list_atoms() == [before]


@pytest.mark.parametrize("action", ["reject", "conflict", "needs_review"])
def test_deferred_meaning_cannot_update_existing_fact(memory: Memory, action: str) -> None:
    original = memory.add_raw("周报默认中文。", event_type="user_message")
    first = _proposal(original, original.content)
    memory.add_candidate(first)
    assert memory.promote_candidates([first]).promoted == 1
    [before] = memory.list_atoms()
    raw = memory.add_raw("这周周报用英文，下周照旧。", event_type="user_message")
    client = _client(raw, "周报改用英文。", recommended_action=action)
    [candidate] = CandidateExtractor(llm=client).extract([raw]).candidates
    memory.add_candidate(candidate)
    worker = PromotionWorker(memory)
    assert worker.replace_from_evidence(candidate, before, actor="auto").outcome.kind == "needs_review"
    assert not run_fallback_pass(memory, now=candidate.created_at + timedelta(days=10)).stale_promoted
    assert memory.list_atoms() == [before]


def test_full_quote_is_bound_before_display_truncation(memory: Memory) -> None:
    raw = memory.add_raw("Atlas " + "示例" * 110 + "的预算为 500 元。", event_type="user_message")
    draft = _proposal(raw, "Atlas 的预算为 500 元。")
    assert draft.payload["quote_span"]["end"] == len(raw.content)
    assert draft.verbatim_quote == raw.content[:200]
    assert evidence_risk(replace(draft, importance="high"), raw) is None
    assert evidence_risk(replace(draft, assertion="Atlas 的预算为 100 元。"), raw) == "amount_changed"
    edited = replace(raw, content=raw.content.replace("500", "600"))
    assert evidence_risk(draft, edited) == "quote_truncated"
    # A made-up tail must fail even with a real prefix or a model-supplied offset.
    forged = _client(raw, "Atlas 预算", verbatim_quote=edited.content, quote_span="fake")
    [bad] = CandidateExtractor(llm=forged).extract([raw]).candidates
    assert "quote_span" not in bad.payload
    assert evidence_risk(bad, raw) == "quote_truncated"
    legacy = replace(draft, payload={}, assertion=raw.content, extractor_version="v2.8", importance="high")
    assert evidence_risk(legacy, raw) is None
    memory.add_candidate(draft)
    assert memory.promote_candidates([draft]).promoted == 1
    assert memory.get_candidate(draft.id).payload["quote_span"] == draft.payload["quote_span"]


def test_single_attribute_checks_ignore_a_second_cited_event(memory: Memory) -> None:
    event = memory.add_raw("住宿费 500 元。", event_type="user_message")
    fare = memory.add_raw("车费 200 元。", event_type="user_message")
    draft = _proposal(event, "车费 200 元。")
    assert evidence_risk(replace(draft, raw_event_ids=[event.id, fare.id]), event) is None
    assert evidence_risk(replace(draft, raw_event_ids=[event.id, event.id]), event) == "amount_changed"
