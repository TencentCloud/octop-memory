"""Only an approved weekly instruction applies, and only in its stated calendar week."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from octop_memory import Memory, MemoryService
from octop_memory.pipeline.recall.schedule import (
    ScheduleQuery,
    current_schedule,
    outside_schedule_window,
    schedule_query,
)
from octop_memory.types import AtomCard, Entity

pytestmark = pytest.mark.usefixtures("deterministic_recall")

LOCAL = timezone(timedelta(hours=8))
SUNDAY = datetime(2026, 3, 8, 23, 59, tzinfo=LOCAL)
MONDAY = SUNDAY + timedelta(minutes=1)


@pytest.fixture(params=["sqlite", "postgres"])
def diary(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Memory]:
    config = (
        {"db_path": str(tmp_path / "week.sqlite")}
        if request.param == "sqlite"
        else {"dsn": request.getfixturevalue("postgres_dsn")}
    )
    with closing(Memory("week_" + uuid4().hex, request.param, config)) as db:
        try:
            db.add_entity(Entity("owner", "Person", "User", [], 0, SUNDAY, is_owner=True))
            db.add_entity(Entity("peer", "Person", "Robin", [], 0, SUNDAY))
            yield db
        finally:
            if request.param == "postgres":
                assert hasattr(db.backend, "purge_namespace")
                db.backend.purge_namespace()


def record(
    db: Memory, text: str, *, quote: str = "", when: datetime = SUNDAY, who: str = "owner", extra: str = ""
) -> AtomCard:
    event = db.add_raw(quote or text, event_type="user_message", user="one", timestamp=when)
    atom = AtomCard(
        id=uuid4().hex,
        entity_id=who,
        candidate_id="reviewed",
        raw_event_ids=[event.id, extra] if extra else [event.id],
        assertion=text,
        verbatim_quote=event.content,
        quote_event_id=event.id,
        search_terms=[],
        occurred_at=when.astimezone(UTC),
        confidence="high",
        importance="medium",
        created_at=MONDAY.astimezone(UTC),
    )
    db.add_atom(atom)
    return atom


def hits(db: Memory, question: str, at: datetime = SUNDAY, owner: str = "owner") -> list[str]:
    query = schedule_query(question)
    assert query is not None
    return [a.id for a in current_schedule(db, query=query, entity_id=owner, at=at, limit=5)]


@pytest.mark.parametrize(
    "text",
    [
        "这周甲项目周报哪天发？",
        "下周小陈的例会周几开？",
        "这周周报和例会分别在哪天？",
        "这周和下周的周报哪天发？",
        "我建议这周周报周四发，可以吗？",
        "周报哪天发送？",
        "周报默认用什么语言？",
        "本周周报的负责人是谁？",
        "When is Robin's weekly meeting next week?",
        "What day do I send the Atlas weekly report this week?",
        "When is the weekly meeting next week or this week?",
        "What day is the weekly meeting?",
    ],
)
def test_named_or_underspecified_questions_stay_out_of_the_personal_route(text: str) -> None:
    assert schedule_query(text) is None


def test_assuming_the_current_week_does_not_override_an_explicit_scope() -> None:
    assert schedule_query("周报哪天发？", assume_current=True) == ScheduleQuery("report", 0)
    assert schedule_query("When is the weekly meeting?", assume_current=True) == ScheduleQuery("meeting", 0)
    assert schedule_query("下周周报哪天发？", assume_current=True) == ScheduleQuery("report", 1)
    assert schedule_query("周报默认哪天发？", assume_current=True) == ScheduleQuery("report", None)
    assert schedule_query("甲项目周报哪天发？", assume_current=True) is None
    assert schedule_query("小林的例会周几开？", assume_current=True) is None


def test_general_injection_omits_expired_or_not_yet_active_exceptions(diary: Memory) -> None:
    routine = record(diary, "默认周四发周报。")
    change = record(diary, "本周临时周五发周报，下周照旧。")
    assert not outside_schedule_window(routine, "周报哪天发？", MONDAY)
    assert not outside_schedule_window(change, "周报哪天发？", SUNDAY)
    assert outside_schedule_window(change, "下周周报哪天发？", SUNDAY)
    assert outside_schedule_window(change, "周报哪天发？", MONDAY)
    assert outside_schedule_window(change, "本周周报有临时例外吗？", MONDAY)
    assert not outside_schedule_window(change, "上周周报是怎么调整的？", MONDAY)
    later = record(diary, "Next week only, the weekly meeting is on Friday.")
    assert outside_schedule_window(later, "When is the weekly meeting?", SUNDAY)
    assert not outside_schedule_window(later, "When is the weekly meeting next week?", SUNDAY)
    assert not outside_schedule_window(later, "When is the weekly meeting?", MONDAY)
    assert outside_schedule_window(later, "When is the weekly meeting?", MONDAY + timedelta(days=7))
    assert not outside_schedule_window(later, "What previous changes did I make?", MONDAY + timedelta(days=7))


def test_exceptions_are_anchored_to_the_local_statement_week(diary: Memory) -> None:
    routine = record(diary, "默认周五发周报。", when=SUNDAY - timedelta(days=10))
    change = record(diary, "周报这周临时周四发，下周照旧。", quote="这周临时周四发周报，下周照旧。")
    record(diary, "默认周三开例会。")
    record(diary, "这周周二发周报。", who="peer")
    assert hits(diary, "这周周报哪天发？", SUNDAY - timedelta(seconds=1)) == [routine.id]
    assert hits(diary, "这周周报哪天发？") == [change.id]
    assert hits(diary, "下周周报哪天发？") == [routine.id]
    assert hits(diary, "我的周报默认周几发送？") == [routine.id]
    assert hits(diary, "本周周报哪天发？", MONDAY) == [routine.id]
    assert hits(diary, "本周周报哪天发？", MONDAY.astimezone(UTC)) == [change.id]
    assert not hits(diary, "本周周报哪天发？", SUNDAY.replace(tzinfo=None))
    assert not hits(diary, "本周周报哪天发？", owner="peer")
    assert not current_schedule(diary, query=ScheduleQuery("report", 0), entity_id="owner", at=SUNDAY, limit=0)


def test_next_week_exception_is_not_a_new_default(diary: Memory) -> None:
    change = record(diary, "下周例会临时改到周四。")
    assert not hits(diary, "这周的例会周几开？")
    assert hits(diary, "下周例会周几开？") == [change.id]
    assert hits(diary, "这周例会哪天开？", MONDAY) == [change.id]
    assert not hits(diary, "下周例会周几开？", MONDAY)
    assert not hits(diary, "例会默认哪天开？", MONDAY)
    assert not hits(diary, "本周例会哪天开？", MONDAY + timedelta(days=7))


def test_reports_and_meetings_have_independent_rules(diary: Memory) -> None:
    report = record(diary, "I send my weekly report on Fridays.")
    meeting = record(diary, "The weekly meeting is normally on Wednesday.")
    new_report = record(diary, "This week only, I send my weekly report on Monday. Next week as usual.")
    new_meeting = record(diary, "The weekly meeting is moved to Thursday this week only.")
    assert hits(diary, "When do I send my weekly report this week?") == [new_report.id]
    assert hits(diary, "What day do I normally send my weekly report?") == [report.id]
    assert hits(diary, "When is the weekly meeting this week?") == [new_meeting.id]
    assert hits(diary, "What day is the weekly meeting next week?") == [meeting.id]
    assert hits(diary, "When do I send my weekly report this week?", MONDAY) == [report.id]


@pytest.mark.parametrize(
    ("question", "default", "exception"),
    [
        ("本周周报哪天发？", "默认周二发周报。", "本周周报改在周三下午两点发送，下周照旧。"),
        ("本周例会周几开？", "例会默认周五开。", "本周例会临时改到周二上午十点开。"),
        ("本周例会哪天开？", "例会默认周五开。", "本周例会改到周四，转线上。"),
        ("本周例会哪天开？", "例会默认周五开。", "The weekly meeting will take place on Monday this week instead."),
        ("本周例会哪天开？", "例会默认周五开。", "本周例会取消。"),
        ("本周周报哪天发？", "默认周二发周报。", "本周周报不发，下周恢复。"),
        ("When is the weekly meeting this week?", "例会默认周五开。", "The weekly meeting is canceled this week."),
        ("本周例会哪天开？", "例会默认周五开。", "The weekly meeting is moved to Thursday at 14:30 this week only."),
        ("本周周报哪天发？", "默认周二发周报。", "This week I send my weekly report on Monday morning."),
    ],
)
def test_service_keeps_a_cancellation_or_changed_time_for_one_week_only(
    diary: Memory, question: str, default: str, exception: str
) -> None:
    routine = record(diary, default, when=SUNDAY - timedelta(days=9))
    changed = record(diary, exception)
    service = MemoryService(diary)
    assert [s.source_id for s in service.recall(question, now=SUNDAY).snippets] == [changed.id]
    assert [s.source_id for s in service.recall(question, now=MONDAY).snippets] == [routine.id]
    assert outside_schedule_window(changed, "我的安排", MONDAY)


def test_conflicting_times_and_unconfirmed_cancellations_do_not_restore_the_default(diary: Memory) -> None:
    record(diary, "例会默认周五开。")
    record(diary, "本周例会周四上午十点开。", quote="本周例会周四下午三点开。")
    service = MemoryService(diary)
    assert not service.recall("本周例会周几开？", now=SUNDAY).snippets
    record(diary, "这周例会取消。", quote="这周例会要取消吗？", when=MONDAY)
    assert not service.recall("本周例会周几开？", now=MONDAY).snippets


def test_notes_do_not_hide_a_routine_or_turn_an_unclear_change_into_a_default(diary: Memory) -> None:
    routine = record(diary, "例会默认周二开。", when=SUNDAY - timedelta(days=30))
    for i in range(66):
        record(diary, f"归档例会记录第{i}条。")
    record(diary, "同事的例会本周取消。")
    record(diary, "不是说本周例会取消了吗？")
    service = MemoryService(diary)
    query = "本周例会周几开？"
    assert [s.source_id for s in service.recall(query, now=SUNDAY).snippets] == [routine.id]
    record(diary, "本周例会改到周三或周四。")
    assert not service.recall(query, now=SUNDAY).snippets
    assert [s.source_id for s in service.recall(query, now=MONDAY).snippets] == [routine.id]


def test_conflicts_are_not_resolved_by_rank_or_recency(diary: Memory) -> None:
    old = record(diary, "默认例会周二开。", when=SUNDAY - timedelta(days=2))
    new = record(diary, "例会固定在周三举行。")
    assert not hits(diary, "下周例会周几开？")
    diary.deprecate_atom(old.id)
    assert hits(diary, "下周例会周几开？") == [new.id]
    record(diary, "本周例会周五开。")
    record(diary, "本周例会周六开。")
    assert not hits(diary, "这周例会周几开？")
    assert hits(diary, "这周例会周几开？", MONDAY) == [new.id]


@pytest.mark.parametrize(
    ("statement", "quote"),
    [
        ("临时周二发周报。", ""),
        ("周报周二发。", ""),
        ("本周周二发周报。", "本周周三发周报。"),
        ("默认周二发周报。", "本周周二发周报。"),
        ("这周周报由周四改为周二发送。", ""),
        ("这周周二发周报。", "这周要不要周二发周报？"),
        ("这周周二发周报。", "本周周二发甲项目周报。"),
        ("建议这周周二发周报。", ""),
        ("This week I might send my weekly report on Tuesday.", ""),
        ("I send my weekly report on Tuesdays.", "I used to send my weekly report on Tuesdays."),
    ],
)
def test_unknown_scope_wrong_old_value_or_suggestion_does_not_set_a_day(
    diary: Memory, statement: str, quote: str
) -> None:
    record(diary, statement, quote=quote)
    assert not hits(diary, "本周周报哪天发？")


def test_unverified_ambiguous_and_withdrawn_evidence_cannot_override_the_routine(diary: Memory) -> None:
    routine = record(diary, "I send my weekly report every Monday.")
    diary.add_raw("This week I send my weekly report on Wednesday.", event_type="user_message", user="one")
    question = "When do I send my weekly report this week?"
    assert hits(diary, question) == [routine.id]
    record(diary, "This week I send my weekly report on Tuesday.")
    diary.add_raw("Forget This week I send my weekly report on Tuesday.", event_type="user_message", user="one")
    assert hits(diary, question) == [routine.id]
    mixed = record(diary, "本周周二发周报。", extra=routine.quote_event_id)
    assert not hits(diary, question)
    diary.deprecate_atom(mixed.id)
    diary.add_entity(Entity("twin", "Person", "Second account", [], 0, SUNDAY, is_owner=True))
    assert not hits(diary, question)


def test_service_recalls_only_the_matching_approved_rule(diary: Memory) -> None:
    default, _, _ = diary.create_atom("默认周五发周报。", entity_id="owner")
    change, _, _ = diary.create_atom("周报这周临时周四发，下周照旧。", entity_id="owner")
    at = change.occurred_at.astimezone(LOCAL)
    service = MemoryService(diary)
    for query, when, expected in (
        ("这周周报哪天发？", at, change),
        ("下周周报哪天发？", at, default),
        ("本周周报哪天发？", at + timedelta(days=7), default),
    ):
        result = service.recall(query, now=when)
        assert [s.source_id for s in result.snippets] == [expected.id]
    bare = "周报哪天发？"
    current = service.recall(bare, now=at, context_entity_ids=("owner",))
    assert [s.source_id for s in current.snippets] == [change.id]
    after = service.recall(bare, now=at + timedelta(days=7))
    assert [s.source_id for s in after.snippets] == [default.id]
    assert len(diary.list_atoms()) == 2
