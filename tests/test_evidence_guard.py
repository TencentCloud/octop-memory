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


def _client(event: RawEvent, assertion: str) -> MockLLMClient:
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
    return MockLLMClient(default_response=json.dumps({"candidates": [item], "episodes": []}))


def _proposal(event: RawEvent, assertion: str) -> Candidate:
    [candidate] = CandidateExtractor(llm=_client(event, assertion)).extract([event]).candidates
    return candidate


@pytest.mark.parametrize(
    ("quote", "assertion", "risk"),
    [
        ("这个先不发，等下周再看。", "这个先发，等下周再看。", "polarity_changed"),
        ("I do not eat peanuts.", "The user eats peanuts.", "polarity_changed"),
        ("我喝茶。", "用户不喝茶。", "polarity_changed"),
        ("我喜欢绿茶，不喜欢红茶。", "用户喜欢红茶，不喜欢绿茶。", "negation_scope_changed"),
        ("I drink tea, not coffee.", "The user drinks coffee, not tea.", "negation_scope_changed"),
        ("我暂时只用邮件。", "用户长期只用邮件。", "qualifier_lost"),
        ("这次用英文周报。", "用户习惯用英文周报。", "qualifier_lost"),
        ("If it rains, I work at home.", "The user works at home.", "qualifier_lost"),
        ("I might use paper receipts.", "The user uses paper receipts.", "qualifier_lost"),
        ("以前备份文件到电脑，现在统一放在网盘。", "用户统一备份文件到电脑。", "outdated_preference"),
        ("以前备份文件到电脑，现在统一放在网盘。", "用户统一备份文件到网盘。", None),
        ("以前喜欢红茶，现在喜欢绿茶。", "用户喜欢红茶。", "outdated_preference"),
        ("I used to prefer tea, now I prefer coffee.", "The user prefers tea.", "outdated_preference"),
        ("之前9点，现在改到10点。", "用户约在9点。", "outdated_preference"),
        ("周报从8点改到9点。", "用户要求8点发周报。", "outdated_preference"),
        ("预算从5000元改为2000元。", "预算是5000元。", "outdated_preference"),
        ("周报从8点改到9点。", "用户要求9点发周报。", None),
        ("I moved lunch from 1 PM to 2 PM.", "Lunch is at 2 PM.", None),
        ("I moved lunch from 1 PM to 2 PM.", "Lunch is at 1 PM.", "outdated_preference"),
        ("I changed from tea to coffee.", "The user prefers tea.", "outdated_preference"),
        ("我在周末沿河跑步。", "Atlas 采用远程存储。", "no_shared_terms"),
        ("I enjoy sailing on weekends.", "The user lives in Boston.", "no_shared_terms"),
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
        ("我暂时不发版。", "发版", "incomplete_quote"),
        ("不再发送英文周报。", "发送英文周报。", "incomplete_quote"),
        ("I no longer drink tea.", "drink tea.", "incomplete_quote"),
        ("I dislike tea.", "like tea.", "incomplete_quote"),
        ("Do not ship now.", "ship now", "incomplete_quote"),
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
    service = MemoryService(memory, llm=_client(event, "这个先发，等下周再看。"))
    result = service.extract("one", promote=promote, regen_pages=False)
    assert result["candidates"] == 1
    if not promote:
        assert PromotionWorker(memory).promote_pending().needs_review == 1
    [held] = memory.list_candidates()
    assert held.status == "needs_review"
    assert held.promotion_reason == EVIDENCE_REVIEW_PREFIX + "polarity_changed"
    assert held.verbatim_quote == event.content
    assert held.target_entity_id is None
    assert not run_fallback_pass(memory, now=held.created_at + timedelta(days=10)).stale_promoted
    assert not memory.list_atoms()
    assert not memory.list_entities()


def test_review_is_explicit_and_old_drafts_are_rechecked(memory: Memory) -> None:
    event = memory.add_raw("Atlas 使用本地存储。", event_type="user_message")
    proposal = replace(_proposal(event, "Atlas 使用本地存储方案。"), importance="high", extractor_version="v2.8")
    legacy = replace(proposal, status="needs_review", promotion_reason="legacy")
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
        (_proposal(long, event.content), "quote_truncated"),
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
