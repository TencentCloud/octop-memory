"""A physical purge must not restore withdrawn facts or unverified legacy summaries."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from octop_memory import Memory, MemoryService
from octop_memory.application.runtime import _NotFoundError
from octop_memory.domain.retention import citation_controls, eligible_history, eligible_origins, prompt_exclusion_key
from octop_memory.pipeline.page.regenerator import eligible_entity_page
from octop_memory.storage.backends import LEGACY_BODY_LIMIT, PromptEvidenceReader, pruned_origin_key
from octop_memory.storage.backends.sqlite import SqliteMemoryBackend
from octop_memory.types import AtomCard, Entity, RawEvent


@pytest.fixture(params=["sqlite", "postgres"])
def memory(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Memory]:
    config = (
        {"db_path": str(tmp_path / "gc.sqlite")}
        if request.param == "sqlite"
        else {"dsn": request.getfixturevalue("postgres_dsn")}
    )
    with closing(Memory("gc_" + uuid4().hex, request.param, config)) as db:
        try:
            db.add_entity(Entity("project", "Project", "Garden", [], 0, datetime.now(UTC)))
            yield db
        finally:
            if request.param == "postgres":
                assert hasattr(db.backend, "purge_namespace")
                db.backend.purge_namespace()


def _event(memory: Memory, text: str, *, reply: bool = False) -> RawEvent:
    return memory.add_raw(
        text,
        event_type="assistant_message" if reply else "user_message",
        session_id="conversation",
        user="writer",
    )


def _atom(memory: Memory, event: RawEvent, *extra: RawEvent) -> AtomCard:
    atom = AtomCard(
        id=uuid4().hex,
        entity_id="project",
        candidate_id=uuid4().hex,
        raw_event_ids=[event.id, *(other.id for other in extra)],
        assertion=event.content,
        verbatim_quote=event.content,
        quote_event_id=event.id,
        search_terms=[],
        occurred_at=event.timestamp,
        confidence="high",
        importance="medium",
        created_at=event.timestamp,
    )
    memory.add_atom(atom)
    return atom


@pytest.mark.parametrize("orphan_parent", [False, True])
def test_purged_citations_stay_withdrawn_across_cache_and_path_reads(memory: Memory, orphan_parent: bool) -> None:
    service = MemoryService(memory)
    parent = _event(memory, "I booked the Orchid suite.")
    reply = _event(memory, "Confirmed the Orchid suite.", reply=True)
    other = _event(memory, "The garden is open.")
    atoms = [_atom(memory, reply), _atom(memory, other, reply)]
    if not orphan_parent:
        atoms.append(_atom(memory, parent))
    safe = _atom(memory, other)
    assert service.recall("Orchid", thread_id="probe").snippets
    for atom in atoms:
        service.get(f"atom/{atom.id}.md")
    _event(memory, "Forget " + parent.content)
    deadline = datetime.now(UTC) + timedelta(hours=1)
    assert not eligible_origins(memory.backend, atoms)

    def purge() -> None:
        if orphan_parent:
            assert memory.delete_orphan_raw_events(before=deadline, limit=1) == 1
            assert not memory.get_raw(parent.id) and memory.get_raw(reply.id)
            assert not eligible_origins(memory.backend, atoms)
        assert memory.backend.delete_raw_before(deadline) == (3 if orphan_parent else 4)

    with pytest.raises(RuntimeError, match="rollback"), memory.backend.transaction():
        purge()
        assert not eligible_origins(memory.backend, atoms)
        raise RuntimeError("rollback")
    assert memory.get_raw(parent.id) and memory.get_raw(reply.id)
    purge()
    assert memory.get_meta(prompt_exclusion_key(reply.id)) is None
    assert not service.recall("Orchid", thread_id="probe").snippets
    for atom in atoms:
        with pytest.raises(_NotFoundError):
            service.get(f"atom/{atom.id}.md")
    assert safe.id in eligible_origins(memory.backend, [safe])
    fresh = _event(memory, parent.content)
    _, hidden = citation_controls(memory.backend, [parent.id, reply.id, other.id, fresh.id])
    assert hidden == {parent.id, reply.id}
    # A restore can replay the old response by ID before its original parent.
    # The new user statement is independently authorized, not the old response.
    memory.backend.save_raw(reply)
    assert eligible_history(memory.backend, [reply, fresh]) == [fresh]
    assert not eligible_origins(memory.backend, atoms)
    with pytest.raises(_NotFoundError):
        service.get(f"raw/{reply.timestamp.date()}/{reply.id}.md")


def test_purged_mixed_source_cannot_authorize_a_surviving_clause(memory: Memory) -> None:
    day = "以后周报固定在周五发送。"
    event = _event(memory, "请忘记我的周报语言偏好。" + day)
    origins, blocked = citation_controls(memory.backend, [event.id])
    assert event.id in blocked and origins[event.id].instruction_hash
    assert memory.backend.delete_raw_before(event.timestamp + timedelta(hours=1)) == 1
    origins, blocked = citation_controls(memory.backend, [event.id])
    assert event.id in blocked and origins[event.id].instruction_hash is None
    memory.backend.save_raw(event)
    origins, blocked = citation_controls(memory.backend, [event.id])
    assert event.id in blocked and origins[event.id].instruction_hash is None


@pytest.mark.parametrize("snapshot", [False, True])
def test_legacy_page_invalidated_only_for_purged_contributors(memory: Memory, snapshot: bool) -> None:
    old = _atom(memory, _event(memory, "The Orchid suite was booked."))
    current = _atom(memory, _event(memory, "The Lilac suite was booked."))
    memory.mark_entity_page_dirty("project")
    assert memory.apply_entity_page_regen(
        "project",
        summary_markdown=(current if snapshot else old).assertion + "\n\n## My Notes\nKeep this note.",
        headline="Booking",
        topics=[],
    )
    before = memory.get_entity_page("project")
    assert before and not before.dirty and before.last_regen_at
    if snapshot:
        memory.set_meta(
            "page_sources/v1/project",
            json.dumps(
                {
                    "ids": [current.id],
                    "generated_at": before.last_regen_at.isoformat(),
                    "revision": before.mutation_version,
                }
            ),
        )
    assert memory.backend.supersede_atom(old.id, new_atom_id=current.id, deprecated_at=datetime.now(UTC))
    deadline = datetime.now(UTC) + timedelta(hours=1)
    assert memory.delete_deprecated_atoms(before=deadline, limit=1, dry_run=True) == 1
    assert memory.get_entity_page("project") == before
    with pytest.raises(RuntimeError, match="rollback"), memory.backend.transaction():
        assert memory.delete_deprecated_atoms(before=deadline, limit=1) == 1
        raise RuntimeError("rollback")
    assert memory.get_entity_page("project") == before and memory.get_atom(old.id)
    assert memory.delete_deprecated_atoms(before=deadline, limit=1) == 1
    after = memory.get_entity_page("project")
    if snapshot:
        assert after == before == eligible_entity_page(memory, "project")
    else:
        assert after and after.dirty and after.mutation_version == before.mutation_version + 1
        assert after.summary_version == before.summary_version and after.summary_markdown == before.summary_markdown
        assert eligible_entity_page(memory, "project") is None


def test_purging_multiple_atoms_does_not_create_a_page_or_dirty_a_neighbour(memory: Memory) -> None:
    memory.add_entity(Entity("neighbour", "Project", "Museum", [], 0, datetime.now(UTC)))
    memory.mark_entity_page_dirty("neighbour")
    assert memory.apply_entity_page_regen("neighbour", summary_markdown="Open", headline="Hours", topics=[])
    neighbour = memory.get_entity_page("neighbour")
    assert neighbour and not neighbour.dirty
    for content in ("First fact", "Second fact"):
        atom = _atom(memory, _event(memory, content))
        assert memory.backend.deprecate_atom(atom.id, deprecated_at=datetime.now(UTC))
    assert memory.get_entity_page("project") is None
    assert memory.delete_deprecated_atoms(before=datetime.now(UTC) + timedelta(hours=1), limit=2) == 2
    assert memory.get_entity_page("project") is None
    assert memory.get_entity_page("neighbour") == neighbour


@pytest.mark.parametrize("orphan", [False, True])
@pytest.mark.parametrize("control", ["请忘记我平时喜欢打羽毛球。", "请忘记我的运动偏好。"])
def test_later_withdrawal_follows_purged_evidence_and_reply(dual_memory: Memory, orphan: bool, control: str) -> None:
    store = dual_memory
    store.add_entity(Entity("project", "Project", "Garden", [], 0, datetime.now(UTC)))
    source = _event(store, "我现在喜欢的运动是羽毛球。" if "偏好" in control else "我平时喜欢打羽毛球。")
    reply = _event(store, "收到了，小唐平时喜欢打羽毛球。", reply=True)
    atoms = [_atom(store, reply)]
    if not orphan:
        atoms.append(_atom(store, source))
    ids = [atom.id for atom in atoms]
    limit = datetime.now(UTC) + timedelta(minutes=1)
    if orphan:
        assert store.delete_orphan_raw_events(before=limit, limit=1) == 1
        assert store.get_meta(pruned_origin_key(source.id)) is None
    else:
        assert store.backend.delete_raw_before(limit) == 2
    for atom in atoms:
        value = store.get_meta(pruned_origin_key(atom.quote_event_id))
        assert value and all(token not in value for token in ("conversation", "writer", "羽毛球", source.id))
    svc = MemoryService(store)
    assert svc.replayable_atom_ids(ids) == frozenset(ids)
    store.add_raw(control, event_type="user_message", session_id="other", user="wrong")
    assert svc.replayable_atom_ids(ids) == frozenset(ids)
    store.add_raw(control, event_type="user_message", session_id="other", user="writer")
    assert not svc.replayable_atom_ids(ids)
    assert not svc.recall("羽毛球").snippets
    assert not eligible_history(store.backend, [reply])
    for atom in atoms:
        with pytest.raises(_NotFoundError):
            svc.get(f"atom/{atom.id}.md")
    fresh = _event(store, source.content)
    assert eligible_history(store.backend, [fresh]) == [fresh]


def test_orphan_cleanup_only_retains_the_surviving_reply(dual_memory: Memory) -> None:
    parent = _event(dual_memory, "I prefer red badges.")
    reply = _event(dual_memory, "I will remember your badge.", reply=True)
    unrelated = _event(dual_memory, "My second preference is short replies.")
    deadline = datetime.now(UTC) + timedelta(minutes=1)
    with pytest.raises(RuntimeError, match="rollback"), dual_memory.backend.transaction():
        assert dual_memory.delete_orphan_raw_events(before=deadline, limit=1) == 1
        assert dual_memory.get_meta(pruned_origin_key(reply.id))
        raise RuntimeError("rollback")
    assert dual_memory.get_raw(parent.id)
    assert not dual_memory.get_meta(pruned_origin_key(reply.id))
    assert dual_memory.delete_orphan_raw_events(before=deadline, limit=1) == 1
    assert dual_memory.get_meta(pruned_origin_key(reply.id))
    assert dual_memory.delete_orphan_raw_events(before=deadline, limit=10) == 2
    for event in (parent, reply, unrelated):
        assert not dual_memory.get_meta(pruned_origin_key(event.id))


@pytest.mark.parametrize("withdraw_before_gc", [False, True])
def test_detached_reply_does_not_inherit_an_earlier_turn(dual_memory: Memory, withdraw_before_gc: bool) -> None:
    store = dual_memory
    store.add_entity(Entity("project", "Project", "Garden", [], 0, datetime.now(UTC)))
    previous = _event(store, "我平时喜欢游泳。")
    _atom(store, previous)
    parent = _event(store, "我喜欢柔和的灯光。")
    reply = _event(store, "好的，我会记下你喜欢柔和的灯光。", reply=True)
    atom = _atom(store, reply)
    service = MemoryService(store)
    backend = store.backend
    assert isinstance(backend, PromptEvidenceReader)
    assert backend.reply_parent_ids([reply.id]) == {reply.id: parent.id}

    def withdraw_sport() -> None:
        store.add_raw("请忘记我的运动偏好。", event_type="user_message", user="writer", session_id="elsewhere")

    if withdraw_before_gc:
        withdraw_sport()
    deadline = datetime.now(UTC) + timedelta(minutes=1)
    assert store.delete_orphan_raw_events(before=deadline, limit=1) == 1
    if not withdraw_before_gc:
        withdraw_sport()
    assert not store.get_raw(parent.id)
    assert not backend.reply_parent_ids([reply.id])
    assert backend.recall_origins([reply.id])[reply.id].detached_reply
    assert eligible_history(store.backend, [previous, reply]) == [reply]
    assert service.replayable_atom_ids([atom.id]) == {atom.id}
    marker = store.get_meta(pruned_origin_key(reply.id))
    assert store.backend.delete_raw_before(deadline) == 3
    assert marker and marker == store.get_meta(pruned_origin_key(reply.id))
    assert service.replayable_atom_ids([atom.id]) == {atom.id}
    _event(store, "请忘记" + parent.content)
    assert not service.replayable_atom_ids([atom.id])


def test_late_field_survives_gc_of_a_long_parent(dual_memory: Memory) -> None:
    store = dual_memory
    store.add_entity(Entity("project", "Project", "Garden", [], 0, datetime.now(UTC)))
    parent = _event(store, "字" * 540 + "。我平时喜欢游泳。")
    reply = _event(store, "记下了你的游泳习惯。", reply=True)
    fact = _atom(store, reply)
    deadline = datetime.now(UTC) + timedelta(minutes=1)
    assert store.delete_orphan_raw_events(before=deadline, limit=1) == 1
    assert not store.get_meta(pruned_origin_key(parent.id))
    marker = store.get_meta(pruned_origin_key(reply.id))
    assert marker and "游泳" not in marker and "writer" not in marker
    assert eligible_origins(store.backend, [fact])
    _event(store, "请忘记我的运动偏好。")
    assert not eligible_history(store.backend, [reply])
    assert not eligible_origins(store.backend, [fact])


def test_legacy_long_sources_are_checked_in_batches_without_backfill(
    dual_memory: Memory, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, tmp_path: Path
) -> None:
    store = dual_memory
    store.add_entity(Entity("project", "Project", "Garden", [], 0, datetime.now(UTC)))
    text = "我的材料如下。" + "云朵" * 300 + "。我平时喜欢游泳。"
    with monkeypatch.context() as legacy:
        # Reproduce the old write path, without the new supplementary markers.
        legacy.setattr(type(store.backend).__module__ + ".withdrawal_receipts", lambda _: [])
        sources = [_event(store, text) for _ in range(33)]
        reply = _event(store, "已记下游泳偏好。", reply=True)
        other = store.add_raw(text, event_type="user_message", user="another", session_id="elsewhere")
        big = _event(store, "字" * (LEGACY_BODY_LIMIT + 1))
        limit = _event(store, "字" * LEGACY_BODY_LIMIT)
    atoms = [_atom(store, event).id for event in (sources[0], reply)]
    service = MemoryService(store)
    assert service.replayable_atom_ids(atoms) == set(atoms)
    events = [*sources, reply, other, big, limit]
    assert eligible_history(store.backend, events) == events

    namespace = "other_" + uuid4().hex
    if isinstance(store.backend, SqliteMemoryBackend):
        peer = Memory(namespace, "sqlite", {"db_path": str(tmp_path / "isolated.sqlite")})
    else:
        peer = Memory(namespace, "postgres", {"dsn": request.getfixturevalue("postgres_dsn")})
    control = "以后不要再记我的运动偏好。"
    with closing(peer):
        try:
            _event(peer, control)
            assert eligible_history(store.backend, events) == events
        finally:
            if hasattr(peer.backend, "purge_namespace"):
                peer.backend.purge_namespace()
    _event(store, control)
    assert eligible_history(store.backend, events) == [other, limit]
    assert not service.replayable_atom_ids(atoms)
    assert all(store.get_meta(pruned_origin_key(e.id)) is None for e in events)


@pytest.mark.parametrize(
    ("length", "suffix", "legacy"),
    [
        (620, "私人原因是电话值班，请不要对外透露。", True),
        (620, "私密原因是电话值班，只能告诉你。", False),
        (620, "隐私原因是电话值班，请勿转述，不要外传。", False),
        (620, "保密原因是电话值班，不要分享。", False),
        (620, "My PRIVATE REASON is being on call. Never disclose this.", False),
        (LEGACY_BODY_LIMIT + 5, "私人原因是电话值班，请不要对外透露。", False),
    ],
)
def test_archive_private_suffix_is_independent_of_field_controls(
    dual_memory: Memory, monkeypatch: pytest.MonkeyPatch, length: int, suffix: str, legacy: bool
) -> None:
    store = dual_memory
    store.add_entity(Entity("project", "Project", "Garden", [], 0, datetime.now(UTC)))
    body = "我平时喜欢游泳。" + "甲" * length + "。" + suffix
    with monkeypatch.context() as capture:
        if legacy:
            capture.setattr(type(store.backend).__module__ + ".withdrawal_receipts", lambda _: [])
        user = _event(store, body)
    reply = _event(store, "我明白，不会泄露你在家负责座机值守的信息。", reply=True)
    assert bool(store.get_meta(pruned_origin_key(user.id))) is not legacy
    assert not user.payload.get("private_detail_omitted")
    facts = [_atom(store, user), _atom(store, reply)]
    service = MemoryService(store)
    assert not eligible_history(store.backend, [reply])
    assert not service.search("座机值守", thread_id="probe", corpus="evidence")["hits"]
    assert not service.replayable_atom_ids([a.id for a in facts])
    for fact in facts:
        with pytest.raises(_NotFoundError):
            service.get(f"atom/{fact.id}.md")
    assert store.backend.delete_raw_before(datetime.now(UTC) + timedelta(minutes=1)) == 2
    assert not service.replayable_atom_ids([a.id for a in facts])


def test_long_archive_privacy_terms_alone_do_not_suppress_history(dual_memory: Memory) -> None:
    prefix = "活动说明。" + "甲" * 620 + "。"
    events = [
        _event(dual_memory, prefix + "私人原因是电话值班。"),
        _event(dual_memory, "示例。" + prefix + "私密原因是电话值班，不要对外透露。"),
        _event(dual_memory, prefix + "My private reason is personal."),
        _event(dual_memory, "甲" * (LEGACY_BODY_LIMIT + 5)),
    ]
    assert eligible_history(dual_memory.backend, events) == events


def _scoped_event(store: Memory, user: str | None, turn: str | None, text: str, *, reply: bool = False) -> RawEvent:
    return store.add_raw(
        text,
        host="demo",
        event_type="assistant_message" if reply else "user_message",
        user=user,
        session_id="shared",
        thread_id="work",
        payload={"turn_id": turn} if turn else {},
    )


@pytest.mark.parametrize(
    ("source_user", "source_turn", "reply_user", "reply_turn", "linked"),
    [
        ("writer", "a", "other", "a", False),
        ("writer", "a", "writer ", "a", False),
        ("writer", None, "other", None, False),
        ("writer", "a", "writer", "b", True),  # Old hosts sometimes gave every event a new ID.
        ("writer", "a", None, "a", True),
        (None, "a", "writer", "a", True),
        ("writer", "a", "writer", None, True),
        ("writer", None, "writer", "a", True),
        ("", "", "", "", True),
    ],
)
def test_reply_scope_matches_before_and_after_gc(
    dual_memory: Memory,
    source_user: str | None,
    source_turn: str | None,
    reply_user: str | None,
    reply_turn: str | None,
    linked: bool,
) -> None:
    store = dual_memory
    backend = store.backend
    assert isinstance(backend, PromptEvidenceReader)
    store.add_entity(Entity("project", "Project", "Garden", [], 0, datetime.now(UTC)))
    parent = _scoped_event(store, source_user, source_turn, "安排说明。私人原因是电话值班，请不要对外透露。")
    reply = _scoped_event(store, reply_user, reply_turn, "这是您要求的第一份读书清单。", reply=True)
    atom = _atom(store, reply)
    assert backend.reply_parent_ids([reply.id]) == ({reply.id: parent.id} if linked else {})
    expected = [] if linked else [reply]
    assert eligible_history(backend, [reply]) == expected
    assert bool(eligible_origins(backend, [atom])) is not linked
    deadline = datetime.now(UTC) + timedelta(minutes=1)
    assert store.delete_orphan_raw_events(before=deadline, limit=1) == 1
    assert eligible_history(backend, [reply]) == expected
    assert bool(eligible_origins(backend, [atom])) is not linked
    assert store.backend.delete_raw_before(deadline) == 1
    assert bool(eligible_origins(backend, [atom])) is not linked


def test_turn_match_precedes_later_same_session_users_and_legacy_turns(dual_memory: Memory) -> None:
    store = dual_memory
    backend = store.backend
    assert isinstance(backend, PromptEvidenceReader)
    store.add_entity(Entity("project", "Project", "Garden", [], 0, datetime.now(UTC)))
    private = _scoped_event(store, "writer", "m", "安排说明。私人原因是电话值班，请不要对外透露。")
    public = _scoped_event(store, "writer", "n", "我喜欢蓝色标签。")
    legacy = _scoped_event(store, "writer", None, "请写一份清单。")
    other = _scoped_event(store, "other", "m", "我喜欢绿色标签。")
    responses = [
        _scoped_event(store, "writer", "m", "了解，我会注意值班安排。", reply=True),
        _scoped_event(store, "writer", "n", "已记下蓝色。", reply=True),
        _scoped_event(store, "writer", None, "这是清单。", reply=True),
        _scoped_event(store, "other", "m", "已记下绿色。", reply=True),
    ]
    atoms = [_atom(store, e) for e in responses]
    ids = [e.id for e in responses]
    assert backend.reply_parent_ids(ids) == dict(zip(ids, [private.id, public.id, legacy.id, other.id], strict=True))
    deadline = datetime.now(UTC) + timedelta(minutes=1)
    for _ in range(4):
        assert eligible_history(backend, responses) == responses[1:]
        assert set(eligible_origins(backend, atoms)) == {atom.id for atom in atoms[1:]}
        assert store.delete_orphan_raw_events(before=deadline, limit=1) == 1
    assert eligible_history(backend, responses) == responses[1:]
    assert not backend.reply_parent_ids(ids)
    assert store.backend.delete_raw_before(deadline) == 4
    _scoped_event(store, "writer", "retract", "请忘记" + public.content)
    assert set(eligible_origins(backend, atoms)) == {atoms[2].id, atoms[3].id}
