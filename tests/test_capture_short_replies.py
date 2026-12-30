"""A raw short answer needs an adjacent, visible question. It remains the user's exact words."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import patch
from uuid import uuid4

import pytest

from octop_memory import Memory, MemoryService
from octop_memory.application.runtime import MemoryRuntime
from octop_memory.application.short_reply import admit_short_reply, inherited_fields, is_contextual_reply
from octop_memory.domain.retention import eligible_history, eligible_origins
from octop_memory.ports.llm import MockLLMClient
from octop_memory.types import RawEvent

_SCOPE: dict[str, Any] = {"session_id": "conversation", "thread_id": "topic", "user": "owner", "host": "chat"}
_PROMPT = {"event_type": "assistant_message", "content": "以后周报周几发？"}
_REPLY = {"event_type": "user_message", "content": "周四"}
_OWNER = {"name": "Riley", "entity_type": "Person", "role": "owner"}
_GUEST = {"name": "Jordan", "entity_type": "Person", "role": "participant"}
_OPTIONS = "方案 A 是托管平台，方案 B 是独立客户端。"
_CHOICE = "我选择 B，因为现场没有可用网络。"
_EMPTY = '{"candidates":[],"episodes":[]}'


@pytest.fixture(params=["sqlite", "postgres"])
def db(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Memory]:
    config = (
        {"db_path": str(tmp_path / "dialogue.sqlite")}
        if request.param == "sqlite"
        else {"dsn": request.getfixturevalue("postgres_dsn")}
    )
    with closing(Memory("dialogue_" + uuid4().hex, request.param, config)) as memory:
        try:
            yield memory
        finally:
            if request.param == "postgres":
                from octop_memory.storage.backends.postgres import PostgresMemoryBackend

                assert isinstance(memory.backend, PostgresMemoryBackend)
                memory.backend.purge_namespace()


def test_capture_keeps_the_reply_verbatim_without_a_history_read_within_a_batch(db: Memory) -> None:
    runtime = MemoryRuntime(db)
    for question, answer in (
        ("以后周报周几发？", "周四"),
        ("Which weekday should I send the report?", "Thursday"),
        ("What time should I call you?", "8:30 am"),
        ("你想用哪种语言？", "中文"),
        ("Which editor should we use?", "Vim"),
        ("选择第二个方案，可以吗？", "就它"),
        ("那就用这个？", "就它"),
        ("我建议采用第二个方案。", "就它"),
        ("以后每周一发，可以吗？", "别"),
        ("午后两点之前可以吧？", "可以。"),
        ("明白，以后只有管理员能看，其他人都不能看。", "对。"),
        ("Got it, only the editor can publish the draft.", "Correct"),
        ("可以把草稿发给其他组员吗？只会发摘要。", "别发。"),
        ("Can I send the draft now?", "Don't send"),
        ("Should I delete the extra draft?", "Delete it"),
        ("Should we use the PDF version?", "That one."),
        ("以后每周三发周报，对吗？", "不对"),
        ("你的默认语言是英语。", "不对"),
        ("You prefer coffee.", "Wrong"),
        ("Your preferred format is PDF, right?", "Wrong!"),
        ("Is your default format PDF?", "No"),
    ):
        events = [{**_PROMPT, "content": question}, {**_REPLY, "content": answer}]
        with patch.object(db, "list_raw", side_effect=AssertionError("no history lookup within a batch")):
            result = runtime.capture({**_SCOPE, "events": events})
        assert result["accepted"] == 2, (question, answer)
        stored = db.list_raw(limit=1)[0]
        assert stored.content == answer and stored.event_type == "user_message" and stored.payload == {}


def test_capture_turn_uses_only_the_most_recent_scoped_turn_across_service_instances(db: Memory) -> None:
    MemoryService(db, host="chat").capture_turn(assistant=_PROMPT["content"], session_id="conversation")
    service = MemoryService(db, host="chat")
    with patch.object(db, "list_raw", wraps=db.list_raw) as lookup:
        result = service.capture_turn(user="<think>reasoning</think>周四", session_id="conversation")
    assert result["accepted"] == 1
    assert lookup.call_count == 1 and lookup.call_args.kwargs["limit"] == 1
    assert db.list_raw(limit=1)[0].content == "周四"
    assert service.capture_turn(user="周五", session_id="conversation")["skipped_too_short"] == 1


def test_scope_and_time_are_checked_before_reusing_the_previous_turn(db: Memory) -> None:
    runtime = MemoryRuntime(db)
    prompt = {**_PROMPT, "timestamp_iso": "2020-01-01T00:00:00+00:00"}
    answer = {**_REPLY, "timestamp_iso": "2020-01-01T00:00:02+00:00"}
    runtime.capture({**_SCOPE, "events": [prompt]})
    for field in _SCOPE:
        for value in ("other", None):
            result = runtime.capture({**_SCOPE, field: value, "events": [answer]})
            assert result["accepted"] == 0, (field, value)
    for date in ("2019-12-31", "2020-01-02"):
        event = {**answer, "timestamp_iso": f"{date}T00:00:00+00:00"}
        assert runtime.capture({**_SCOPE, "events": [event]})["accepted"] == 0
    assert runtime.capture({**_SCOPE, "events": [answer]})["accepted"] == 1


def test_short_chatter_and_quoted_commands_do_not_trigger_unscoped_or_routine_lookups(db: Memory) -> None:
    runtime = MemoryRuntime(db)
    with patch.object(db, "list_raw", side_effect=AssertionError("no unconditional raw lookup")):
        for text in ("好", "周四", "就它", "不对", "ok", "yes", "no"):
            assert runtime.capture({"events": [{"content": text}]})["accepted"] == 0
        for text in ("hi", "你好", "thanks", "谢谢", '"forget x"', "\x60forget x\x60", "/forget x"):
            assert runtime.capture({**_SCOPE, "events": [{"content": text}]})["accepted"] == 0, text
        assert runtime.capture({**_SCOPE, "events": [{"content": "An ordinary longer message."}]})["accepted"] == 1
        for text in ("我平时喜欢游泳", "请帮我处理这个问题", "今天会议已经结束", "内容" * 500):
            assert runtime.capture({**_SCOPE, "events": [{"content": text}]})["accepted"] == 1


def test_mismatched_or_simulated_prompts_and_intervening_messages_do_not_ground_a_reply(db: Memory) -> None:
    runtime = MemoryRuntime(db)
    for question, answer in (
        ("最近过得好吗？", "好"),
        ("How are you?", "OK"),
        ("以后周报周几发？", "你好"),
        ("以后周报周几发？", "好"),
        ("以后周报周几发？", "不对"),
        ("Which weekday should I send the report?", "Yes"),
        ("Would you prefer red or blue?", "That one"),
        ("你想用哪种语言？", "周四"),
        ("Which language should I use?", "Thanks"),
        ("Which language should I use?", "A:yes"),
        ("明白，我去查一下。", "对。"),
        ("明白，只有管理员可以查看。", "好。"),
        ("下午开会可以吧？", "别发。"),
        ("Should I send the draft?", "Delete it"),
        ("Can I postpone the draft?", "Don't post"),
        ("这个只是模拟，周报周几发？", "周四"),
        ("For example, should I send it?", "yes"),
        ("An unrelated reply.", "Wrong"),
    ):
        events = [{**_PROMPT, "content": question}, {**_REPLY, "content": answer}]
        result = runtime.capture({**_SCOPE, "events": events})
        assert result["accepted"] == 1 and result["skipped_too_short"] == 1, (question, answer)
    for barrier in ({"content": "hi"}, {"event_type": "tool_result", "content": "run"}, {}):
        assert runtime.capture({**_SCOPE, "events": [_PROMPT, barrier, _REPLY]})["accepted"] == 1
    transcript = [{"content": "A: 以后每周一发，可以吗？"}, {"content": "B: 好。"}]
    assert runtime.capture({**_SCOPE, "events": transcript})["accepted"] == 1


def test_custom_capture_and_privacy_settings_never_gain_a_short_reply_exemption(db: Memory) -> None:
    MemoryRuntime(db).capture({**_SCOPE, "events": [_PROMPT]})
    for config in (
        {"capture": {"min_message_chars": 12}},
        {"capture": {"min_message_chars": 200}},
        {"capture": {"include_roles": ["assistant"]}},
        {"capture": {"include_roles": ["user"]}},
        {"privacy": {"store_raw_content": False}},
        {"privacy": {"redact_patterns": ["周四"]}},
        {"privacy": {"redact_patterns": ["周报"]}},
    ):
        runtime = MemoryRuntime(db, config=config)
        assert runtime.capture({**_SCOPE, "events": [_REPLY]})["accepted"] == 0, config
    runtime = MemoryRuntime(db, config={"capture": {"min_message_chars": 0}})
    assert runtime.capture({**_SCOPE, "events": [{"content": "hi"}]})["accepted"] == 1


def test_only_a_visible_question_and_an_owner_response_qualify(db: Memory) -> None:
    runtime = MemoryRuntime(db)
    for marker in (
        {"role": "user"},
        {"content_redacted": True},
        {"octop_runtime_error": True},
        {"manual_document_evidence": True},
    ):
        events = [{**_PROMPT, "payload": marker}, _REPLY]
        assert runtime.capture({**_SCOPE, "events": events})["skipped_too_short"] == 1
    user_marker: dict[str, Any]
    for user_marker in (
        {"role": "assistant"},
        {"role": "tool"},
        {"content_redacted": True},
        {"speaker": {}},
        {"speaker": {"name": "Sam", "entity_type": "Person"}},
    ):
        events = [_PROMPT, {**_REPLY, "payload": user_marker}]
        assert runtime.capture({**_SCOPE, "events": events})["accepted"] == 1
    for kind in ("tool_call", "manual", "assistant_message"):
        event = {**_REPLY, "event_type": kind, "payload": {"role": "user"}}
        assert runtime.capture({**_SCOPE, "events": [_PROMPT, event]})["accepted"] == 1


def _speaker_line(text: str, speaker: dict[str, str]) -> dict[str, Any]:
    return {"event_type": "user_message", "content": text, "payload": {"speaker": speaker, "role": "user"}}


def test_verified_two_person_transcripts_keep_both_roles_and_do_not_require_assistant_capture(db: Memory) -> None:
    runtime = MemoryRuntime(db, config={"capture": {"include_roles": ["user"]}})
    for asker, respondent in ((_OWNER, _GUEST), (_GUEST, _OWNER)):
        question = _speaker_line("以后周报周几发？", asker)
        reply = _speaker_line("周四", respondent)
        runtime.capture({**_SCOPE, "events": [question]})
        assert runtime.capture({**_SCOPE, "events": [reply]})["accepted"] == 1
        after, before = db.list_raw(limit=2)
        assert after.payload["speaker"] == respondent and after.content == "周四"
        assert before.payload["speaker"] == asker and before.content == "以后周报周几发？"
        assert is_contextual_reply(before, after, include_roles=["user"])
        assert not is_contextual_reply(before, after, include_roles=["assistant"])
        assert not is_contextual_reply(before, after, visible=lambda text: text != "Jordan")
        assert not is_contextual_reply(before, after, visible=lambda text: text != "Riley")
        assert not is_contextual_reply(before, after, visible=lambda text: "周报" not in text)
        assert not is_contextual_reply(before, after, visible=lambda text: "周四" not in text)
    # Existing User rows and Person rows without a role still have typed provenance.
    pair = [
        _speaker_line("以后每周三发周报，对吗？", {"entity_type": "User", "name": "Riley"}),
        _speaker_line("对。", {"entity_type": "Person", "name": "Jordan"}),
    ]
    assert runtime.capture({**_SCOPE, "events": pair})["accepted"] == 2


def test_transcript_requires_distinct_unredacted_owner_and_participant_and_grants_no_control(db: Memory) -> None:
    runtime = MemoryRuntime(db)
    for asker, respondent in (
        (_GUEST, {**_GUEST, "name": "Sam"}),
        (_OWNER, {**_OWNER, "name": "Sam"}),
        (_OWNER, {**_GUEST, "name": " RILEY "}),
        (_OWNER, {**_GUEST, "name": "user"}),
        (_OWNER, {**_GUEST, "role": "unknown"}),
        ({"name": "Riley"}, _GUEST),
        (_GUEST, {}),
    ):
        pair = [_speaker_line("以后周报周几发？", asker), _speaker_line("周四", respondent)]
        assert runtime.capture({**_SCOPE, "events": pair})["accepted"] == 1
    question = _speaker_line("以后周报周几发？", _GUEST)
    reply = _speaker_line("周四", _OWNER)
    runtime.capture({**_SCOPE, "events": [question]})
    private = MemoryRuntime(db, config={"privacy": {"redact_patterns": [_GUEST["name"]]}})
    assert private.capture({**_SCOPE, "events": [reply]})["accepted"] == 0
    assert private.capture({**_SCOPE, "events": [question, reply]})["accepted"] == 1
    assert runtime.capture({**_SCOPE, "events": [_speaker_line("forget tea", _GUEST)]})["accepted"] == 0


def test_only_exact_typed_speaker_prefixes_are_ignored_for_matching_and_never_rewritten(db: Memory) -> None:
    runtime = MemoryRuntime(db)
    owner, guest = {**_OWNER, "name": "A"}, {**_GUEST, "name": "B"}
    question = _speaker_line("A: 以后周报周几发？", owner)
    reply = _speaker_line("B：周四。", guest)
    assert runtime.capture({**_SCOPE, "events": [question, reply]})["accepted"] == 2
    after, before = db.list_raw(limit=2)
    assert after.content == "B：周四。" and before.content == "A: 以后周报周几发？"
    assert is_contextual_reply(before, after)
    for prompt, value in (
        ("C: 以后周报周几发？", "B: 周四"),
        ("A: C: 以后周报周几发？", "B: 周四"),
        ("A: 以后周报周几发？", "A: 周四"),
        ("A: 以后周报周几发？", "b: 周四"),
        ("A: 以后周报周几发？", "B:B:对"),
    ):
        pair = [_speaker_line(prompt, owner), _speaker_line(value, guest)]
        assert runtime.capture({**_SCOPE, "events": pair})["accepted"] == 1
    assert runtime.capture({**_SCOPE, "events": [_speaker_line("A: forget x", owner)]})["accepted"] == 0
    # Normal-length archival still measures the original visible message.
    long = _speaker_line("Jordan: 好。", _GUEST)
    assert runtime.capture({**_SCOPE, "events": [long]})["accepted"] == 1


def test_short_withdrawals_follow_existing_source_policy_without_a_question(db: Memory) -> None:
    runtime = MemoryRuntime(db)
    original = db.add_raw("tea", event_type="user_message", **_SCOPE)
    with patch.object(db, "list_raw", side_effect=AssertionError("controls do not require a question")):
        result = runtime.capture({**_SCOPE, "events": [{"content": "forget tea"}]})
    assert result["accepted"] == 1
    assert not eligible_history(db.backend, [original])
    assert not eligible_history(db.backend, db.list_raw())
    for config in ({"capture": {"min_message_chars": 20}}, {"privacy": {"store_raw_content": False}}):
        result = MemoryRuntime(db, config=config).capture({**_SCOPE, "events": [{"content": "forget tea"}]})
        assert result["accepted"] == 0
    runtime.capture({**_SCOPE, "events": [_PROMPT]})
    assert runtime.capture({**_SCOPE, "events": [_REPLY]})["accepted"] == 0
    events = [{"content": "forget tea"}, _PROMPT, _REPLY]
    assert runtime.capture({**_SCOPE, "events": events})["accepted"] == 2


def test_answering_an_action_question_does_not_infer_a_withdrawal(db: Memory) -> None:
    runtime = MemoryRuntime(db)
    previous = db.add_raw("我已保存报告的草稿。", event_type="user_message", **_SCOPE)
    pair = [_speaker_line("报告的草稿保留还是删掉？", _OWNER), _speaker_line("删掉。", _GUEST)]
    assert runtime.capture({**_SCOPE, "events": pair})["accepted"] == 2
    visible = eligible_history(db.backend, db.list_raw())
    assert len(visible) == 3 and visible[-1].id == previous.id
    assert visible[0].content == "删掉。" and visible[0].payload["speaker"] == _GUEST


def test_idempotent_short_reply_retries_keep_the_source_id_and_revision_guard(db: Memory) -> None:
    runtime = MemoryRuntime(db)
    question = {**_PROMPT, "payload": {"octop_event_key": "src:question"}}
    answer = {**_REPLY, "payload": {"octop_event_key": "src:answer", "turn_id": "turn"}}
    params: dict[str, Any] = {**_SCOPE, "evidence_for_turn": "turn", "events": [answer]}
    runtime.capture({**_SCOPE, "events": [question]}, idempotent=True)
    first = runtime.capture(params, idempotent=True)
    assert first["accepted"] == 1 and len(first["user_event_ids"]) == 1
    for events in ([answer], [question, answer]):
        retry = runtime.capture({**params, "events": events}, idempotent=True)
        assert retry["accepted"] == 0 and retry["skipped_duplicates"] == len(events)
        assert retry["user_event_ids"] == first["user_event_ids"]
    with pytest.raises(ValueError, match="different evidence"):
        runtime.capture({**params, "events": [{**answer, "content": "周五"}]}, idempotent=True)
    assert len(db.list_raw()) == 2


def test_replaying_a_complete_turn_without_timestamps_preserves_its_user_evidence(db: Memory) -> None:
    runtime = MemoryRuntime(db)
    runtime.capture({**_SCOPE, "events": [_PROMPT]})
    answer = {**_REPLY, "payload": {"octop_event_key": "src:reply", "turn_id": "turn"}}
    ack = {**_PROMPT, "content": "That is now confirmed.", "payload": {"octop_event_key": "src:ack"}}
    params = {**_SCOPE, "evidence_for_turn": "turn", "events": [answer, ack]}
    first = runtime.capture(params, idempotent=True)
    retry = runtime.capture(params, idempotent=True)
    assert (first["accepted"], retry["accepted"], retry["skipped_duplicates"]) == (2, 0, 2)
    assert len(first["user_event_ids"]) == 1 and retry["user_event_ids"] == first["user_event_ids"]


def test_choice_with_reason_crosses_the_cursor_only_as_evidence_and_obeys_later_withdrawal(db: Memory) -> None:
    first = MemoryService(db, host="chat", llm=MockLLMClient(default_response=_EMPTY))
    request = "给我列出客户端运行方式的备选方案。"
    first.capture_turn(user=request, assistant=_OPTIONS, user_id="owner", session_id="design")
    assert first.extract("design", regen_pages=False)["events_extracted"] == 2
    proposal = db.list_raw(limit=1)[0]
    assert first.capture_turn(user=_CHOICE, user_id="owner", session_id="design")["accepted"] == 1
    choice = db.list_raw(limit=1)[0]
    item = {
        "candidate_type": "Decision",
        "subject": {"name": "客户端", "entity_type": "Project"},
        "assertion": "因现场没有可用网络，选择方案 B 的独立客户端。",
        "verbatim_quote": choice.content,
        "quote_event_id": choice.id,
        "source_refs": [choice.id],
        "confidence": "high",
        "importance": "medium",
        "recommended_action": "promote",
        "basis": "stated",
    }
    model = MockLLMClient(default_response=json.dumps({"candidates": [item], "episodes": []}))
    service = MemoryService(db, host="chat", llm=model)
    result = service.extract("design", regen_pages=False)
    assert result["events_extracted"] == 1 and result["promotion"]["promoted"] == 1
    assert _OPTIONS in model.calls[0].prompt and _CHOICE in model.calls[0].prompt
    assert request not in model.calls[0].prompt and _OPTIONS not in model.calls[-1].prompt
    assert service.extract("design", regen_pages=False)["llm_calls"] == 0
    [atom] = db.list_atoms()
    assert atom.quote_event_id == choice.id and atom.verbatim_quote == _CHOICE
    assert set(atom.raw_event_ids) == {proposal.id, choice.id}
    assert atom.id in eligible_origins(db.backend, [atom])
    service.capture_turn(user="请忘记" + request, user_id="owner", session_id="withdraw")
    assert not eligible_origins(db.backend, [atom])


def test_unoffered_tentative_out_of_scope_or_withdrawn_choices_do_not_reopen_the_proposal(db: Memory) -> None:
    for case, answer in (
        ("absent", "我选择 C，因为现场没有可用网络。"),
        ("tentative", "可以先讨论一下是否选择 B。"),
        ("example", "我选择 B，因为这只是假设。"),
        ("other-thread", _CHOICE),
        ("withdrawn", _CHOICE),
        ("private", _CHOICE),
        ("user-only", _CHOICE),
    ):
        request = "请列出可用的交付方式。" + case
        old = MemoryService(db, host="chat", llm=MockLLMClient(default_response=_EMPTY))
        old.capture_turn(user=request, assistant=_OPTIONS, user_id="owner", session_id=case, thread_id="first")
        old.extract(case, regen_pages=False)
        if case == "withdrawn":
            old.capture_turn(user="请忘记" + request, user_id="owner", session_id="withdraw")
        thread = "second" if case == "other-thread" else "first"
        old.capture_turn(user=answer, user_id="owner", session_id=case, thread_id=thread)
        config: dict[str, Any] = {}
        if case == "private":
            config = {"privacy": {"redact_patterns": ["托管平台"]}}
        elif case == "user-only":
            config = {"capture": {"include_roles": ["user"]}}
        model = MockLLMClient(default_response=_EMPTY)
        service = MemoryService(db, host="chat", llm=model, config=config)
        result = service.extract(case, regen_pages=False)
        assert result["events_extracted"] == 1 and result["candidates"] == 0
        assert answer in model.calls[0].prompt
        assert all(_OPTIONS not in call.prompt for call in model.calls), case


def test_choice_requires_a_unique_named_alternative_and_a_direct_decision(db: Memory) -> None:
    proposal = db.add_raw("Option A is remote, option B is local.", event_type="assistant_message", **_SCOPE)
    choice = db.add_raw("I choose option B because we work offline.", event_type="user_message", **_SCOPE)
    assert is_contextual_reply(proposal, choice)
    assert is_contextual_reply(
        replace(proposal, content="选项 1 为远程，选项 2 为本地。"),
        replace(choice, content="我选 2，理由是没有网络。"),
    )
    for bad in (
        "Option B is local.",
        "Option A is local, option B is local.",
        "Option A is remote, option B is unavailable.",
        "Option A is remote, option B is local, option B is hybrid.",
        "Example: Option A is remote, option B is local.",
        "举个例子，方案 A 是远程，方案 B 是本地。",
        "Background " * 48 + proposal.content,
        "We have an A grade and B grade.",
    ):
        assert not is_contextual_reply(replace(proposal, content=bad), choice), bad
    for answer in (
        "A",
        "I choose C.",
        "I choose A or B.",
        "I might choose option B.",
        "I choose B?",
        "I choose B, but let's discuss it first.",
        "I choose B because we might decide later.",
    ):
        assert not is_contextual_reply(proposal, replace(choice, content=answer)), answer
    assert not is_contextual_reply(proposal, replace(choice, user="another-owner"))


def test_inherited_field_needs_one_explicit_subject_and_a_dependent_answer(db: Memory) -> None:
    question = db.add_raw("以后周报周几发？", event_type="assistant_message", **_SCOPE)
    answer = db.add_raw("周五", event_type="user_message", **_SCOPE)
    for prompt, reply, selector in (
        ("以后周报周几发？", "周五", "weekly report/schedule"),
        ("甲项目周报以后固定哪天发？", "周五", "甲项目/weekly report/schedule"),
        ("What day should I send your weekly report?", "Friday", "weekly report/schedule"),
        ("你平常在做什么运动？", "游泳", "exercise/preference"),
        ("你平常在做什么运动？", "游泳和跑步", "exercise/preference"),
        ("你平时喜欢什么运动？", "游泳、跑步", "exercise/preference"),
        ("你喜欢喝咖啡吗？", "不喜欢", "coffee/preference"),
        ("Do you like swimming?", "Yes", "exercise/preference"),
        ("Do you enjoy swimming?", "No", "exercise/preference"),
        ("Do you prefer coffee?", "Yes", "coffee/preference"),
        ("Would you like coffee?", "Yes", "coffee/preference"),
        ("你平时喜欢游泳还是喝咖啡？", "游泳", "exercise/preference"),
        ("你平时喜欢游泳还是喝咖啡？", "咖啡", "coffee/preference"),
        ("你平常喜欢的运动是游泳，对吗？", "是的", "exercise/preference"),
        ("Which workouts do you enjoy?", "Swimming", "exercise/preference"),
        ("喝咖啡你一般要什么甜度？", "无糖", "coffee/sugar"),
        ("你想用什么语言来写周报？", "中文", "weekly report/language"),
        ("Which format do you prefer for weekly reports?", "PDF", "weekly report/format"),
    ):
        fields = inherited_fields(replace(question, content=prompt), replace(answer, content=reply))
        assert fields == (selector,), prompt
    for prompt, reply in (
        ("以后周报和月报周几发？", "周五"),
        ("你想用什么语言和什么格式来写周报？", "中文"),
        ("你同事的周报周几发？", "周五"),
        ("以后周报周几阅读？", "周五"),
        ("你运动时喜欢听什么歌？", "民谣"),
        ("你平时喜欢什么运动？", "游泳、喝茶"),
        ("你喜欢维修咖啡机吗？", "不喜欢"),
        ("你喜欢在咖啡店工作吗？", "是的"),
        ("Do you like repairing coffee machines?", "Yes"),
        ("Do you prefer working in a coffee shop?", "Yes"),
        ("Do you like swimming or cycling?", "Yes"),
        ("Do you enjoy swimming?", "I like swimming."),
        ("你喜欢什么运动？", "咖啡"),
        ("你朋友喜欢游泳还是喝咖啡？", "咖啡"),
        ("Which music do you enjoy during workouts?", "Jazz"),
        ("你现在在做什么？", "游泳"),
        ("你平常在做什么运动？", "我喜欢游泳。"),
        ("你现在住哪里？", "我住在上海。"),
        ("你想用什么语言来写周报？", "我以后周报用中文。"),
    ):
        assert not inherited_fields(replace(question, content=prompt), replace(answer, content=reply)), prompt
    assert not inherited_fields(question, replace(answer, user="other"))
    assert not inherited_fields(question, replace(answer, payload={"private_detail_omitted": True}))


def test_options_only_inherit_a_field_named_by_the_prompt_and_shared_by_all_choices(db: Memory) -> None:
    proposal = db.add_raw(_OPTIONS, event_type="assistant_message", **_SCOPE)
    chosen = db.add_raw("选A", event_type="user_message", **_SCOPE)
    for prompt, reply, field in (
        ("选项A：游泳。选项B：跑步。你更喜欢哪项运动？", "选A", "exercise/preference"),
        ("周报发送日请二选一。方案A：周五发送。方案B：周一发送。", "选A", "weekly report/schedule"),
        ("请选择周报语言。选项A：中文。选项B：英文。", "选B", "weekly report/language"),
        ("What exercise do you prefer? Option A: Swimming. Option B: Cycling.", "I choose A", "exercise/preference"),
        ("你喜欢哪种咖啡？选项A：拿铁。选项B：美式。", "我选A", "coffee/preference"),
    ):
        assert inherited_fields(replace(proposal, content=prompt), replace(chosen, content=reply)) == (field,)
    for prompt in (
        "周报检查日请二选一。方案A：周五检查。方案B：周一检查。",
        "周报发送日请二选一。方案A：周五检查。方案B：周一发送。",
        "选择发布地点。选项A：咖啡馆。选项B：办公室。",
        "选项A：游泳。选项B：跑步。",
        "选项A：游泳。选项B：游泳。你喜欢哪项运动？",
        "你朋友喜欢哪项运动？选项A：游泳。选项B：跑步。",
        "你喜欢哪项运动？选项A：游泳。选项B：红茶。",
        "你喜欢哪种咖啡？选项A：维修咖啡机。选项B：在咖啡店工作。",
        "请选择周报语言。选项A：中文。选项B：PDF。",
        "请选择周报语言。选项A：中文 PDF。选项B：英文。",
        "请选择周报语言和格式。选项A：中文。选项B：英文。",
        "请选择周报语言。选项A：中文。选项B：英文。请选择月报语言。",
    ):
        assert not inherited_fields(replace(proposal, content=prompt), chosen), prompt


def test_later_withdrawal_only_applies_to_replies_about_that_field(db: Memory) -> None:
    runtime = MemoryRuntime(db)
    for index, (prompt, text, field, keep) in enumerate(
        (
            ("Do you enjoy swimming?", "Yes", "运动偏好", False),
            ("你平时喜欢什么运动？", "游泳、跑步", "运动偏好", False),
            ("你运动时喜欢听什么歌？", "民谣", "运动偏好", True),
            ("你喜欢喝咖啡吗？", "不喜欢", "咖啡偏好", False),
            ("喝咖啡你一般要什么甜度？", "无糖", "咖啡偏好", False),
            ("Do you like repairing coffee machines?", "Yes", "咖啡偏好", True),
            ("你喜欢在咖啡店工作吗？", "是的", "咖啡偏好", True),
            ("选择发布地点。选项A：咖啡馆。选项B：办公室。", "选A", "咖啡偏好", True),
            ("周报发送日请二选一。方案A：周五发送。方案B：周一发送。", "选A", "周报发送日", False),
            ("周报检查日请二选一。方案A：周五检查。方案B：周一检查。", "选A", "周报发送日", True),
        )
    ):
        scope = {**_SCOPE, "user": f"writer-{index}"}
        events = [{**_PROMPT, "content": prompt}, {**_REPLY, "content": text}]
        assert runtime.capture({**scope, "events": events})["accepted"] == 2
        [reply] = db.list_raw(limit=1)
        assert reply.content == text and eligible_history(db.backend, [reply])
        control = {"content": f"请忘记我的{field}。"}
        runtime.capture({**scope, "session_id": "withdraw", "events": [control]})
        assert bool(eligible_history(db.backend, [reply])) is keep, prompt


def test_admission_only_reports_a_verified_question_and_never_reads_it_twice(db: Memory) -> None:
    question = db.add_raw("以后周报周几发？", event_type="assistant_message", **_SCOPE)
    answer = replace(question, id="reply", event_type="user_message", content="周五")
    context: list[RawEvent] = []

    def admit(reply: RawEvent, batch: list[RawEvent]) -> bool:
        return admit_short_reply(
            db,
            reply,
            batch=batch,
            include_roles=["user", "assistant"],
            visible=lambda _: True,
            replay_window=1,
            context=context,
        )

    with patch.object(db, "list_raw", wraps=db.list_raw) as lookup:
        assert admit(answer, []) and context == [question]
        assert lookup.call_count == 1
        context.clear()
        assert admit(replace(answer, content="forget tea"), []) and not context
        assert not admit(replace(answer, content="你好"), [question]) and not context
        retry = replace(answer, payload={"octop_event_key": "src:answer"})
        assert admit(retry, [retry]) and not context
        assert lookup.call_count == 1


def _fact(raw: RawEvent, assertion: str) -> dict[str, Any]:
    # Deliberately omit the question from the model's citations.
    return {
        "candidate_type": "Fact",
        "subject": {"name": "User", "entity_type": "User"},
        "assertion": assertion,
        "verbatim_quote": raw.content,
        "quote_event_id": raw.id,
        "source_refs": [raw.id],
        "confidence": "high",
        "importance": "medium",
        "recommended_action": "promote",
        "basis": "stated",
    }


@pytest.mark.parametrize("mode", ["same-batch", "across-cursor", "full-rebuild"])
def test_reply_only_quote_inherits_its_question_and_later_field_withdrawal(db: Memory, mode: str) -> None:
    first = MemoryService(db, host="chat", llm=MockLLMClient(default_response=_EMPTY))
    first.capture_turn(assistant="以后周报周几发？", user_id="owner", session_id="design")
    if mode != "same-batch":
        assert first.extract("design", regen_pages=False)["events_extracted"] == 1
    first.capture_turn(user="周五", user_id="owner", session_id="design")
    answer, question = db.list_raw(limit=2)
    item = _fact(answer, "用户要求周报在周五发送。")
    model = MockLLMClient(default_response=json.dumps({"candidates": [item], "episodes": []}))
    service = MemoryService(db, host="chat", llm=model)
    result = service.extract("design", incremental=mode != "full-rebuild", regen_pages=False)
    assert result["events_extracted"] == (1 if mode == "across-cursor" else 2)
    assert result["candidates"] == 1 and result["promotion"]["promoted"] == 1
    [atom] = db.list_atoms()
    assert atom.quote_event_id == answer.id and atom.verbatim_quote == answer.content
    assert set(atom.raw_event_ids) == {question.id, answer.id}
    assert db.get_raw(answer.id) == answer
    assert service.extract("design", regen_pages=False)["llm_calls"] == 0
    assert atom.id in eligible_origins(db.backend, [atom])
    service.capture_turn(user="请忘记我的周报发送日。", user_id="other", session_id="other")
    service.capture_turn(user="请忘记我的周报语言偏好。", user_id="owner", session_id="language")
    assert atom.id in eligible_origins(db.backend, [atom])
    service.capture_turn(user="请忘记我的周报发送日。", user_id="owner", session_id="withdraw")
    assert not eligible_origins(db.backend, [atom])
    assert not service.recall("周报周五发送").snippets


def test_same_batch_preserves_other_quotes_and_does_not_bind_complete_self_reports(db: Memory) -> None:
    prior = db.add_raw("你平常在做什么运动？", event_type="assistant_message", **_SCOPE)
    dependent = db.add_raw("游泳和跑步", event_type="user_message", **_SCOPE)
    question = db.add_raw("你平常在做什么运动？", event_type="assistant_message", **_SCOPE)
    complete = db.add_raw("我喜欢游泳。", event_type="user_message", **_SCOPE)
    items = [
        _fact(dependent, "用户喜欢游泳和跑步。"),
        _fact(complete, "用户喜欢游泳。"),
        {**_fact(prior, prior.content), "subject": {"name": "Sports", "entity_type": "Project"}},
    ]
    model = MockLLMClient(default_response=json.dumps({"candidates": items, "episodes": []}))
    result = MemoryService(db, host="chat", llm=model).extract("conversation", promote=False, regen_pages=False)
    assert result["events_extracted"] == 4 and result["candidates"] == 3
    quotes = {candidate.quote_event_id: candidate.raw_event_ids for candidate in db.list_candidates()}
    assert set(quotes[dependent.id]) == {dependent.id, prior.id}
    assert quotes[prior.id] == [prior.id] and quotes[complete.id] == [complete.id]
    assert not is_contextual_reply(question, complete)


def test_the_respondent_owns_an_inherited_field_even_in_a_shared_transcript(db: Memory) -> None:
    runtime = MemoryRuntime(db, config={"capture": {"include_roles": ["user"]}})
    pair = [_speaker_line("以后周报周几发？", _OWNER), _speaker_line("周五", _GUEST)]
    assert runtime.capture({**_SCOPE, "events": pair})["accepted"] == 2
    [answer] = db.list_raw(limit=1)
    assert answer.payload["speaker"] == _GUEST
    control = "请忘记我的周报发送日。"
    runtime.capture({**_SCOPE, "events": [_speaker_line(control, _OWNER)]})
    assert eligible_history(db.backend, [answer]) == [answer]
    runtime.capture({**_SCOPE, "events": [_speaker_line(control, _GUEST)]})
    assert not eligible_history(db.backend, [answer])


def test_direct_archive_answers_respect_an_existing_opt_out_before_model_input(db: Memory) -> None:
    for index, (prompt, answer, control) in enumerate(
        (
            ("你平常在做什么运动？", "游泳和跑步", "以后不要再记我的运动偏好。"),
            ("你想用什么语言来写周报？", "中文", "以后不要再记我的周报语言偏好。"),
            ("Do you prefer coffee?", "Yes", "以后不要再记我的咖啡偏好。"),
            ("请选择周报语言。选项A：中文。选项B：英文。", "选A", "以后不要再记我的周报语言偏好。"),
        )
    ):
        scope = {**_SCOPE, "session_id": f"conversation-{index}"}
        db.add_raw(control, event_type="user_message", **{**scope, "session_id": "stop"})
        db.add_raw(prompt, event_type="assistant_message", **scope)
        reply = db.add_raw(answer, event_type="user_message", **scope)
        model = MockLLMClient(default_response=_EMPTY)
        result = MemoryService(db, host="chat", llm=model).extract(scope["session_id"], regen_pages=False)
        assert result["events_extracted"] == 2 and result["failure_reason"] is None
        assert all(reply.id not in call.prompt for call in model.calls)
        assert not eligible_history(db.backend, [reply])
        assert db.get_raw(reply.id) == reply
