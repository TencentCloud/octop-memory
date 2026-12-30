"""Submission, re-delivery and archival opt-outs through the public runtime."""

from __future__ import annotations

from typing import Any

import pytest

from octop_memory import Memory, MemoryService
from octop_memory.application.runtime import MemoryRuntime
from octop_memory.domain.retention import eligible_history, extraction_evidence, reply_field_key
from octop_memory.ports.llm import MockLLMClient

_SCOPE: dict[str, Any] = {"user": "reader", "host": "example"}
_STOP = "以后不要再记我的运动偏好。"
_CLAIM = "我平时喜欢游泳。"
_REPLY = "收到，我知道你喜欢游泳。"
_OTHER = "以后周报固定在周五发送。"
_TIMESTAMP = "2026-01-08T09:00:00+00:00"


def _send(runtime: MemoryRuntime, msg: str, *, speaker: dict[str, str] | None = None) -> dict[str, Any]:
    mirror: dict[str, Any] = {"untrusted_copy": [{"text": msg + _REPLY}]}
    if speaker is not None:
        mirror.update(speaker=speaker)
    return runtime.capture(
        {
            **_SCOPE,
            "session_id": "b",
            "events": [
                {
                    "timestamp_iso": _TIMESTAMP,
                    "content": msg,
                    "payload": {**mirror, "octop_event_key": "request"},
                },
                {
                    "timestamp_iso": _TIMESTAMP,
                    "content": _REPLY,
                    "event_type": "assistant_message",
                    "payload": {**mirror, "octop_event_key": "answer"},
                },
            ],
        },
        idempotent=True,
    )


def _stop(memory: Memory) -> None:
    runtime = MemoryRuntime(memory)
    runtime.capture(
        {
            **_SCOPE,
            "session_id": "a",
            "events": [{"content": _STOP, "timestamp_iso": "2026-01-01T09:00:00+00:00"}],
        }
    )


@pytest.mark.parametrize("text", [_CLAIM + _OTHER, _OTHER + _CLAIM])
def test_partial_opt_out_commits_only_the_allowed_clause_and_retries(dual_memory: Memory, text: str) -> None:
    _stop(dual_memory)
    runtime = MemoryRuntime(dual_memory)
    assert _send(runtime, text)["accepted"] == 2
    assert _send(runtime, text)["skipped_duplicates"] == 2
    with pytest.raises(ValueError, match="different evidence"):
        _send(runtime, text.replace("周五", "周四"))
    saved = dual_memory.list_raw(session_id="b")
    assert len(saved) == 2
    assert "游泳" not in repr(saved)
    assert not dual_memory.search_raw("游泳")
    assert [e.content for e in eligible_history(dual_memory.backend, saved)] == [_OTHER]
    assert [e.content for e in extraction_evidence(saved)] == [_OTHER]
    model = MockLLMClient(default_response='{"episodes":[],"candidates":[]}')
    MemoryService(dual_memory, llm=model).extract("b", regen_pages=False)
    assert model.calls and all("游泳" not in entry.prompt and "周五" in entry.prompt for entry in model.calls)


@pytest.mark.parametrize("text", [_STOP + _CLAIM, "请忘记我的咖啡偏好。" + _CLAIM, "说明" * 320 + "。" + _CLAIM])
def test_held_clause_and_simultaneous_echo_never_reach_the_raw_index(dual_memory: Memory, text: str) -> None:
    _stop(dual_memory)
    runtime = MemoryRuntime(dual_memory)
    assert _send(runtime, text)["accepted"] == 2
    assert _send(runtime, text)["skipped_duplicates"] == 2
    saved = dual_memory.list_raw(session_id="b")
    assert len(saved) == 2
    assert "游泳" not in repr(saved)
    assert not dual_memory.search_raw("游泳")
    assert not eligible_history(dual_memory.backend, saved)
    if "咖啡" in text:
        assert any("忘记我的咖啡偏好" in e.content for e in saved)


@pytest.mark.parametrize("filtered", [False, True])
def test_redacting_the_owner_or_skipping_user_turns_cannot_reenable_echo(dual_memory: Memory, filtered: bool) -> None:
    _stop(dual_memory)
    config = {"capture": {"include_roles": ["assistant"]}} if filtered else {"privacy": {"redact_patterns": ["小林"]}}
    runtime = MemoryRuntime(dual_memory, config=config)
    owner = {"name": "小林", "role": "owner", "entity_type": "Person"}
    result = _send(runtime, _CLAIM, speaker=owner)
    assert result["accepted"] == (1 if filtered else 2)
    assert not dual_memory.search_raw("游泳")
    assert not eligible_history(dual_memory.backend, dual_memory.list_raw(session_id="b"))
    # Clearing a name cannot grant authority to revoke the account's other fields.
    runtime.capture(
        {
            **_SCOPE,
            "session_id": "c",
            "events": [
                {"content": "以后不要再记我的周报发送日。", "payload": {"speaker": owner}},
            ],
        }
    )
    MemoryRuntime(dual_memory).capture({**_SCOPE, "session_id": "d", "events": [{"content": _OTHER}]})
    assert [e.content for e in dual_memory.list_raw(session_id="d")] == [_OTHER]


def test_filtered_capture_and_imports_do_not_erase_old_history(dual_memory: Memory) -> None:
    _stop(dual_memory)
    original = "说明" * 320 + "。" + _CLAIM
    kept = dual_memory.add_raw(original, event_type="user_message", session_id="import", **_SCOPE)
    assert dual_memory.get_raw(kept.id) == kept
    assert not eligible_history(dual_memory.backend, [kept])
    example = MemoryRuntime(dual_memory)
    participant = {"name": "Rin", "role": "participant", "entity_type": "Person"}
    assert _send(example, _CLAIM, speaker=participant)["accepted"] == 2
    assert any(e.content == _CLAIM for e in dual_memory.list_raw(session_id="b"))


def test_new_answer_and_its_field_receipt_roll_back_together(
    dual_memory: Memory, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = dual_memory.set_meta

    def fail(key: str, value: str) -> None:
        if key == reply_field_key("answer-id"):
            raise RuntimeError("no receipt written")
        original(key, value)

    runtime = MemoryRuntime(dual_memory)
    params = {
        **_SCOPE,
        "session_id": "q",
        "events": [
            {"content": "以后周报周几发？", "event_type": "assistant_message", "payload": {"octop_event_key": "q"}},
            {"id": "answer-id", "content": "周五", "payload": {"octop_event_key": "a"}},
        ],
    }
    with monkeypatch.context() as patch:
        patch.setattr(dual_memory, "set_meta", fail)
        with pytest.raises(RuntimeError, match="no receipt"):
            runtime.capture(params, idempotent=True)
    assert not dual_memory.list_raw()
    assert not dual_memory.get_meta(reply_field_key("answer-id"))
    assert runtime.capture(params, idempotent=True)["accepted"] == 2
    assert dual_memory.get_meta(reply_field_key("answer-id"))


_PRIVATE = "正常内容保留。私人原因是电话值班，请不要对外透露。"
_SECRET = "My secret code is violet lotus."
_FORGET_SECRET = "Please do not remember my secret code."
_TOKEN = "晨曦清单"


def _purge_pending_parent(db: Memory) -> None:
    from datetime import UTC, datetime, timedelta

    assert db.delete_orphan_raw_events(before=datetime.now(UTC) + timedelta(hours=1), limit=20) > 0
    assert not db.list_raw(session_id="chat")


def _assert_answer_visibility(db: Memory, session: str, *, visible: bool) -> None:
    # A unique token in the answer prevents the original user claim from
    # satisfying any positive assertion about search or extraction.
    [reply] = db.list_raw(session_id=session, event_type="assistant_message")
    assert (_TOKEN in reply.content) is visible
    assert bool(eligible_history(db.backend, [reply])) is visible
    assert bool(db.search_raw(_TOKEN)) is visible
    if not visible:
        assert not reply.content and reply.payload["private_detail_omitted"]
        assert _TOKEN not in repr(reply.payload)
    model = MockLLMClient(default_response='{"episodes":[],"candidates":[]}')
    svc = MemoryService(db, llm=model)
    assert bool(svc.search(_TOKEN, thread_id="probe", corpus="evidence")["hits"]) is visible
    svc.extract(session, regen_pages=False)
    assert any(_TOKEN in call.prompt for call in model.calls) is visible


@pytest.mark.parametrize("idempotent", [False, True])
@pytest.mark.parametrize("delivery", ["split", "late", "gc", "other_user", "other_session"])
@pytest.mark.parametrize("policy", ["stop", "private", "allowed"])
def test_split_capture_keeps_only_the_matching_reply_private(
    dual_memory: Memory, policy: str, delivery: str, idempotent: bool
) -> None:
    db = dual_memory
    if policy == "stop":
        _stop(db)

    def deliver(role: str, body: str, turn: str, *, user: str = "reader", session: str = "chat") -> None:
        payload = {
            "role": role,
            "turn_id": turn,
            "octop_event_key": turn + "-" + role,
            "mirror": [{"body": body}],
        }
        params = {
            **_SCOPE,
            "user": user,
            "session_id": session,
            "events": [{"event_type": role + "_message", "content": body, "payload": payload}],
        }
        assert MemoryRuntime(db).capture(params, idempotent=idempotent)["accepted"] == 1
        if idempotent:
            assert MemoryRuntime(db).capture(params, idempotent=True)["skipped_duplicates"] == 1

    deliver("user", _PRIVATE if policy == "private" else _CLAIM, "original")
    if delivery == "gc":
        _purge_pending_parent(db)
    if delivery == "late":
        deliver("user", "这是下一轮正常的问题。", "next")
    session = "elsewhere" if delivery == "other_session" else "chat"
    user = "peer" if delivery == "other_user" else "reader"
    deliver("assistant", "这是您要求的晨曦清单。", "original", user=user, session=session)
    _assert_answer_visibility(db, session, visible=policy == "allowed" or delivery in {"other_user", "other_session"})


@pytest.mark.parametrize("delivery", ["split", "gc", "other_session", "other_user", "after_normal"])
@pytest.mark.parametrize("policy", ["stop", "private", "allowed"])
def test_service_without_turn_ids_scopes_the_latest_pending_response(
    dual_memory: Memory, policy: str, delivery: str
) -> None:
    db = dual_memory
    service = MemoryService(db)
    if policy == "stop":
        service.capture_turn(user=_STOP, user_id="reader", session_id="config")
    service.capture_turn(user=_PRIVATE if policy == "private" else _CLAIM, user_id="reader", session_id="chat")
    if delivery == "gc":
        _purge_pending_parent(db)
    if delivery == "after_normal":
        service.capture_turn(user="请推荐一本书。", user_id="reader", session_id="chat")
    session = "elsewhere" if delivery == "other_session" else "chat"
    user = "peer" if delivery == "other_user" else "reader"
    MemoryService(db).capture_turn(assistant="这是您要求的晨曦清单。", session_id=session, user_id=user)
    _assert_answer_visibility(db, session, visible=policy == "allowed" or delivery not in {"split", "gc"})


def _secret_command(
    text: str = _FORGET_SECRET, *, key: str = "erase", speaker: dict[str, str] | None = None
) -> dict[str, Any]:
    payload: dict[str, Any] = {"octop_event_key": key, "turn_id": "private", "nested": [{"copy": text}]}
    if speaker is not None:
        payload["speaker"] = speaker
    return {
        **_SCOPE,
        "session_id": "command",
        "evidence_for_turn": "private",
        "events": [{"content": text, "payload": payload}],
    }


@pytest.mark.parametrize("idempotent", [False, True])
@pytest.mark.parametrize("command", [_FORGET_SECRET, "Please do not remember my secret code is violet lotus."])
def test_omitted_command_retracts_old_evidence_without_saving_its_body(
    dual_memory: Memory, command: str, idempotent: bool
) -> None:
    db = dual_memory
    old = db.add_raw(_SECRET, event_type="user_message", session_id="before", **_SCOPE)
    reply = db.add_raw("You chose violet lotus.", event_type="assistant_message", session_id="before", **_SCOPE)
    assert eligible_history(db.backend, [old, reply]) == [old, reply]
    result = MemoryRuntime(db).capture(_secret_command(command), idempotent=idempotent)
    assert result["accepted"] == 1 and not result["user_event_ids"]
    [control] = db.list_raw(session_id="command")
    assert not control.content and control.payload["content_redacted"] and control.payload["private_detail_omitted"]
    assert "secret code" not in repr(control) and "violet lotus" not in repr(control)
    assert hasattr(db.backend, "migration_receipts")
    opaque = repr(db.backend.migration_receipts())
    assert "secret code" not in opaque and "violet lotus" not in opaque
    assert not eligible_history(db.backend, [old, reply, control])
    assert not MemoryService(db).search("violet lotus", thread_id="probe", corpus="evidence")["hits"]
    assert db.get_raw(old.id) == old  # A retrospective withdrawal preserves the original archive.


def test_an_omitted_value_and_echo_are_never_indexed(dual_memory: Memory) -> None:
    db = dual_memory
    params = _secret_command("Please do not remember my secret code: violet lotus.")
    params["events"].append(
        {
            "event_type": "assistant_message",
            "content": "I will not keep violet lotus.",
            "payload": {"octop_event_key": "ack", "turn_id": "private", "nested": [{"copy": _SECRET}]},
        }
    )
    assert MemoryRuntime(db).capture(params, idempotent=True)["accepted"] == 2
    assert len(db.list_raw()) == 2
    assert "violet lotus" not in repr(db.list_raw())
    assert not db.search_raw("violet lotus")
    assert not eligible_history(db.backend, db.list_raw())


def test_reused_redacted_delivery_cannot_withdraw_another_field(dual_memory: Memory) -> None:
    db = dual_memory
    old = db.add_raw(_SECRET, event_type="user_message", session_id="before", **_SCOPE)
    other = db.add_raw("My secret alias is amber plum.", event_type="user_message", session_id="before", **_SCOPE)
    runtime = MemoryRuntime(db)
    assert runtime.capture(_secret_command(), idempotent=True)["accepted"] == 1
    assert eligible_history(db.backend, [old, other]) == [other]
    second = "Please do not remember my secret alias."
    assert runtime.capture(_secret_command(second), idempotent=True)["skipped_duplicates"] == 1
    assert eligible_history(db.backend, [old, other]) == [other]
    assert runtime.capture(_secret_command(second, key="new-control"), idempotent=True)["accepted"] == 1
    assert not eligible_history(db.backend, [old, other])


def test_redacted_speaker_cannot_issue_an_account_wide_secret_withdrawal(dual_memory: Memory) -> None:
    db = dual_memory
    old = db.add_raw(_SECRET, event_type="user_message", session_id="before", **_SCOPE)
    owner = {"entity_type": "Person", "name": "Rin", "role": "owner"}
    runtime = MemoryRuntime(db, config={"privacy": {"redact_patterns": ["Rin"]}})
    assert runtime.capture(_secret_command(speaker=owner), idempotent=True)["accepted"] == 1
    assert eligible_history(db.backend, [old]) == [old]
    assert "Rin" not in repr(db.list_raw(session_id="command"))
    trusted = _secret_command(key="trusted", speaker=owner)
    assert MemoryRuntime(db).capture(trusted, idempotent=True)["accepted"] == 1
    assert not eligible_history(db.backend, [old])


@pytest.mark.parametrize("idempotent", [False, True])
def test_failure_after_private_control_rolls_back_authority_and_delivery(
    dual_memory: Memory, monkeypatch: pytest.MonkeyPatch, idempotent: bool
) -> None:
    db = dual_memory
    old = db.add_raw(_SECRET, event_type="user_message", session_id="before", **_SCOPE)
    advance = db._advance_restrictions

    def fail_after_update(updates: list[tuple[str, str]]) -> None:
        advance(updates)
        assert db.list_raw(session_id="command")
        assert not eligible_history(db.backend, [old])
        raise RuntimeError("simulated failure after private control")

    runtime = MemoryRuntime(db)
    with monkeypatch.context() as patch:
        patch.setattr(db, "_advance_restrictions", fail_after_update)
        with pytest.raises(RuntimeError, match="simulated failure"):
            runtime.capture(_secret_command(), idempotent=idempotent)
    assert not db.list_raw(session_id="command")
    assert eligible_history(db.backend, [old]) == [old]
    assert hasattr(db.backend, "migration_receipts")
    assert not db.backend.migration_receipts()
    assert runtime.capture(_secret_command(), idempotent=idempotent)["accepted"] == 1
    assert not eligible_history(db.backend, [old])


@pytest.mark.parametrize(
    "command",
    [
        "Please do not remember my secret code: violet lotus.",
        "Please do not remember this: My secret code is violet lotus.",
        "Please do not remember my secret code is violet lotus.",
    ],
)
def test_explicit_secret_value_withdraws_only_the_exact_match(dual_memory: Memory, command: str) -> None:
    db = dual_memory
    exact = db.add_raw(_SECRET, event_type="user_message", session_id="before", **_SCOPE)
    another = db.add_raw("My secret code is amber plum.", event_type="user_message", session_id="before", **_SCOPE)
    assert eligible_history(db.backend, [exact, another]) == [exact, another]
    assert MemoryRuntime(db).capture(_secret_command(command), idempotent=True)["accepted"] == 1
    assert eligible_history(db.backend, [exact, another]) == [another]
    assert "violet lotus" not in repr(db.list_raw(session_id="command"))
