"""Codex redelivery may fill a missed property without reopening a reviewed one."""

import json
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Barrier
from typing import Literal
from uuid import uuid4

import pytest

from octop_memory import Memory, MemoryService
from octop_memory.pipeline.promotion import PromotionWorker
from octop_memory.types import Candidate, CodexFact, RawEvent


@pytest.fixture(params=["sqlite", "postgres"])
def connect(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Callable[[], Memory]]:
    config = (
        {"db_path": str(tmp_path / "receipts.sqlite")}
        if request.param == "sqlite"
        else {"dsn": request.getfixturevalue("postgres_dsn")}
    )
    namespace = "receipts_" + uuid4().hex
    with ExitStack() as stack:
        stores: list[Memory] = []

        def open_memory() -> Memory:
            store = stack.enter_context(closing(Memory(namespace, request.param, config)))
            stores.append(store)
            return store

        yield open_memory
        if stores and request.param == "postgres":
            stores[0].backend.purge_namespace()


@pytest.fixture
def memory(connect: Callable[[], Memory]) -> Memory:
    return connect()


def _facts(memory: Memory, turn: str = "one", *, delegated: bool = False) -> list[CodexFact]:
    clauses = [
        ("我希望以后周报使用中文。", "用户的周报语言为中文", "语言", "中文"),
        ("以后周报固定在周五发送。", "用户要求周报在周五发送", "发送日", "周五"),
        ("周报的格式固定为纯文本。", "用户要求纯文本周报", "格式", "纯文本"),
        ("固定通过邮件发周报。", "用户通过邮件接收周报", "渠道", "邮件"),
    ]
    mode = "octop_model_review" if delegated else "codex_review"
    event = RawEvent(
        id=uuid4().hex,
        host="codex",
        session_id="codex:test",
        thread_id=None,
        user="writer",
        timestamp=datetime.now(UTC),
        event_type="user_message",
        content="".join(row[0] for row in clauses),
        payload={"turn_id": turn, mode: True, "octop_event_key": "src:" + turn},
    )
    _, [captured] = memory.capture_raw_batch("writer", "codex:test", [event], ["src:" + turn])
    return [
        CodexFact(captured.id, "Preference", assertion, quote, "周报", aspect, value)
        for quote, assertion, aspect, value in clauses
    ]


def _submit(memory: Memory, *facts: CodexFact) -> list[Candidate]:
    return memory.propose_codex_facts(list(facts), caller="writer", review_model="reviewer")


@pytest.mark.parametrize("delegated", [False, True])
def test_redelivery_adds_missing_properties_in_receipt_order(memory: Memory, delegated: bool) -> None:
    language, day, layout, channel = _facts(memory, delegated=delegated)
    [first] = _submit(memory, language)
    assert _facts(memory, delegated=delegated)[0] == language
    assert len(memory.list_raw()) == 1
    initial, second = _submit(memory, day, replace(language, assertion="用户偏好中文周报"))
    assert initial == first and second.assertion == day.assertion
    assert _submit(memory, language, day) == _submit(memory, day) == [first, second]
    batch = _submit(memory, layout, channel)
    assert batch[:2] == [first, second] and batch[2].assertion == layout.assertion
    assert _submit(memory, channel) == batch
    assert len(memory.list_candidates()) == 3 and not memory.list_atoms()
    assert all(row.status == "needs_review" for row in batch)
    if delegated:
        assert all(row.payload["source_model"] == "reviewer" for row in batch)
    else:
        assert memory.get_last_codex_review("writer")["proposals"] == 3
    assert json.loads(memory.get_meta("codex.facts." + first.id)) == [row.id for row in batch]


def test_rephrasing_and_relabelling_cannot_reopen_a_rejection(memory: Memory) -> None:
    language, day, *_ = _facts(memory)
    [first] = _submit(memory, language)
    assert memory.update_candidate_status(first.id, status="rejected")
    saved = memory.get_candidate(first.id)
    for item in (
        replace(language, assertion="用户希望看中文周报"),
        replace(language, scope="报告", aspect="语种", assertion="用户希望看中文周报", quote="周报使用中文"),
        replace(day, aspect=language.aspect),
        replace(day, assertion=language.assertion),
        replace(day, aspect=""),
        replace(day, value=""),
        replace(day, value="周一"),
        replace(day, relation="exception"),
        replace(day, relation="change", target_id=first.id),
        replace(day, relation="conflict", target_id=first.id),
        replace(day, relation="repeat", target_id=first.id),
        replace(day, target_id=first.id),
    ):
        assert _submit(memory, item) == [saved]
    assert memory.list_candidates() == [saved] and not memory.list_atoms()
    assert _submit(memory, day)[0] == saved
    assert len(memory.list_candidates()) == 2


def test_another_message_must_supply_distinct_evidence(memory: Memory) -> None:
    language, day, *_ = _facts(memory)
    [first] = _submit(memory, language)
    event = memory.add_raw(
        language.quote + day.quote,
        event_type="user_message",
        host="codex",
        user="writer",
        session_id="codex:test",
        payload={"turn_id": "one", "codex_review": True},
    )
    relabelled = replace(language, event_id=event.id, assertion="用户喜欢中文周报", scope="每周报告", aspect="语种")
    missed = replace(day, event_id=event.id)
    with pytest.raises(ValueError, match="unavailable"):
        memory.propose_codex_facts([missed], caller="other")
    with pytest.raises(ValueError, match="quote"):
        _submit(memory, missed, replace(relabelled, quote="invented"))
    assert memory.list_candidates() == [first]
    original, second = _submit(memory, relabelled, missed)
    assert original == first and second.assertion == day.assertion and second.quote_event_id == event.id


def test_supplement_cannot_replace_an_earlier_value(memory: Memory) -> None:
    event = memory.add_raw(
        "我的周报固定在周六发送。",
        event_type="user_message",
        host="codex",
        user="writer",
        session_id="codex:test",
        payload={"turn_id": "earlier", "codex_review": True},
    )
    prior = CodexFact(event.id, "Preference", "用户要求周报在周六发送", event.content, "周报", "发送日", "周六")
    [draft] = _submit(memory, prior)
    live = PromotionWorker(memory).approve(draft).atom
    assert live
    language, day, *_ = _facts(memory)
    [first] = _submit(memory, language)
    original, conflict = _submit(memory, day)
    assert original == first and conflict.status == "conflict" and "codex_target" not in conflict.payload
    assert _submit(memory, replace(day, relation="change", target_id=live.id)) == [first, conflict]
    assert memory.list_atoms() == [live]


def test_merged_and_skipped_items_do_not_break_slot_allocation(memory: Memory) -> None:
    [original] = _submit(memory, _facts(memory, "earlier")[0])
    language, day, layout, channel = _facts(memory)
    repeat = replace(language, relation="repeat", target_id=original.id)
    [merged, second] = _submit(memory, replace(channel, relation="exception"), repeat, day)
    assert merged.id == original.id and merged.raw_event_ids == [original.quote_event_id, language.event_id]
    alias = replace(language, scope="报告", aspect="语种", assertion="用户希望看中文周报", quote="周报使用中文")
    assert _submit(memory, alias) == [merged, second]
    batch = _submit(memory, repeat, layout, channel)
    assert batch[:2] == [merged, second] and batch[2].assertion == layout.assertion
    assert _submit(memory, day, layout, channel) == batch
    assert len(memory.list_candidates()) == 3
    assert memory.get_last_codex_review("writer")["proposals"] == 3


def test_an_edited_atom_cannot_consume_the_same_receipt_twice(memory: Memory) -> None:
    language, day, layout, channel = _facts(memory)
    [draft] = _submit(memory, language)
    atom = PromotionWorker(memory).approve(draft).atom
    assert atom
    edited = memory.replace_atom(atom.id, assertion=day.assertion)
    assert edited
    # The live assertion changed, but its original Candidate and ID did not.
    batch = _submit(memory, day, layout, channel)
    assert [row.assertion for row in batch] == [language.assertion, layout.assertion, channel.assertion]
    assert len({row.id for row in batch}) == 3
    assert memory.list_atoms() == [edited]


def test_withdrawn_prior_citation_blocks_the_whole_extension(memory: Memory) -> None:
    language, day, *_ = _facts(memory)
    [draft] = _submit(memory, language)
    note = memory.add_raw(
        "我一直用中文写周报。",
        event_type="user_message",
        host="codex",
        user="writer",
        session_id="codex:test",
        payload={"turn_id": "again", "codex_review": True},
    )
    repeat = replace(language, event_id=note.id, quote=note.content, relation="repeat", target_id=draft.id)
    [updated] = _submit(memory, repeat)
    assert updated.raw_event_ids == [language.event_id, note.id]
    memory.add_raw("Forget " + note.content, event_type="user_message", host="codex", user="writer")
    with pytest.raises(ValueError, match="unavailable"):
        _submit(memory, day)
    assert memory.list_candidates() == [updated]
    assert json.loads(memory.get_meta("codex.facts." + draft.id)) == [draft.id]


def test_empty_or_incomplete_receipts_stay_closed(memory: Memory, monkeypatch: pytest.MonkeyPatch) -> None:
    language, day, *_ = _facts(memory)
    assert _submit(memory, replace(language, relation="exception")) == _submit(memory, language, day) == []
    language, day, *_ = _facts(memory, "later")
    [first] = _submit(memory, language)
    with monkeypatch.context() as patch:
        get_meta = memory.get_meta
        patch.setattr(memory, "get_meta", lambda key: None if key.startswith("codex.facts.") else get_meta(key))
        assert _submit(memory, day) == [first]  # fixed slots from before reconciliation
    with monkeypatch.context() as patch:
        get_candidate = memory.get_candidate
        patch.setattr(memory, "get_candidate", lambda cid: None if cid == first.id else get_candidate(cid))
        assert _submit(memory, day) == []  # e.g. retention removed a rejected row
    assert memory.list_candidates() == [first]


def test_missing_fact_and_receipt_commit_together(memory: Memory, monkeypatch: pytest.MonkeyPatch) -> None:
    language, day, layout, _ = _facts(memory)
    [first] = _submit(memory, language)
    set_meta = memory.set_meta

    def fail_receipt(key: str, value: str) -> None:
        set_meta(key, value)
        if key.startswith("codex.facts."):
            raise RuntimeError("receipt write failed")

    with monkeypatch.context() as patch:
        patch.setattr(memory, "set_meta", fail_receipt)
        with pytest.raises(RuntimeError, match="receipt write failed"):
            _submit(memory, day, layout)
        assert _submit(memory, language) == [first]
    assert memory.list_candidates() == [first]
    assert len(_submit(memory, day, layout)) == 3


def test_writers_extend_one_receipt_across_connections(memory: Memory, connect: Callable[[], Memory]) -> None:
    language, day, layout, _ = _facts(memory)
    [first] = _submit(memory, language)
    peer = connect()
    barrier = Barrier(2)

    def submit(store: Memory, item: CodexFact) -> list[Candidate]:
        barrier.wait(timeout=10)
        return _submit(store, item, language)

    with ThreadPoolExecutor(max_workers=2) as pool:
        batches = sorted(pool.map(submit, (memory, peer), (day, layout)), key=len)
    assert [len(batch) for batch in batches] == [2, 3]
    assert batches[0][0] == first and batches[0] == batches[1][:2]
    assert _submit(connect(), day, layout) == batches[1]
    assert {c.assertion for c in memory.list_candidates()} == {language.assertion, day.assertion, layout.assertion}


@pytest.mark.parametrize(("kind", "caller"), [("Preference", "writer"), ("Fact", "writer"), ("Fact", "other")])
def test_manual_save_requires_a_matching_subject_and_caller(
    memory: Memory, kind: Literal["Preference", "Fact"], caller: str
) -> None:
    node = MemoryService(memory).save(
        "用户的周报语言为中文", metadata={"source": "codex", "source_host": "test", "caller": caller}
    )
    old = memory.get_atom(node.atom_id)
    repeat = replace(_facts(memory)[0], kind=kind, relation="repeat", target_id=old.id)
    [reply] = _submit(memory, repeat)
    assert _submit(memory, repeat) == [reply]
    [live] = memory.list_atoms()
    if caller == "writer" and kind == "Fact":
        assert reply.id == old.candidate_id and live.raw_event_ids == [*old.raw_event_ids, repeat.event_id]
    else:
        # A neutral manual subject is not the account owner, even with the same token.
        assert live == old and reply.id != old.candidate_id
        assert reply.status == ("needs_review" if caller == "writer" else "conflict")
        assert "codex_target" not in reply.payload


def _message(memory: Memory, text: str) -> RawEvent:
    return memory.add_raw(
        text,
        event_type="user_message",
        host="codex",
        session_id="codex:test",
        user="writer",
        payload={"turn_id": uuid4().hex, "codex_review": True},
    )


@pytest.mark.usefixtures("deterministic_recall")
@pytest.mark.parametrize("live", [False, True], ids=["draft", "approved"])
@pytest.mark.parametrize(
    ("field", "hidden"),
    [("scope", "周报中文"), ("aspect", "语言"), ("aspect", "发送日中文"), ("value", "中文")],
)
def test_a_quoted_day_does_not_authorize_old_language_labels(
    memory: Memory, live: bool, field: str, hidden: str
) -> None:
    quote = "以后周报周五发送。"
    event = _message(memory, "我希望周报使用中文。" + quote)
    day = CodexFact(event.id, "Decision", "用户要求周报周五发送。", quote, "周报", "发送日", "周五")
    [draft] = _submit(memory, replace(day, **{field: hidden}))
    atom = PromotionWorker(memory).approve(draft).atom if live else None
    assert memory.related_codex_facts("writer", ["周报"])
    _message(memory, "请忘记我的周报语言偏好。")
    assert not memory.related_codex_facts("writer", ["周报", "语言", "中文"])
    with pytest.raises(ValueError, match="unavailable"):
        _submit(memory, day)
    # Withdrawing one field does not delete the archive or an independently grounded day.
    assert memory.get_raw(event.id) == event
    if live:
        assert atom and atom.id in {s.source_id for s in MemoryService(memory).recall("周报").snippets}
    # Supplying the old ID explicitly must not merge into a filtered target.
    fresh = _message(memory, quote)
    target = atom.id if atom else draft.id
    [conflict] = _submit(memory, replace(day, event_id=fresh.id, relation="repeat", target_id=target))
    assert conflict.status == "conflict" and "codex_target" not in conflict.payload
    assert memory.get_candidate(draft.id).raw_event_ids == [event.id]


@pytest.mark.parametrize("contextual", [False, True], ids=["standalone", "inherited-topic"])
def test_mixed_proposal_and_retry_use_the_authorized_clause_only(memory: Memory, contextual: bool) -> None:
    if contextual:
        event = _message(memory, "忘掉甲项目周报语言，以后改周二发。")
        day = CodexFact(
            event.id, "Decision", "甲项目周报以后改周二发。", "以后改周二发。", "甲项目周报", "发送日", "周二"
        )
    else:
        event = _message(memory, "请忘记我的周报语言偏好。以后周报周五发送。")
        day = CodexFact(event.id, "Decision", "用户要求周报周五发送。", "以后周报周五发送。", "周报", "发送日", "周五")
    unsafe = [replace(day, scope="乙项目周报"), replace(day, aspect="语言"), replace(day, value="中文")]
    for item in unsafe:
        with pytest.raises(ValueError, match="unavailable"):
            _submit(memory, item)
    assert not memory.list_candidates()
    [draft] = _submit(memory, day)
    assert _submit(memory, day) == [draft]
    for item in unsafe:
        with pytest.raises(ValueError, match="unavailable"):
            _submit(memory, item)
    [visible] = memory.related_codex_facts("writer", ["周报"])
    assert (visible["scope"], visible["aspect"], visible["value"]) == (day.scope, day.aspect, day.value)
    assert memory.list_candidates() == [draft]
    atom = PromotionWorker(memory).approve(draft).atom
    [approved] = memory.related_codex_facts("writer", ["周报"])
    assert atom and approved["target_id"] == atom.id
    assert _submit(memory, day) == [memory.get_candidate(draft.id)]


@pytest.mark.parametrize("live", [False, True], ids=["draft", "approved"])
@pytest.mark.parametrize("keep", [0, 1], ids=["coffee", "exercise"])
def test_partial_receipt_preserves_only_the_authorized_sibling(memory: Memory, live: bool, keep: int) -> None:
    source = _message(memory, "我平时喜欢喝拿铁咖啡，每周五固定健身。")
    facts = [
        CodexFact(source.id, "Preference", "用户平时喜欢喝拿铁咖啡。", "我平时喜欢喝拿铁咖啡", "user", "饮品", "拿铁"),
        CodexFact(source.id, "Fact", "用户每周五固定健身。", "每周五固定健身。", "user", "运动", "健身"),
    ]
    drafts = _submit(memory, *facts)
    key = "codex.facts." + drafts[0].id
    receipt = memory.get_meta(key)
    if live:
        for draft in drafts:
            assert PromotionWorker(memory).approve(draft).atom
    _message(memory, "请忘记我的运动偏好。" if keep == 0 else "请忘记我的咖啡偏好。")
    [visible] = memory.related_codex_facts("writer", ["咖啡", "健身"])
    assert visible["candidate_id"] == drafts[keep].id
    assert visible["aspect"] == facts[keep].aspect
    survivor = memory.get_candidate(drafts[keep].id)
    assert _submit(memory, facts[keep]) == [survivor]
    with pytest.raises(ValueError, match="unavailable"):
        _submit(memory, *facts)
    extra = memory.add_raw(
        "以后周报固定在周二发送。",
        event_type="user_message",
        user=source.user,
        host=source.host,
        session_id=source.session_id,
        payload=source.payload,
    )
    day = CodexFact(extra.id, "Decision", "用户要求周报在周二发送。", extra.content, "周报", "发送日", "周二")
    assert _submit(memory, day) == [survivor]
    assert memory.get_meta(key) == receipt and len(memory.list_candidates()) == 2


@pytest.mark.parametrize(("user", "turn"), [("other", "one"), ("writer", "other")])
def test_receipt_pointer_cannot_authorize_an_unrelated_source(memory: Memory, user: str, turn: str) -> None:
    language, day, *_ = _facts(memory)
    [own] = _submit(memory, language)
    event = memory.add_raw(
        "以后给我发送纯文本周报。",
        event_type="user_message",
        host="codex",
        session_id="codex:test",
        user=user,
        payload={"turn_id": turn, "codex_review": True},
    )
    other = CodexFact(event.id, "Decision", "周报固定为纯文本。", event.content, "周报", "格式", "纯文本")
    [unrelated] = memory.propose_codex_facts([other], caller=user)
    # A stale/imported pointer is not authority, even when the stored fact is valid in isolation.
    memory.set_meta("codex.facts." + own.id, json.dumps([unrelated.id]))
    for fact in (replace(day, relation="exception"), day):
        with pytest.raises(ValueError, match="unavailable"):
            _submit(memory, fact)
    assert len(memory.list_candidates()) == 2
