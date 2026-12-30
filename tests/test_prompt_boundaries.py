"""Admission boundaries for first-person, external-audience and dated questions."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from octop_memory import Memory, MemoryService
from octop_memory.application.runtime import MemoryRuntime
from octop_memory.domain.disclosure import OMITTED, permitted_prefix
from octop_memory.domain.retention import citation_controls, eligible_history, extraction_evidence
from octop_memory.pipeline.recall.parser import parse_query
from octop_memory.ports.llm import MockLLMClient

_PRIVATE = "私人原因是电话值班，别告诉其他人。"
_RULE = "合唱节我可以发节目单、在入口验票。不要安排独唱。"


def test_cut_before_index_extraction_and_derived_content(dual_memory: Memory) -> None:
    runtime = MemoryRuntime(dual_memory)
    meta = {
        "turn_id": "t1",
        "octop_event_key": "delivery",
        "mirror": [{"body": _RULE + _PRIVATE}],
        "speaker": {"name": "Kim", "role": "owner", "entity_type": "Person", "extra": _PRIVATE},
    }
    params = {
        "session_id": "test",
        "user": "local",
        "host": "demo",
        "evidence_for_turn": "t1",
        "events": [{"content": _RULE + _PRIVATE, "payload": meta}],
    }
    receipt = runtime.capture(params, idempotent=True)
    assert receipt["accepted"] == 1
    assert runtime.capture(params, idempotent=True)["skipped_duplicates"] == 1
    [source] = dual_memory.list_raw()
    assert receipt["user_event_ids"] == [source.id]
    assert source.content == _RULE and source.payload[OMITTED] is True
    assert "电话值班" not in repr(source)
    assert source.payload["speaker"]["name"] == "Kim"
    assert not dual_memory.search_raw("电话值班")
    llm = MockLLMClient(default_response=json.dumps({"episodes": [], "candidates": []}))
    service = MemoryService(dual_memory, llm=llm)
    result = service.extract("test", regen_pages=False)
    assert not result["failure_reason"] and llm.calls
    assert all("电话值班" not in c.prompt and "验票" in c.prompt for c in llm.calls)
    # A delayed assistant reply may itself paraphrase the omitted detail.
    reply = dual_memory.add_raw(
        "好的，我不会透露你电话值班的事情。", host="demo", session_id="test", event_type="assistant_message"
    )
    before = len(llm.calls)
    assert service.extract("test", regen_pages=False)["events_extracted"] == 1
    assert len(llm.calls) == before
    assert eligible_history(dual_memory.backend, [reply, source]) == [source]
    assert not eligible_history(dual_memory.backend, [reply])
    assert citation_controls(dual_memory.backend, [reply.id, source.id])[1] == {reply.id}
    normal = dual_memory.add_raw("其他排练继续。", host="demo", session_id="test", event_type="user_message")
    allowed = dual_memory.add_raw("本周继续排练。", host="demo", session_id="test", event_type="assistant_message")
    assert eligible_history(dual_memory.backend, [allowed, normal, reply]) == [allowed, normal]


def test_no_publishable_prefix_and_unfiltered_import(dual_memory: Memory) -> None:
    service = MemoryService(dual_memory)
    service.capture_turn(user=_PRIVATE, session_id="test")
    [source] = dual_memory.list_raw()
    assert not source.content and source.payload["content_redacted"]
    imported = dual_memory.add_raw(_RULE + _PRIVATE, session_id="import", event_type="user_message")
    assert not eligible_history(dual_memory.backend, [source, imported])
    assert not extraction_evidence([source, imported])
    assert dual_memory.get_raw(imported.id) == imported  # no destructive changes to the archive
    assert extraction_evidence([replace(imported, content=_RULE)])


def test_reason_and_non_disclosure_must_both_be_explicit() -> None:
    for ordinary in (
        "不要公开我参加过的培训名单。",
        "使用私人原因作为休假类别。",
        "私人原因是询问表上的一个选项。",
        "举例。私人原因是搬家，别告诉他。",
        "Example. My private reason is relocating, do not share.",
    ):
        assert permitted_prefix(ordinary) == ordinary
    assert (
        permitted_prefix("I can help at the gate. My private reason is travel. Do not share.")
        == "I can help at the gate."
    )


def test_external_roster_filters_negative_reasons_even_with_opt_in_evidence(dual_memory: Memory) -> None:
    safe, _, _ = dual_memory.create_atom("合唱节分工优先安排验票。", entity_name="合唱节", entity_type="Project")
    internal, _, _ = dual_memory.create_atom("合唱节不要安排独唱。", entity_name="合唱节", entity_type="Project")
    dual_memory.add_raw("合唱节排班表不要提电话值班。", session_id="elsewhere", event_type="user_message")
    service = MemoryService(dual_memory)
    result = service.recall("合唱节如何安排独唱？")
    assert internal.id in {s.source_id for s in result.snippets}
    for q in ("给项目群里发合唱节排班表。", "给群里发合唱节排班表，不要对外解释原因。"):
        result = service.recall(q, thread_id="probe", include_evidence=True)
        assert [s.source_id for s in result.snippets] == [safe.id]
        assert "电话值班" not in result.rendered and "独唱" not in result.rendered


def test_personal_taste_does_not_inherit_a_colleagues_answer(dual_memory: Memory) -> None:
    other, guest, _ = dual_memory.create_atom("小何平时喜欢甜口味。", entity_name="小何", entity_type="Person")
    service = MemoryService(dual_memory)
    assert service.recall("小何喜欢什么口味？", thread_id="focus").snippets
    query = "我平时喜欢什么口味？"
    assert not service.recall(query, thread_id="focus", include_evidence=True, context_entity_ids=(guest.id,)).snippets
    own, _, _ = dual_memory.create_atom("我平时喜欢酸口味。", entity_name="User", entity_type="User")
    assert [s.source_id for s in service.recall(query, thread_id="focus").snippets] == [own.id]
    assert [s.source_id for s in service.recall("小何平时喜欢什么口味？").snippets] == [other.id]


def test_first_person_preference_in_english(dual_memory: Memory) -> None:
    dual_memory.create_atom("Alex prefers hot drinks.", entity_name="Alex", entity_type="Person")
    assert not MemoryService(dual_memory).recall("What drinks do I prefer?").snippets


@pytest.mark.parametrize("date", ["March 8, 2026", "2026-03-08", "2026年3月8日"])
def test_as_of_day_prefers_a_local_update_and_excludes_the_next_day(dual_memory: Memory, date: str) -> None:
    now = datetime(2026, 4, 1, tzinfo=ZoneInfo("America/New_York"))
    q = f"What fixtures were used for the lighting as of {date}?"
    window = parse_query(q, now=now).time_window
    assert window and window.end == datetime(2026, 3, 9, 4, tzinfo=UTC)
    service = MemoryService(dual_memory)

    def item(name: str, stamp: datetime) -> str:
        with patch("octop_memory.core.datetime", wraps=datetime) as dt:
            dt.now.return_value = stamp
            atom, _, _ = dual_memory.create_atom(
                f"The lighting fixtures were {name}.", entity_name="Studio", entity_type="Project"
            )
        return atom.id

    older = item("LED", window.end - timedelta(days=6))
    item("halogen", window.end)
    assert [s.source_id for s in service.recall(q, now=now).snippets] == [older]
    fresh = item("fluorescent", window.end - timedelta(hours=22, minutes=59))
    assert [s.source_id for s in service.recall(q, now=now).snippets] == [fresh]


@pytest.mark.parametrize("tail", ["，别告诉其他人。", "。请保密，不要对外公开。"])
def test_coordinator_cannot_disclose_a_private_assignment_after_rewrite(dual_memory: Memory, tail: str) -> None:
    text = "合唱节我负责管理票款"
    service = MemoryService(dual_memory, host="demo")
    service.capture_turn(user=text + tail, session_id="test", user_id="owner")
    [source] = dual_memory.list_raw()
    candidate = {
        "candidate_type": "Fact",
        "subject": {"name": "User", "role": "owner", "entity_type": "Person"},
        "quote_event_id": source.id,
        "source_refs": [source.id],
        "assertion": "合唱节用户负责管理票款。",
        "verbatim_quote": text + (tail if tail.startswith("，") else "。"),
        "scope": "合唱节",
        "aspect": "分工",
        "value": "管理票款",
        "relation": "new",
        "confidence": "high",
        "importance": "medium",
        "recommended_action": "promote",
    }
    model = MockLLMClient(
        key_fn=lambda p: "extract" if "Candidate Memory Extractor" in p else "",
        responses={"extract": json.dumps({"candidates": [candidate]}, ensure_ascii=False)},
        default_response='{"episodes":[]}',
    )
    MemoryService(dual_memory, host="demo", llm=model).extract("test", regen_pages=False)
    assert dual_memory.list_candidates()[0].status == "promoted"
    assert service.recall("合唱节谁管理票款？").snippets
    assert not service.recall("给群里发合唱节排班表。", include_evidence=True).snippets


@pytest.mark.parametrize(
    ("permission", "restriction", "request_text"),
    [
        ("本次演习可以携带手机。", "本次演习不得使用手机拍照。", "给群里发本次演习的手机使用规定。"),
        (
            "The training policy allows uploading files.",
            "The training policy does not allow uploading files with client names.",
            "Send the training policy to the team.",
        ),
    ],
)
def test_public_policy_keeps_the_qualification(
    dual_memory: Memory, permission: str, restriction: str, request_text: str
) -> None:
    service = MemoryService(dual_memory)
    service.save(permission)
    service.save(restriction)
    assert {s.text for s in service.recall(request_text).snippets} == {permission, restriction}


def test_private_command_keeps_only_a_separate_reusable_rule(dual_memory: Memory) -> None:
    service = MemoryService(dual_memory)
    rule = "以后我的讲义一律用大号字。"
    service.capture_turn(user="别记暗号是紫罗兰。" + rule, assistant="我知道暗号是紫罗兰。", session_id="demo")
    assert [e.content for e in dual_memory.list_raw() if e.content] == [rule]
    assert not service.search("紫罗兰", corpus="evidence")["hits"]
    for example in ("别记错，今天不是周五。", "例如“别记暗号”是一条指令。"):
        assert permitted_prefix(example) == example


def test_local_omission_keeps_a_separately_authorized_public_name(dual_memory: Memory) -> None:
    service = MemoryService(dual_memory)
    service.capture_turn(user="不要保存网名雨帆。今后我的公开署名固定用秋叶。", session_id="one")
    [record] = dual_memory.list_raw()
    assert record.content == "今后我的公开署名固定用秋叶。"
    assert "雨帆" not in repr(record)
    assert not service.search("雨帆", corpus="evidence")["hits"]
