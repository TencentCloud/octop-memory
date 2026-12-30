"""A withdrawal stops future use. It does not delete archives or silence a separate fact."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest

from octop_memory import Memory, MemoryService
from octop_memory.application.runtime import _NotFoundError
from octop_memory.domain.retention import eligible_history, eligible_origins, fact_history
from octop_memory.pipeline.promotion import PromotionWorker
from octop_memory.ports.llm import MockLLMClient
from octop_memory.types import CodexFact, RawEvent

LANGUAGE = "我希望以后周报使用中文。"
FORGET = "请忘记我的周报语言偏好。"
DAY = "以后周报固定在周五发送。"


@pytest.fixture(params=["sqlite", "postgres"])
def memory(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Memory]:
    config = (
        {"db_path": str(tmp_path / "controls.sqlite")}
        if request.param == "sqlite"
        else {"dsn": request.getfixturevalue("postgres_dsn")}
    )
    with closing(Memory("controls_" + uuid4().hex, request.param, config)) as db:
        try:
            yield db
        finally:
            if request.param == "postgres":
                assert hasattr(db.backend, "purge_namespace")
                db.backend.purge_namespace()


def write(
    db: Memory, text: str, session: str = "first", user: str = "writer", host: str = "codex", *, assistant: bool = False
) -> RawEvent:
    return db.add_raw(
        text,
        event_type="assistant_message" if assistant else "user_message",
        user=user,
        session_id=session,
        thread_id=session,
        host=host,
        payload={"turn_id": uuid4().hex, "codex_review": True},
    )


def day_fact(event: RawEvent) -> CodexFact:
    return CodexFact(event.id, "Preference", "用户要求周报在周五发送", DAY, "周报", "发送日", "周五")


def test_field_withdrawal_obeys_owner_time_cache_and_history(memory: Memory) -> None:
    event = write(memory, "我一直阅读中文周报。")
    [candidate] = memory.propose_codex_facts(
        [CodexFact(event.id, "Preference", "用户要求中文周报", event.content, "user", "language", "中文")],
        caller="writer",
    )
    atom = PromotionWorker(memory).approve(candidate).atom
    assert atom
    reply = write(memory, "好的，周报继续用中文。", assistant=True)
    service = MemoryService(memory)
    paths = [f"atom/{atom.id}.md", f"raw/{event.timestamp.date()}/{event.id}.md"]

    def visible() -> set[str]:
        return {s.source_id for s in service.recall("周报", thread_id="probe", include_evidence=True).snippets}

    for path in paths:
        service.get(path)
    assert atom.id in visible()
    write(memory, FORGET, "second", user="someone")
    write(memory, FORGET, "third", host="someone")
    assert atom.id in visible()
    with pytest.raises(RuntimeError, match="rollback"), memory.backend.transaction():
        write(memory, FORGET, "fourth")
        assert not eligible_origins(memory.backend, [atom])
        raise RuntimeError("rollback")
    assert atom.id in visible()
    write(memory, FORGET, "fourth")
    assert not visible().intersection({atom.id, event.id, reply.id})
    history = service.search("周报", corpus="evidence", thread_id="probe")["hits"]
    assert not {h["source_id"] for h in history}.intersection({event.id, reply.id})
    for path in paths:
        with pytest.raises(_NotFoundError):
            service.get(path)
    assert memory.get_raw(event.id) == event
    assert memory.get_atom(atom.id) == atom
    again = write(memory, event.content, "fifth")
    assert eligible_history(memory.backend, [event, again]) == [again]


@pytest.mark.parametrize(
    ("text", "control", "different"),
    [
        ("我喝茶要半糖。", "忘掉我对茶的甜度要求。", "我喝咖啡要半糖。"),
        ("我的工位编号是 C-32。", "请忘记我的工位编号。", "我的工位颜色是蓝色。"),
        (
            "I prefer English weekly reports.",
            "Please forget my weekly report language preference.",
            "I prefer English monthly reports.",
        ),
        ("My default region is east.", "Forget my default region.", "My default language is English."),
        ("我希望以后周报使用英文。", FORGET, "我同事的周报使用英文。"),
        ("我希望以后周报使用中文。", FORGET, DAY),
    ],
)
def test_specific_object_and_property_are_both_required(
    memory: Memory, text: str, control: str, different: str
) -> None:
    old = write(memory, text)
    keep = write(memory, different, "other")
    write(memory, control, "control")
    assert eligible_history(memory.backend, [old, keep]) == [keep]


@pytest.mark.parametrize("body", [FORGET + DAY, DAY + FORGET, LANGUAGE + DAY])
def test_only_an_independent_instruction_survives(memory: Memory, body: str) -> None:
    old = write(memory, LANGUAGE)
    mixed = write(memory, body, "next")
    if LANGUAGE in body:
        write(memory, FORGET, "last")
    assert memory.get_raw(mixed.id) == mixed
    assert not eligible_history(memory.backend, [old, mixed])
    assert [e.content for e in fact_history(memory.backend, [old, mixed])] == [DAY]
    item = day_fact(mixed)
    for unsafe in (
        replace(item, quote=body),
        replace(item, quote=DAY[2:]),
        replace(item, assertion="用户要求中文周报在周五发送"),
    ):
        with pytest.raises(ValueError, match="unavailable"):
            memory.propose_codex_facts([unsafe], caller="writer")
    [candidate] = memory.propose_codex_facts([item], caller="writer")
    atom = PromotionWorker(memory).approve(candidate).atom
    assert atom and atom.id in eligible_origins(memory.backend, [atom])
    assert not eligible_origins(memory.backend, [replace(atom, assertion="用户偏好中文周报")])
    assert not eligible_origins(memory.backend, [replace(atom, raw_event_ids=[old.id, mixed.id])])
    service = MemoryService(memory)
    result = service.recall("周报", thread_id="probe", include_evidence=True)
    assert atom.id in {s.source_id for s in result.snippets}
    assert "中文" not in result.rendered and "忘记" not in result.rendered
    assert all(e.id not in {old.id, mixed.id} for e in eligible_history(memory.backend, [old, mixed]))
    assert memory.get_raw(mixed.id) == mixed
    write(memory, "请忘记我的周报发送日。", "last")
    assert not eligible_origins(memory.backend, [atom])
    with pytest.raises(ValueError, match="unavailable"):
        memory.propose_codex_facts([item], caller="writer")


def test_mixed_turn_safe_view_never_leaks_to_history_or_diary(memory: Memory) -> None:
    old = write(memory, LANGUAGE)
    mixed = write(memory, FORGET + DAY)
    reply = write(memory, "中文这一条已忘记。", assistant=True)
    item = day_fact(mixed)
    model = MockLLMClient(
        default_response=json.dumps(
            {
                "candidates": [
                    {
                        "candidate_type": "Preference",
                        "subject": {"name": "User", "entity_type": "User"},
                        "assertion": item.assertion,
                        "verbatim_quote": DAY,
                        "quote_event_id": mixed.id,
                        "source_refs": [mixed.id],
                        "confidence": "high",
                        "importance": "medium",
                        "recommended_action": "promote",
                        "basis": "stated",
                        "retention": "durable",
                    }
                ],
                "episodes": [],
            }
        )
    )
    service = MemoryService(memory, llm=model)
    result = service.extract("first", promote=True, regen_pages=False)
    assert result["events_extracted"] == 3 and result["candidates"] == 1
    assert result["promotion"]["promoted"] == 1
    assert len(model.calls) == 1
    assert DAY in model.calls[0].prompt and FORGET not in model.calls[0].prompt
    assert old.content not in model.calls[0].prompt and reply.content not in model.calls[0].prompt
    assert service.extract("first")["events_extracted"] == 0
    assert not eligible_history(memory.backend, [old, mixed, reply])


def test_unmarked_or_ambiguous_continuations_do_not_license_a_hidden_turn(memory: Memory) -> None:
    for body in [
        FORGET + "指的是中文。",
        FORGET + "以前一直是中文。",
        FORGET + DAY + DAY,
        FORGET + "以后按她的周报用英文。",
        FORGET + ("字" * 514) + DAY,
    ]:
        mixed = write(memory, body)
        assert not fact_history(memory.backend, [mixed])


def test_previous_question_is_context_only_across_cursor(memory: Memory) -> None:
    prompt = write(memory, "以后周报周几发？", assistant=True)
    first = MemoryService(memory, llm=MockLLMClient(default_response='{"candidates":[],"episodes":[]}'))
    assert first.extract("first")["events_extracted"] == 1
    answer = write(memory, "周五")
    items = [
        {
            "candidate_type": "Preference",
            "subject": {"name": "User", "entity_type": "User"},
            "assertion": "用户要求周报在周五发送",
            "verbatim_quote": answer.content,
            "quote_event_id": answer.id,
            "source_refs": [prompt.id, answer.id],
            "confidence": "high",
            "importance": "medium",
            "recommended_action": "promote",
            "basis": "stated",
            "retention": "durable",
        }
    ]
    items.append(
        {
            **items[0],
            "assertion": "有一份周报",
            "quote_event_id": prompt.id,
            "verbatim_quote": prompt.content,
            "source_refs": [prompt.id],
        }
    )
    model = MockLLMClient(default_response=json.dumps({"candidates": items, "episodes": []}))
    service = MemoryService(memory, llm=model)
    out = service.extract("first", promote=True, regen_pages=False)
    assert out["events_extracted"] == 1 and out["candidates"] == 1
    assert out["promotion"]["promoted"] == 1
    assert prompt.content in model.calls[0].prompt and prompt.content not in model.calls[-1].prompt
    assert service.extract("first")["events_extracted"] == 0
    [atom] = memory.list_atoms()
    assert atom.quote_event_id == answer.id
    assert set(atom.raw_event_ids) == {answer.id, prompt.id}
    write(memory, "请忘记" + answer.content, session="correction")
    assert not eligible_origins(memory.backend, [atom])


def test_previous_question_cannot_reactivate_a_withdrawn_parent(memory: Memory) -> None:
    parent = write(memory, LANGUAGE)
    prompt = write(memory, "以后周报周几发？", assistant=True)
    MemoryService(memory, llm=MockLLMClient(default_response='{"candidates":[],"episodes":[]}')).extract("first")
    write(memory, FORGET, "other")
    reply = write(memory, "周五")
    model = MockLLMClient(default_response='{"candidates":[],"episodes":[]}')
    MemoryService(memory, llm=model).extract("first")
    assert all(prompt.content not in c.prompt and parent.content not in c.prompt for c in model.calls)
    assert eligible_history(memory.backend, [reply]) == [reply]


def test_lasting_opt_out_blocks_even_new_evidence_until_explicit_resumption(memory: Memory) -> None:
    first = write(memory, "我平时最喜欢的运动是慢跑。")
    stop = write(memory, "以后不要再记我的运动偏好。", "stop")
    hidden = write(memory, "我今天想游泳锻炼身体。", "after")
    reply = write(memory, "后续可以去游泳。", "after", assistant=True)
    other = write(memory, "我今天想游泳锻炼身体。", "after", user="someone")
    visible = write(memory, "我习惯喝咖啡。", "another")
    assert eligible_history(memory.backend, [first, stop, hidden, reply, other, visible]) == [other, visible]
    client = MockLLMClient(default_response='{"candidates":[],"episodes":[]}')
    MemoryService(memory, llm=client).extract("first")
    assert not client.calls
    resume = write(memory, "请重新记住我的运动偏好。", "resume")
    fresh = write(memory, "我现在喜欢的运动是慢跑。", "again")
    assert eligible_history(memory.backend, [first, stop, hidden, reply, resume, fresh]) == [fresh]
    assert not eligible_history(memory.backend, [reply])


def test_equal_timestamps_and_typed_speakers_use_the_same_policy_on_every_path(memory: Memory) -> None:
    owner = write(memory, LANGUAGE)
    speaker = {"speaker": {"name": "Mia", "entity_type": "Person", "role": "participant"}}
    person = replace(owner, id="shared-mia", payload=speaker)
    peer = replace(owner, id="shared-sam", payload={"speaker": {**speaker["speaker"], "name": "Sam"}})
    command = replace(person, id="shared-forget", content="请忘记" + LANGUAGE)
    other_session = replace(person, id="other-session", session_id="elsewhere")
    memory.add_raw_batch([person, peer, command, other_session])
    assert eligible_history(memory.backend, [owner, person, peer, command, other_session]) == [
        owner,
        peer,
        other_session,
    ]
    assert eligible_history(memory.backend, [person]) == []
    exact = replace(owner, id="self-forget", content=FORGET)
    memory.add_raw_batch([exact])
    assert eligible_history(memory.backend, [owner, peer, other_session]) == [peer, other_session]


@pytest.mark.parametrize(
    "text",
    [
        FORGET + "以后周报固定在周五发送，之前一直用中文。",
        DAY + "请忘记我的周报发送日。",
        FORGET + "以后周报一直用中文。",
        FORGET + "以后周报周五发，中文照旧。",
        FORGET + "以后周报用英文吗？",
    ],
)
def test_sibling_can_never_restate_the_withdrawn_property(memory: Memory, text: str) -> None:
    event = write(memory, text)
    assert not fact_history(memory.backend, [event])
    assert not eligible_history(memory.backend, [event])


def test_ambiguous_project_control_pauses_only_affected_property_until_resolved(memory: Memory) -> None:
    first = write(memory, "甲项目周报默认用中文。")
    second = write(memory, "乙项目周报默认用英文。")
    other = write(memory, "乙项目周报默认周五发。")
    write(memory, "那个语言要求忘掉。", "hold")
    assert eligible_history(memory.backend, [first, second, other]) == [other]
    mixed = write(memory, "忘掉甲项目周报语言，以后改周二发。", "resolution")
    assert eligible_history(memory.backend, [first, second, other, mixed]) == [second, other]
    [view] = fact_history(memory.backend, [mixed])
    assert "甲项目周报" in view.content and "以后改周二发。" in view.content
    assert "语言" not in view.content
    item = CodexFact(mixed.id, "Decision", "甲项目周报以后改周二发。", "以后改周二发。", "甲项目周报", "发送日", "周二")
    for altered in (
        replace(item, assertion="乙项目周报以后改周二发。"),
        replace(item, assertion="甲项目周报以后改周三发。"),
    ):
        with pytest.raises(ValueError, match="unavailable"):
            memory.propose_codex_facts([altered], caller="writer")
    [draft] = memory.propose_codex_facts([item], caller="writer")
    assert draft.verbatim_quote == item.quote
    write(memory, "请忘记甲项目周报发送日。", "later")
    assert not fact_history(memory.backend, [mixed])
    with pytest.raises(ValueError, match="withdrawn"):
        PromotionWorker(memory).approve(draft)


def test_separate_clauses_share_one_archive_but_not_the_same_consent(memory: Memory) -> None:
    original = write(memory, "我平时喜欢喝拿铁咖啡，每周五固定健身。")
    facts = [
        CodexFact(
            original.id, "Preference", "用户平时喜欢喝拿铁咖啡。", "我平时喜欢喝拿铁咖啡", "user", "饮品", "拿铁"
        ),
        CodexFact(original.id, "Fact", "用户每周五固定健身。", "每周五固定健身。", "user", "运动", "健身"),
    ]
    worker = PromotionWorker(memory)
    atoms = [worker.approve(row).atom for row in memory.propose_codex_facts(facts, caller="writer")]
    first, second = atoms
    assert first and second
    write(memory, "忘掉我的咖啡偏好。", "second")
    assert set(eligible_origins(memory.backend, [first, second])) == {second.id}
    assert not eligible_history(memory.backend, [original])
    assert memory.get_raw(original.id) == original
    write(memory, "忘掉我的运动偏好。", "third")
    assert not eligible_origins(memory.backend, [first, second])
