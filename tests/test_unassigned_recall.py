"""A first-person manual statement supplies evidence, never an account identity."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import pytest

from octop_memory import Memory, MemoryService
from octop_memory.domain.identity import UNASSIGNED_ENTITY_ID
from octop_memory.pipeline.recall.parser import parse_query
from octop_memory.pipeline.recall.router import route
from octop_memory.storage.vector import EmbeddingProvider, VectorIndex
from octop_memory.types import Entity

OS = "I use Debian as my operating system."
FOOD = "我喜欢吃糖醋排骨。"
TITLE = "我的当前职位是主管。"
OS_QUERY = "What operating system do I use?"
FOOD_QUERY = "我喜欢吃什么？"
TITLE_QUERY = "我的职位是什么？"
PAIRS = [
    (OS, OS_QUERY),
    (FOOD, FOOD_QUERY),
    (TITLE, TITLE_QUERY),
    ("My job title is Auditor.", "What is my job title?"),
]


@pytest.mark.parametrize(("fact", "query"), PAIRS)
@pytest.mark.parametrize("with_owner", [False, True])
def test_direct_self_save_is_evidence_only(dual_memory: Memory, fact: str, query: str, with_owner: bool) -> None:
    memory = dual_memory
    service = MemoryService(memory)
    if with_owner:
        memory.create_atom("I have two cats.", entity_type="User", entity_name="User")
    service.save("I keep my keys on a red hook.")
    leaf = service.save(fact)
    assert leaf.atom_id
    decision = route(memory, parse_query(query), atom_only=True, state_clock=datetime.now(UTC))
    assert UNASSIGNED_ENTITY_ID not in decision.resolved_entity_ids
    result = service.recall(query, thread_id="probe", include_evidence=True)
    assert [(s.layer, s.source_id, s.text) for s in result.snippets] == [("atom", leaf.atom_id, fact)]
    assert not memory.list_active_entities("probe")
    assert not memory.match_entity_names(["general"])
    assert len(memory.list_entities(entity_type="User")) == int(with_owner)
    assert not service.recall(query, manual_context={"MEMORY.md": fact}).snippets


@pytest.mark.parametrize(("fact", "query"), [(OS, OS_QUERY), (TITLE, TITLE_QUERY), (FOOD, FOOD_QUERY)])
def test_no_neighbor_or_quotation_fallback(dual_memory: Memory, fact: str, query: str) -> None:
    db = dual_memory
    svc = MemoryService(db)
    _, guest, _ = db.create_atom(fact, entity_name="Robin", entity_type="Person")
    db.create_atom(fact, entity_name="Canopy", entity_type="Project")
    db.add_raw(fact, event_type="user_message", session_id="earlier")
    svc.save("Robin says " + fact)
    assert not svc.recall(query, thread_id="other", include_evidence=True).snippets
    svc.save(fact, topic="Canopy")
    assert not svc.recall(query).snippets
    svc.save(fact)
    assert not svc.recall(query, context_entity_ids=(guest.id,), thread_id="guests", include_evidence=True).snippets


@pytest.mark.parametrize(
    ("fact", "query"),
    [
        ("我的同事喜欢吃糖醋排骨。", FOOD_QUERY),
        ("我喜欢吃面。朋友喜欢吃糖醋排骨。", FOOD_QUERY),
        ("我同事的当前职位是主管。", TITLE_QUERY),
        ("用户的当前职位是主管。", TITLE_QUERY),
        ("I use a laptop.", OS_QUERY),
        ("I use Debian as my operating system for Project Canopy.", OS_QUERY),
        ("My friend and I use Debian as our operating system.", OS_QUERY),
    ],
)
def test_ambiguous_statements_are_not_manual_self_evidence(dual_memory: Memory, fact: str, query: str) -> None:
    svc = MemoryService(dual_memory)
    svc.save(fact)
    assert not svc.recall(query).snippets


def test_no_arbitrary_choice_or_resurrection(dual_memory: Memory) -> None:
    svc = MemoryService(dual_memory)
    svc.save(OS)
    svc.save(OS.replace("Debian", "Fedora"))
    svc.save(TITLE)
    svc.save("我的当前职位是会计。")
    assert not svc.recall(OS_QUERY).snippets
    assert not svc.recall(TITLE_QUERY).snippets
    owner, _, _ = dual_memory.create_atom("我的当前职位是教师。", entity_name="User", entity_type="User")
    assert [s.source_id for s in svc.recall(TITLE_QUERY).snippets] == [owner.id]


def test_owner_exit_and_cutoff_veto_direct_title(dual_memory: Memory) -> None:
    svc = MemoryService(dual_memory)
    svc.save(TITLE)
    assert not svc.recall(TITLE_QUERY, now=datetime.now(UTC) - timedelta(days=1)).snippets
    dual_memory.create_atom("我已离职。", entity_name="User", entity_type="User")
    assert not svc.recall(TITLE_QUERY).snippets


def test_manual_match_cannot_be_supplied_by_vector_or_history(dual_memory: Memory) -> None:
    svc = MemoryService(dual_memory)
    leaf = svc.save(OS)
    assert leaf.atom_id
    dual_memory.add_raw(OS, event_type="user_message", session_id="earlier")
    provider, index = Mock(spec=EmbeddingProvider), Mock(spec=VectorIndex)
    index.search.return_value = [leaf.atom_id]
    provider.embed.return_value = [1.0]
    dual_memory._embedding_provider, dual_memory._vector_index = provider, index
    assert [s.source_id for s in svc.recall(OS_QUERY).snippets] == [leaf.atom_id]
    assert dual_memory.deprecate_atom(leaf.atom_id)
    assert not svc.recall(OS_QUERY, thread_id="new", include_evidence=True).snippets
    index.search.assert_not_called()
    provider.embed.assert_not_called()


@pytest.mark.parametrize("on_owner", [True, False])
def test_personal_question_keeps_the_named_project(dual_memory: Memory, on_owner: bool) -> None:
    db = dual_memory
    expected = {}
    for project, browser in (("Atlas", "Chrome"), ("Beacon", "Safari")):
        db.create_atom(f"{project} is a project.", entity_name=project, entity_type="Project")
        fact, _, _ = db.create_atom(
            f"I use the {browser} browser for {project}.",
            entity_name="User" if on_owner else project,
            entity_type="User" if on_owner else "Project",
        )
        expected[project] = fact.id
    db.create_atom("I use the Opera browser for Atlas.", entity_name="Robin", entity_type="Person")
    svc = MemoryService(db)
    svc.save("I use the Edge browser.")
    for project, aid in expected.items():
        result = svc.recall(f"What browser do I use for {project}?", thread_id="probe", include_evidence=True)
        assert [s.source_id for s in result.snippets] == [aid]


def test_unregistered_group_does_not_authorize_a_participant(dual_memory: Memory) -> None:
    db = dual_memory
    _, peer, _ = db.create_atom("读书会上我平时喝柠檬茶。", entity_name="小何", entity_type="Person")
    svc = MemoryService(db)
    query = "读书会上我平时喝什么？"
    assert not svc.recall(query, context_entity_ids=(peer.id,)).snippets
    own, _, _ = db.create_atom("读书会上我平时喝柚子茶。", entity_name="User", entity_type="User")
    assert [s.source_id for s in svc.recall(query, context_entity_ids=(peer.id,)).snippets] == [own.id]


def test_owner_evidence_wins_but_an_unrelated_verb_does_not(dual_memory: Memory) -> None:
    db = dual_memory
    svc = MemoryService(db)
    saved = svc.save(OS)
    db.create_atom("I use a bicycle on weekends.", entity_name="User", entity_type="User")
    assert [s.source_id for s in svc.recall(OS_QUERY).snippets] == [saved.atom_id]
    own, _, _ = db.create_atom(OS.replace("Debian", "Fedora"), entity_name="User", entity_type="User")
    ids = [s.source_id for s in svc.recall(OS_QUERY).snippets]
    assert ids[0] == own.id and saved.atom_id not in ids


def test_owner_withdrawal_cannot_revive_an_unscoped_save(dual_memory: Memory) -> None:
    db = dual_memory
    service = MemoryService(db)
    leaf = service.save(OS)
    assert leaf.atom_id
    source = db.get_atom(leaf.atom_id)
    assert source
    db.add_entity(Entity("own", "Person", "User", [], 0, datetime.now(UTC), is_owner=True))
    current = OS.replace("Debian", "Fedora")
    event = db.add_raw(current, event_type="user_message", user="one", session_id="s1")
    atom = replace(
        source,
        id="actual",
        entity_id="own",
        candidate_id="accepted",
        raw_event_ids=[event.id],
        quote_event_id=event.id,
        assertion=current,
        verbatim_quote=current,
        occurred_at=event.timestamp,
    )
    db.add_atom(atom)
    assert [s.source_id for s in service.recall(OS_QUERY).snippets] == ["actual"]
    db.add_raw("Forget that " + current, event_type="user_message", user="one", session_id="s2")
    assert not service.recall(OS_QUERY, thread_id="s3", include_evidence=True).snippets


def test_a_manual_key_or_a_shared_name_cannot_supply_proof(dual_memory: Memory) -> None:
    db = dual_memory
    svc = MemoryService(db)
    leaf = svc.save("I prefer warm tea.")
    assert leaf.atom_id
    original = db.get_atom(leaf.atom_id)
    assert original
    raw = db.add_raw(OS, event_type="user_message")
    db.add_atom(
        replace(original, id="fake", assertion=OS, verbatim_quote=OS, raw_event_ids=[raw.id], quote_event_id=raw.id)
    )
    assert not svc.recall(OS_QUERY).snippets
    svc.save(TITLE)
    for key in ("a", "b"):
        db.add_entity(Entity(key, "Person", "Robin", [], 0, datetime.now(UTC), is_owner=True))
    assert not svc.recall(TITLE_QUERY).snippets
    assert not svc.recall("What is Robin's job title?").snippets


@pytest.mark.parametrize(
    ("fact", "negative", "query"),
    [
        (OS, "I no longer use Debian as my operating system.", OS_QUERY),
        (FOOD, "我不再喜欢吃糖醋排骨。", FOOD_QUERY),
        (TITLE, "我已辞职。", TITLE_QUERY),
    ],
)
def test_direct_statements_cannot_silently_override_one_another(
    dual_memory: Memory, fact: str, negative: str, query: str
) -> None:
    svc = MemoryService(dual_memory)
    svc.save(fact)
    svc.save(negative)
    assert not svc.recall(query).snippets


@pytest.mark.parametrize("semantic", [False, True])
@pytest.mark.parametrize("subject", ["设计的书签颜色", "订购的水杯容量", "自己绘制的海报尺寸"])
def test_item_actor_and_object_are_independent(dual_memory: Memory, subject: str, semantic: bool) -> None:
    db = dual_memory
    ids: dict[str, str] = {}
    for actor, value in (("用户", "甲"), ("郑琴", "乙"), ("曹文", "丙")):
        atom, _, _ = db.create_atom(
            f"{actor}{subject}是{value}。",
            entity_name="User" if actor == "用户" else actor,
            entity_type="User" if actor == "用户" else "Person",
        )
        ids[actor] = atom.id
    wrong, _, _ = db.create_atom("用户设计的笔筒颜色是灰色。", entity_name="User", entity_type="User")
    misplaced, _, _ = db.create_atom(f"我的同学{subject}是丁。", entity_name="User", entity_type="User")
    if semantic:
        provider, index = Mock(spec=EmbeddingProvider), Mock(spec=VectorIndex)
        index.search.return_value = [wrong.id, misplaced.id, *reversed(ids.values())]
        provider.embed.return_value = [1.0]
        db._embedding_provider, db._vector_index = provider, index
    svc = MemoryService(db)

    def hits(query: str) -> set[str]:
        result = svc.recall(query, thread_id="items", include_evidence=True)
        return {s.source_id for s in result.snippets}

    assert hits(f"我{subject}是什么？") == {ids["用户"]}
    assert hits(f"郑琴{subject}是什么？") == {ids["郑琴"]}
    both = {ids["用户"], ids["郑琴"]}
    assert hits(f"我与郑琴{subject}分别是什么？") == both
    assert hits(f"郑琴和我各自{subject}是什么？") == both
    assert hits(f"我、郑琴和曹文{subject}分别是什么？") == set(ids.values())


def test_personal_object_needs_a_self_source(dual_memory: Memory) -> None:
    db = dual_memory
    svc = MemoryService(db)
    query = "我制作的礼盒尺寸是什么？"
    _, guest, _ = db.create_atom("安宁制作的礼盒尺寸是大号。", entity_name="安宁", entity_type="Person")
    db.add_raw("我制作的礼盒尺寸是中号。", event_type="user_message", session_id="earlier")
    assert not svc.recall(query, thread_id="new", context_entity_ids=(guest.id,), include_evidence=True).snippets
    leaf = svc.save("我制作的礼盒尺寸是小号。")
    assert [s.source_id for s in svc.recall(query).snippets] == [leaf.atom_id]
    db.create_atom("用户制作的相框尺寸是十寸。", entity_name="User", entity_type="User")
    assert [s.source_id for s in svc.recall(query).snippets] == [leaf.atom_id]
    assert not svc.recall("我与陌生人制作的礼盒尺寸分别是什么？").snippets
    db.add_entity(Entity("namesake", "Person", "安宁", [], 0, datetime.now(UTC)))
    assert not svc.recall("我和安宁制作的礼盒尺寸分别是什么？").snippets


def test_explicit_project_stays_on_project_route(dual_memory: Memory) -> None:
    db = dual_memory
    project, _, _ = db.create_atom("我设计的森岸海报尺寸是横版。", entity_name="森岸", entity_type="Project")
    db.create_atom("我设计的另一张海报尺寸是竖版。", entity_name="User", entity_type="User")
    svc = MemoryService(db)
    result = svc.recall("我设计的森岸海报尺寸是什么？")
    assert [s.source_id for s in result.snippets] == [project.id]
