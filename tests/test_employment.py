"""A current job requires the right person, effective date and two agreeing texts."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from octop_memory import Memory, MemoryService
from octop_memory.pipeline.recall.employment import current_role, outside_role_window, role_subject, visible_owner_name
from octop_memory.types import Alias, AtomCard, Entity

LOCAL = timezone(timedelta(hours=8))
ANNOUNCED = datetime(2026, 3, 10, 9, tzinfo=LOCAL)
START = datetime(2026, 4, 1, tzinfo=LOCAL)


@pytest.fixture(params=["sqlite", "postgres"])
def jobs(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Memory]:
    config = (
        {"db_path": str(tmp_path / "jobs.sqlite")}
        if request.param == "sqlite"
        else {"dsn": request.getfixturevalue("postgres_dsn")}
    )
    with closing(Memory("jobs_" + uuid4().hex, request.param, config)) as db:
        try:
            db.add_entity(Entity("owner", "Person", "User", [], 0, ANNOUNCED, is_owner=True))
            db.add_entity(Entity("other", "Person", "Lena Grove", [], 0, ANNOUNCED))
            yield db
        finally:
            if request.param == "postgres":
                from octop_memory.storage.backends.postgres import PostgresMemoryBackend

                assert isinstance(db.backend, PostgresMemoryBackend)
                db.backend.purge_namespace()


def record(db: Memory, text: str, *, who: str = "owner", quote: str = "", when: datetime = ANNOUNCED) -> AtomCard:
    event = db.add_raw(quote or text, event_type="user_message", user="one", timestamp=when)
    atom = AtomCard(
        id=uuid4().hex,
        entity_id=who,
        candidate_id="manual",
        raw_event_ids=[event.id],
        assertion=text,
        verbatim_quote=event.content,
        quote_event_id=event.id,
        search_terms=[],
        occurred_at=when.astimezone(UTC),
        confidence="high",
        importance="medium",
        created_at=when.astimezone(UTC),
    )
    db.add_atom(atom)
    return atom


def recall(db: Memory, at: datetime = START, subject: str = "self", who: str = "owner") -> list[str]:
    return [a.id for a in current_role(db, subject=subject, entity_id=who, at=at, limit=5)]


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("我在 3 月的职位是什么？", "self"),
        ("我当前的职位是什么？", "self"),
        ("我现在是什么岗位？", "self"),
        ("请简述我当前的职位。", "self"),
        ("请介绍一下本人目前的岗位。", "self"),
        ("Please describe my current job title.", "self"),
        ("截至2026年3月底，我担任什么职务？", "self"),
        ("请问林岚现在的职位是什么?", "林岚"),
        ("What is my job title?", "self"),
        ("What is my position?", None),
        ("What is my current position?", None),
        ("What position does Lena Grove currently hold?", "lena grove"),
        ("As of April 1, 2026, what is Lena Grove's job title?", "lena grove"),
        ("What is the latest job title of Lena Grove as of Mar 10, 2026?", "lena grove"),
        ("What is Lena Grove's job title as of 2026-04-02?", "lena grove"),
        ("林岚和唐清目前的职位是什么？", None),
        ("同事的职务是什么？", None),
        ("What's the job title of the person leading Atlas?", None),
        ("What is the title of my report?", None),
        ("What is the coordinator's preferred delivery format?", None),
        ("What was my job title before the transfer?", None),
        ("What is my job title at North Star?", None),
        ("我目前的工作内容是什么？", None),
        ("我之前担任什么职位？", None),
    ],
)
def test_subject(query: str, expected: str | None) -> None:
    assert role_subject(query) == expected


@pytest.mark.parametrize(
    ("text", "quote"),
    [
        ("用户职位自 4 月 1 日起为总监。", "4 月 1 日由主管调任总监。"),
        ("3 月 10 日我宣布 4 月 1 日由主管调任总监。", ""),
        ("我将于2026年4月1日起升任总监。", ""),
        ("I will be promoted to Director effective April 1, 2026.", ""),
        ("I will be promoted to Director on 2026-04-01.", ""),
    ],
)
def test_announced_change_starts_on_its_effective_day(jobs: Memory, text: str, quote: str) -> None:
    old = record(jobs, "用户当前职位是主管。", quote="我的当前职位是主管。", when=ANNOUNCED - timedelta(days=1))
    new = record(jobs, text, quote=quote)
    assert recall(jobs, ANNOUNCED + timedelta(days=10)) == [old.id]
    assert recall(jobs, START - timedelta(microseconds=1)) == [old.id]
    assert recall(jobs, START) == [new.id]
    assert recall(jobs, START + timedelta(days=1)) == [new.id]
    assert not current_role(jobs, subject="self", entity_id="owner", at=START, limit=0)


def test_time_of_statement_and_termination_are_separate_from_job_start(jobs: Memory) -> None:
    role = record(jobs, "I was promoted to Flight Captain effective March 1, 2026.")
    assert not recall(jobs, ANNOUNCED - timedelta(seconds=1))
    assert recall(jobs, ANNOUNCED) == [role.id]
    record(jobs, "I resigned from my job.", when=START)
    assert not recall(jobs)
    record(jobs, "我目前担任培训师。", when=START + timedelta(seconds=1))
    assert len(recall(jobs, START + timedelta(days=1))) == 1
    record(jobs, "我已离职。", when=START + timedelta(days=2))
    assert not recall(jobs, START + timedelta(days=3))


def test_service_requires_a_direct_exit_and_keeps_the_latest_explicit_title(jobs: Memory) -> None:
    first = record(jobs, "我的当前职位是教师。", when=ANNOUNCED - timedelta(days=1))
    for text in ("我的同事昨天离职了。", "My colleague resigned last week.", "My work no longer requires a car."):
        record(jobs, text)
    service = MemoryService(jobs)

    def current(question: str, when: datetime) -> list[str]:
        return [s.source_id for s in service.recall(question, now=when).snippets]

    assert current("我当前在哪个岗位？", ANNOUNCED) == [first.id]
    new = record(jobs, "我的当前职位：院长。", when=ANNOUNCED + timedelta(days=1))
    assert current("我现在何种岗位？", ANNOUNCED + timedelta(days=2)) == [new.id]
    latest = record(jobs, "My new job title is Principal R&D Engineer.", when=ANNOUNCED + timedelta(days=3))
    assert current("What is my current job title?", ANNOUNCED + timedelta(days=4)) == [latest.id]
    record(jobs, "I no longer work as a Principal R&D Engineer.", when=START)
    assert not current("What is my current job title?", START)


def test_manual_alias_does_not_bypass_actor_or_namesake_checks(jobs: Memory) -> None:
    jobs.add_alias(Alias("lee", "other", "Person", "user", ANNOUNCED))
    jobs.add_alias(Alias("ellie", "other", "Person", "auto", ANNOUNCED))
    named = record(jobs, "Lena Grove's job title is Team Lead.", who="other", when=ANNOUNCED - timedelta(days=1))
    record(jobs, "Lena Grove's mother retired.", who="other")
    record(jobs, "I was promoted to Director.", who="other")
    service = MemoryService(jobs)
    query = "What is Lee's job title?"
    assert [s.source_id for s in service.recall(query, now=ANNOUNCED).snippets] == [named.id]
    assert not service.recall("What is Ellie's job title?", now=ANNOUNCED).snippets
    jobs.add_entity(Entity("twin", "Person", "Lena Grove", [], 0, ANNOUNCED))
    assert not service.recall(query, now=START).snippets


def test_dense_history_checks_older_exits_before_reusing_an_older_title(jobs: Memory) -> None:
    job = record(jobs, "My job title is Technical Architect.", when=ANNOUNCED - timedelta(days=60))
    for i in range(130):
        record(jobs, f"I finished reading chapter {i}.", when=ANNOUNCED + timedelta(minutes=i))
    service = MemoryService(jobs)
    query = "What is my job title?"
    record(jobs, "Last week my colleague quit their job.", when=ANNOUNCED - timedelta(days=3))
    assert [s.source_id for s in service.recall(query, now=START).snippets] == [job.id]
    left = record(jobs, "Last week I quit my job as a technical architect.", when=ANNOUNCED - timedelta(days=2))
    assert not service.recall(query, now=START).snippets
    jobs.deprecate_atom(left.id)
    record(jobs, "I've been reflecting on my promotion to Director.", when=ANNOUNCED - timedelta(days=1))
    assert not service.recall(query, now=START).snippets


def test_unqualified_position_keeps_ordinary_rank_retrieval(jobs: Memory) -> None:
    rank = record(jobs, "My position is 4th in the waiting list.")
    record(jobs, "My job title is Director.", when=START)
    service = MemoryService(jobs)
    assert [s.source_id for s in service.recall("What is my position?", now=START).snippets] == [rank.id]


def test_role_requires_the_same_person_in_the_quote_and_the_assertion(jobs: Memory) -> None:
    record(jobs, "I was promoted to Director.", who="other")
    assert not recall(jobs, START, "lena grove", "other")
    assert not recall(jobs, START, "self", "other")
    record(jobs, "Lena Grove was promoted to Engineer.", who="other", quote="I was promoted to Engineer.")
    assert not recall(jobs, START, "lena grove", "other")
    named = record(jobs, "Lena Grove was promoted to Senior Engineer.", who="other", when=START)
    assert recall(jobs, START, "lena grove", "other") == [named.id]
    assert not recall(jobs, START, "lena grove", "owner")
    assert not recall(jobs, START, "lena", "other")
    jobs.add_entity(Entity("twin", "Person", "Lena Grove", [], 0, ANNOUNCED))
    assert not recall(jobs, START, "lena grove", "other")


def test_a_visible_self_introduction_cannot_be_replaced_with_a_prefix_or_a_rival(jobs: Memory) -> None:
    intro = record(jobs, "My name is Lena Moore.")
    role = record(jobs, "I've recently transitioned from North to South as a Lead Designer.")
    assert visible_owner_name(jobs, "owner", "Lena Moore", START)
    assert recall(jobs, START, "lena moore") == [role.id]
    assert not visible_owner_name(jobs, "owner", "Lena", START)
    assert not visible_owner_name(jobs, "owner", "Lena Grove", START)
    assert not visible_owner_name(jobs, "owner", "Lena Moore", ANNOUNCED - timedelta(seconds=1))
    jobs.deprecate_atom(intro.id)
    assert not recall(jobs, START, "lena moore")
    record(jobs, "My name is Lena Moore.", quote="My name is Lena North.")
    assert not visible_owner_name(jobs, "owner", "Lena Moore", START)


def test_dates_and_values_need_agreement_and_a_unique_winner(jobs: Memory) -> None:
    record(jobs, "用户当前职位是经理。", quote="我担任设计师。")
    assert not recall(jobs)
    record(jobs, "我将于2026年4月1日起升任总监。", quote="我将于2026年5月1日起升任总监。")
    assert not recall(jobs)
    record(jobs, "用户目前担任主管。", when=START)
    record(jobs, "用户目前担任工程师。", when=START)
    assert not recall(jobs)


def test_employer_and_title_must_both_agree(jobs: Memory) -> None:
    record(jobs, "I work at North as a Manager.", quote="I work at South as a Manager.")
    assert not recall(jobs)
    role = record(
        jobs,
        "I work as a Manager at North Star Ltd.",
        quote="I am currently employed in healthcare. I work at North Star Ltd. as a Manager.",
        when=START,
    )
    assert recall(jobs) == [role.id]
    record(jobs, "It's been difficult since my layoff from North Star.", when=START + timedelta(hours=1))
    assert not recall(jobs, START + timedelta(days=1))


def test_reflection_does_not_supersede_a_direct_promotion_or_undo_an_exit(jobs: Memory) -> None:
    new = record(jobs, "I got promoted to Editor at North Star.")
    record(
        jobs,
        "User has recently been promoted to Editor and has been leading a larger team.",
        quote="I've been reflecting on my recent promotion to Editor and how I now lead a larger team.",
        when=ANNOUNCED + timedelta(days=1),
    )
    assert recall(jobs) == [new.id]
    record(jobs, "I resigned from my job.", when=ANNOUNCED + timedelta(days=2))
    record(jobs, "I've been reflecting on my promotion to Editor.", when=ANNOUNCED + timedelta(days=3))
    assert not recall(jobs)
    fresh = record(jobs, "I now work as an Editor at East Bay.", when=START)
    assert recall(jobs) == [fresh.id]


def test_hypotheses_quotes_other_speakers_and_unsupported_promotions(jobs: Memory) -> None:
    for text in (
        "我打算升任总监。",
        "我的朋友担任主管。",
        "我将升任主管。",
        "我将于2026年2月1日起担任主管。",
        "我将于2026年2月30日起担任主管。",
        "I expect to be promoted to Director.",
        "I was not promoted to Director.",
        "I was promoted to Director?",
        "I was promoted to Director, but I declined.",
        "My colleague was promoted to Director.",
        "My supervisor said I was promoted to Director.",
        "I was promoted to Director in a game.",
        "I transitioned to North Star.",
        "I became a parent.",
    ):
        record(jobs, text)
        assert not recall(jobs), text


def test_withdrawn_employment_cannot_return_as_an_exact_result(jobs: Memory) -> None:
    job = record(jobs, "I just got promoted to Product Designer.")
    assert recall(jobs) == [job.id]
    jobs.add_raw(
        "Forget I just got promoted to Product Designer.", event_type="user_message", user="one", timestamp=START
    )
    assert not recall(jobs)


def test_service_replays_current_and_prior_jobs_without_mixing_names(jobs: Memory) -> None:
    old = record(jobs, "用户当前职位是主管。", quote="我的当前职位是主管。", when=ANNOUNCED - timedelta(days=1))
    new = record(jobs, "用户职位自 4 月 1 日起为总监。", quote="4 月 1 日由主管调任总监。")
    named = record(jobs, "Lena Grove was promoted from Manager to Director.", who="other")
    service = MemoryService(jobs)

    def hits(query: str, at: datetime) -> list[str]:
        return [s.source_id for s in service.recall(query, now=at).snippets]

    assert hits("我当前的职位是什么？", ANNOUNCED + timedelta(days=10)) == [old.id]
    assert hits("我当前的职位是什么？", START + timedelta(days=1)) == [new.id]
    assert hits("我在 3 月的职位是什么？", START + timedelta(days=2)) == [old.id]
    assert hits("What is my job title as of March 31, 2026?", START) == [old.id]
    assert hits("What is my job title as of 2026-04-01?", START) == [new.id]
    assert hits("What position does Lena Grove currently hold?", START) == [named.id]
    assert not hits("What position does Lena Gray currently hold?", START)


def test_bounded_roles_end_on_the_inclusive_local_day(jobs: Memory) -> None:
    old = record(jobs, "用户的职位至 3 月 31 日为主管。")
    new = record(jobs, "用户的职位自 4 月 1 日起为总监。")
    service = MemoryService(jobs)
    question = "请简述我当前的职位。"
    before = START - timedelta(microseconds=1)
    assert [s.source_id for s in service.recall(question, now=before).snippets] == [old.id]
    assert [s.source_id for s in service.recall(question, now=START).snippets] == [new.id]
    assert not outside_role_window(old, "我的职业资料", before)
    assert outside_role_window(old, "我的职业资料", START)
    assert not outside_role_window(old, "谁以前做过主管？", START)
    assert outside_role_window(new, "我的职业资料", before)
    assert not outside_role_window(new, "我的职业资料", START)


def test_ordinary_injection_requires_the_role_to_be_effective(jobs: Memory) -> None:
    new = record(jobs, "用户职位自 4 月 1 日起为总监。", quote="4 月 1 日由主管调任总监。")
    assert outside_role_window(new, "请帮我写个个人介绍。", ANNOUNCED)
    assert not outside_role_window(new, "我的职位发生了哪些变化？", ANNOUNCED)
    assert not outside_role_window(new, "我的新职位何时生效？", ANNOUNCED)
    assert not outside_role_window(new, "4月1日谁上任？", ANNOUNCED)
    future = record(jobs, "Lena Grove will be promoted to Director effective April 1, 2026.", who="other")
    assert outside_role_window(future, "What does Lena Grove do?", ANNOUNCED)
    assert not outside_role_window(future, "Tell me about Lena Grove's upcoming promotion.", ANNOUNCED)
    assert not outside_role_window(future, "What does Lena Grove do?", START)
    other = record(jobs, "I will send my job title to Lena on 2026-04-01.")
    assert not outside_role_window(other, "My background", ANNOUNCED)
    unrelated = record(jobs, "I was promoted to Engineer. I leave for Paris on 2026-04-01.")
    assert not outside_role_window(unrelated, "My background", ANNOUNCED)
    service = MemoryService(jobs)
    plain = "职位 总监"
    assert new.id not in [s.source_id for s in service.recall(plain, now=ANNOUNCED).snippets]
    assert new.id in [s.source_id for s in service.recall(plain, now=START).snippets]


def test_service_needs_verified_context_for_unregistered_self_introduction(jobs: Memory) -> None:
    record(jobs, "My name is Lena Moore.")
    role = record(jobs, "I have been promoted to Lead Editor.")
    service = MemoryService(jobs)
    query = "What is Lena Moore's current job title?"
    for context in ((), ("other",), ("owner", "other")):
        assert not service.recall(query, now=START, context_entity_ids=context).snippets
    result = service.recall(query, now=START, context_entity_ids=("owner",))
    assert [s.source_id for s in result.snippets] == [role.id]
