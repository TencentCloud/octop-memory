"""An approved change of title has a separate effective date and review date."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from typing import Self

import pytest

from octop_memory import Memory, MemoryService
from octop_memory.domain.retention import eligible_origins
from octop_memory.domain.role_versions import cutoff_key, transition_day
from octop_memory.pipeline.promotion import PromotionWorker
from octop_memory.ports.llm.mock import MockLLMClient
from octop_memory.types import AtomCard, Candidate, JournalEntry

ANNOUNCEMENT = datetime(2026, 3, 10, 9, tzinfo=UTC)
REVIEW = ANNOUNCEMENT + timedelta(hours=1)
START = datetime(2026, 4, 1, tzinfo=timezone(timedelta(hours=8)))
QUOTE = "4 月 1 日由主管调任总监。"


class ReviewClock(datetime):
    instant = REVIEW

    @classmethod
    def now(cls, tz: tzinfo | None = None) -> Self:
        return cls.fromtimestamp(cls.instant.timestamp(), tz)


def _extract(
    db: Memory,
    content: str,
    quote: str,
    assertion: str,
    value: str,
    *,
    owner: bool = True,
    change_at: datetime | None = None,
    dated: bool = False,
    field: tuple[str, str] = ("工作", "职位"),
) -> Candidate:
    """Run the real extractor and promotion checks with one grounded proposal."""
    event = db.add_raw(
        content,
        event_type="user_message",
        host="review",
        session_id="roles",
        user="one",
        timestamp=change_at or ANNOUNCEMENT - timedelta(days=1),
    )
    proposal = {
        "candidate_type": "Fact",
        "assertion": assertion,
        "verbatim_quote": quote,
        "quote_event_id": event.id,
        "source_refs": [event.id],
        "subject": {
            "name": "User" if owner else "Nora",
            "entity_type": "Person",
            "role": "owner" if owner else "participant",
        },
        "scope": field[0],
        "aspect": field[1],
        "value": value,
        "relation": "change" if change_at else "new",
        "confidence": "high",
        "importance": "medium",
        "recommended_action": "promote",
    }
    if dated:
        proposal["retention"] = "dated"
    model = MockLLMClient(
        key_fn=lambda prompt: "extract" if "Candidate Memory Extractor" in prompt and event.id in prompt else "",
        responses={"extract": json.dumps({"candidates": [proposal]}, ensure_ascii=False)},
        default_response='{"episodes":[]}',
    )
    result = MemoryService(db, host="review", llm=model).extract("roles", regen_pages=False)
    assert not result.get("failure_reason") and result["events_extracted"] == 1
    (candidate,) = [c for c in db.list_candidates() if c.quote_event_id == event.id]
    return candidate


def _pending(
    db: Memory,
    *,
    owner: bool = True,
    dated: bool = False,
    prefix: str | None = None,
    quote: str = QUOTE,
    assertion: str | None = None,
) -> tuple[AtomCard, Candidate]:
    speaker, name = ("我", "用户") if owner else ("Nora", "Nora")
    original = f"{speaker}的当前职位是主管。"
    initial = _extract(db, original, original, f"{name}当前职位是主管。", "主管", owner=owner)
    assert initial.status == "promoted"
    (prior,) = db.list_atoms()
    message = (prefix or f"{speaker}在 3 月 10 日宣布，") + quote
    change = _extract(
        db,
        message,
        quote,
        assertion or f"{name}职位自 4 月 1 日起为总监。",
        "总监",
        owner=owner,
        change_at=ANNOUNCEMENT,
        dated=dated,
    )
    if assertion and not dated:
        # The extractor can defer a proposal with an unsupported date before
        # the conflict check. Both review paths need the same safeguards.
        assert change.status in {"conflict", "needs_review"}
    else:
        assert change.status == ("needs_review" if dated else "conflict")
    assert db.get_meta(cutoff_key(prior.id)) is None
    return prior, change


def _ask(db: Memory, instant: datetime, query: str = "我当前的职位是什么？") -> list[str]:
    return [s.source_id for s in MemoryService(db).recall(query, now=instant).snippets]


def _assert_unsupported_change_rejected(db: Memory, change: Candidate, prior: AtomCard) -> None:
    history = db.list_journal()
    with pytest.raises(ValueError, match="full source"):
        PromotionWorker(db, clock=ReviewClock).approve(change)
    assert db.get_candidate(change.id) == change
    assert db.list_atoms(include_deprecated=True) == [prior]
    assert db.get_meta(cutoff_key(prior.id)) is None
    assert db.list_journal() == history
    assert _ask(db, START) == [prior.id]


def _withdraw(db: Memory, change: Candidate, *, when: datetime = START + timedelta(days=1)) -> None:
    event = db.get_raw(change.quote_event_id)
    assert event is not None
    db.add_raw(
        "Forget " + event.content,
        event_type="user_message",
        host=event.host,
        session_id=event.session_id,
        user=event.user,
        timestamp=when,
    )


@pytest.mark.parametrize("dated", [False, True])
def test_approval_preserves_history_and_withdrawal_does_not_revive_the_old_role(
    dual_memory: Memory, dated: bool
) -> None:
    db = dual_memory
    prior, change = _pending(db, dated=dated)
    assert _ask(db, REVIEW) == [prior.id]
    decision = PromotionWorker(db, clock=ReviewClock).approve(change)
    new = decision.atom
    assert new and new.occurred_at == ANNOUNCEMENT and new.created_at == REVIEW
    assert db.get_meta(cutoff_key(prior.id)) == START.date().isoformat()
    assert {a.id for a in db.list_atoms()} == {prior.id, new.id}
    assert _ask(db, ANNOUNCEMENT + timedelta(days=10), "请简述我当前的职位。") == [prior.id]
    assert _ask(db, START - timedelta(microseconds=1)) == [prior.id]
    assert _ask(db, START) == [new.id]
    assert _ask(db, START + timedelta(days=1), "我在 3 月的职位是什么？") == [prior.id]
    _withdraw(db, change)
    after = START + timedelta(days=2)
    assert new.id not in eligible_origins(db.backend, [new])
    assert not _ask(db, after)
    assert not _ask(db, after, "主管")
    assert _ask(db, after, "截至 3 月 31 日，我的职位是什么？") == [prior.id]


def test_approval_is_atomic_even_if_recording_the_decision_fails(
    dual_memory: Memory, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = dual_memory
    prior, change = _pending(db)
    worker = PromotionWorker(db, clock=ReviewClock)
    history = db.list_journal()

    def fail(entry: JournalEntry) -> None:
        assert entry.action == "promote" and entry.target_candidate_id == change.id
        assert db.get_meta(cutoff_key(prior.id)) == START.date().isoformat()
        assert len(db.list_atoms()) == 2
        raise RuntimeError("journal unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(db, "append_journal", fail)
        with pytest.raises(RuntimeError, match="journal unavailable"):
            worker.approve(change)
    assert db.get_meta(cutoff_key(prior.id)) is None
    assert db.get_candidate(change.id) == change
    assert db.list_atoms(include_deprecated=True) == [prior]
    assert db.list_journal() == history
    assert _ask(db, START) == [prior.id]
    assert worker.approve(change).atom
    assert db.get_meta(cutoff_key(prior.id)) == START.date().isoformat()


def test_withdrawal_before_approval_does_not_end_the_previous_role(dual_memory: Memory) -> None:
    prior, change = _pending(dual_memory)
    _withdraw(dual_memory, change)
    with pytest.raises(ValueError, match="withdrawn"):
        PromotionWorker(dual_memory).approve(change)
    assert dual_memory.get_meta(cutoff_key(prior.id)) is None
    assert _ask(dual_memory, START + timedelta(days=2)) == [prior.id]


@pytest.mark.parametrize("dated", [False, True])
@pytest.mark.parametrize(
    ("assertion", "quote"),
    [
        ("用户的职位预计于 4 月 1 日变更为总监。", QUOTE),
        ("用户的职位将于 5 月 1 日变更为总监。", QUOTE),
        ("用户职位自 2 月 30 日起为总监。", QUOTE),
        ("用户当前职位是总监。", QUOTE),
        ("用户担任总监至 4 月 1 日。", QUOTE),
        ("用户职位自 3 月 10 日起为总监。", "由主管调任总监。"),
        ("用户自 4 月 1 日起由工程师调任总监。", QUOTE),
        (None, "4 月 1 日由工程师调任总监。"),
        (None, "4 月 1 日从副主管升任总监。"),
    ],
)
def test_an_unverified_transition_cannot_retire_the_current_role(
    dual_memory: Memory, assertion: str | None, quote: str, dated: bool
) -> None:
    prior, change = _pending(dual_memory, assertion=assertion, quote=quote, dated=dated)
    _assert_unsupported_change_rejected(dual_memory, change, prior)


def test_approving_cannot_fall_back_to_an_overwrite_when_the_old_proposal_is_missing(dual_memory: Memory) -> None:
    prior, change = _pending(dual_memory)
    event = dual_memory.get_raw(change.quote_event_id)
    assert transition_day(change, event, prior, None) is None
    with pytest.raises(ValueError, match="previous role"):
        transition_day(change, event, prior, None, approving=True)


@pytest.mark.parametrize("dated", [False, True])
def test_explicit_future_change_never_retires_a_role_on_review_day(dual_memory: Memory, dated: bool) -> None:
    db = dual_memory
    prior, change = _pending(db, assertion="用户的职位将于 4 月 1 日变更为总监。", dated=dated)
    assert change.status == ("needs_review" if dated else "conflict")
    new = PromotionWorker(db, clock=ReviewClock).approve(change).atom
    assert new and db.get_atom(prior.id) == prior
    assert db.get_meta(cutoff_key(prior.id)) == START.date().isoformat()
    assert _ask(db, ANNOUNCEMENT + timedelta(days=10)) == [prior.id]
    assert _ask(db, START) == [new.id]
    assert _ask(db, START + timedelta(days=1), "我在 3 月的职位是什么？") == [prior.id]


@pytest.mark.parametrize(
    ("claim", "before", "supported"),
    [
        ("User will be promoted to Director effective April 1, 2026.", "", True),
        ("User will be promoted to Director effective May 1, 2026.", "", False),
        ("User's job title will change to Director on April 1, 2026.", "from a Manager ", True),
        ("User's job title will change to Director on April 1, 2026.", "from Engineer ", False),
        ("User's job title will change from Engineer to Director on April 1, 2026.", "from Manager ", False),
    ],
)
def test_an_english_promotion_must_match_the_date_and_previous_title(
    dual_memory: Memory, claim: str, before: str, supported: bool
) -> None:
    field = ("Work", "Job title")
    original = "My job title is Manager."
    _extract(dual_memory, original, original, original, "Manager", field=field)
    (prior,) = dual_memory.list_atoms()
    quote = f"I will be promoted {before}to Director effective April 1, 2026."
    change = _extract(dual_memory, quote, quote, claim, "Director", field=field, change_at=ANNOUNCEMENT)
    assert change.status in {"conflict", "needs_review"}
    if not supported:
        _assert_unsupported_change_rejected(dual_memory, change, prior)
        return
    result = PromotionWorker(dual_memory, clock=ReviewClock).approve(change)
    assert result.atom
    assert dual_memory.get_meta(cutoff_key(prior.id)) == START.date().isoformat()
    assert _ask(dual_memory, REVIEW, "What is my job title?") == [prior.id]
    assert _ask(dual_memory, START, "What is my job title?") == [result.atom.id]


def test_a_dated_queue_position_keeps_ordinary_approval(dual_memory: Memory) -> None:
    field = ("Waiting list", "Position")
    original = "My position in the queue is 5th."
    _extract(dual_memory, original, original, original, "5th", field=field)
    (prior,) = dual_memory.list_atoms()
    text = "My position in the queue changed to 4th on March 10, 2026."
    change = _extract(dual_memory, text, text, text, "4th", field=field, change_at=ANNOUNCEMENT)
    assert change.status == "conflict"
    approved = PromotionWorker(dual_memory, clock=ReviewClock).approve(change).atom
    old = dual_memory.get_atom(prior.id)
    assert approved and old and old.superseded_by == approved.id
    assert dual_memory.get_meta(cutoff_key(prior.id)) is None


@pytest.mark.parametrize("owner", [False, True])
def test_a_participant_or_correction_uses_standard_approval(dual_memory: Memory, owner: bool) -> None:
    prior, change = _pending(dual_memory, owner=owner, prefix="更正：我在 3 月 10 日宣布，" if owner else None)
    decision = PromotionWorker(dual_memory, clock=ReviewClock).approve(change)
    assert dual_memory.get_meta(cutoff_key(prior.id)) is None
    old = dual_memory.get_atom(prior.id)
    assert old and decision.atom and old.superseded_by == decision.atom.id


@pytest.mark.parametrize("prefix", ["同事林晓在 3 月 10 日宣布，", "如果我获得批准，将于"])
def test_a_quote_fragment_cannot_hide_a_different_actor_or_a_condition(dual_memory: Memory, prefix: str) -> None:
    prior, change = _pending(dual_memory, prefix=prefix)
    event = dual_memory.get_raw(change.quote_event_id)
    assert transition_day(change, event, prior, dual_memory.get_candidate(prior.candidate_id)) is None
    _assert_unsupported_change_rejected(dual_memory, change, prior)


@pytest.mark.parametrize("dated", [False, True])
def test_approval_cannot_choose_between_two_live_predecessors(dual_memory: Memory, dated: bool) -> None:
    db = dual_memory
    prior, change = _pending(db, dated=dated)
    # The reviewer adds independent evidence while the April change is pending.
    # Even a conflict originally tied to one predecessor must be checked again.
    quote = "我的当前职位是工程师。"
    extra = _extract(
        db,
        quote,
        quote,
        "用户当前职位是工程师。",
        "工程师",
        change_at=ANNOUNCEMENT + timedelta(minutes=1),
        dated=True,
    )
    assert extra.status == "needs_review"
    worker = PromotionWorker(db, clock=ReviewClock)
    other = worker.approve(extra).atom
    assert other and other.entity_id == prior.entity_id
    assert {a.id for a in db.list_atoms()} == {prior.id, other.id}
    decision = worker.approve(change)
    assert decision.atom and decision.atom.id not in {prior.id, other.id}
    for old in (prior, other):
        assert db.get_atom(old.id) == old
        assert db.get_meta(cutoff_key(old.id)) is None


@pytest.mark.parametrize("dated", [False, True])
@pytest.mark.parametrize("early_announcement", [False, True])
def test_returning_to_a_former_title_is_a_distinct_term(
    dual_memory: Memory, dated: bool, early_announcement: bool
) -> None:
    db = dual_memory
    prior, change = _pending(db)
    second = PromotionWorker(db, clock=ReviewClock).approve(change).atom
    assert second
    announced = ANNOUNCEMENT + timedelta(days=10) if early_announcement else START + timedelta(days=1, hours=9)
    effective = START.replace(month=5)
    quote = "5 月 1 日由总监调任主管。"
    back = _extract(
        db,
        f"我在 {announced.month} 月 {announced.day} 日宣布，" + quote,
        quote,
        "用户职位自 5 月 1 日起为主管。",
        "主管",
        change_at=announced,
        dated=dated,
    )
    assert back.status == ("needs_review" if dated else "conflict")

    class NextClock(ReviewClock):
        instant = announced + timedelta(hours=1)

    third = PromotionWorker(db, clock=NextClock).approve(back).atom
    assert third and third.id != prior.id
    assert db.get_meta(cutoff_key(prior.id)) == START.date().isoformat()
    assert db.get_meta(cutoff_key(second.id)) == effective.date().isoformat()
    assert _ask(db, effective - timedelta(microseconds=1)) == [second.id]
    assert _ask(db, effective) == [third.id]
    _withdraw(db, back, when=effective + timedelta(days=1))
    after = effective + timedelta(days=2)
    assert not _ask(db, after)
    assert _ask(db, after, "我在 4 月的职位是什么？") == [second.id]
    assert _ask(db, after, "我在 3 月的职位是什么？") == [prior.id]
