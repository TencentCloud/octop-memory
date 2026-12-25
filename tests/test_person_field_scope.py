"""Contact values must belong to the resolved person, independent of the account role."""

from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from octop_memory import Memory, MemoryService
from octop_memory.pipeline.recall import multi_source
from octop_memory.types import Alias, Entity, EntityType


@pytest.fixture(params=["sqlite", "postgres"])
def memory(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Memory]:
    config = (
        {"db_path": str(tmp_path / "persons.sqlite")}
        if request.param == "sqlite"
        else {"dsn": request.getfixturevalue("postgres_dsn")}
    )
    monkeypatch.setattr(multi_source, "with_deadline", lambda search, **_: search())
    with closing(Memory("people_" + uuid4().hex, request.param, config)) as store:
        try:
            yield store
        finally:
            if request.param == "postgres":
                store.backend.purge_namespace()


@pytest.mark.parametrize(("role", "other_role"), [("User", "Person"), ("Person", "User"), ("Person", "Person")])
def test_contact_in_another_persons_clause(memory: Memory, role: EntityType, other_role: EntityType) -> None:
    service = MemoryService(memory)
    _, owner, _ = memory.create_atom(
        "张三和李四是朋友。李四的手机号码是 13800001111。", entity_name="张三", entity_type=role
    )
    memory.create_atom("李四爱吃苹果。", entity_name="李四", entity_type=other_role)
    assert not service.recall("张三的手机号码是多少？").snippets
    assert not service.recall("张三的手机号码呢？").snippets
    good, _, _ = memory.create_atom("李四和张三是朋友。张三的手机号码是 13800002222。", entity_id=owner.id)
    assert [hit.source_id for hit in service.recall("张三的手机号码是多少？").snippets] == [good.id]


def test_unlabelled_and_mixed_contact_values_cannot_borrow_the_owner(memory: Memory) -> None:
    service = MemoryService(memory)
    memory.create_atom("李四爱吃苹果。", entity_name="李四", entity_type="Person")
    _, owner, _ = memory.create_atom("李四，电话是 13800001111。", entity_name="张三", entity_type="User")
    memory.create_atom("张三的电话是 13800002222。李四的邮箱是 other@example.test。", entity_id=owner.id)
    memory.create_atom("李四，电话是 13800001111，张三的电话是 13800002222。", entity_id=owner.id)
    assert not service.recall("张三的电话呢？").snippets
    own, _, _ = memory.create_atom("联系电话是 13800003333。", entity_id=owner.id)
    assert [hit.source_id for hit in service.recall("张三的电话呢？").snippets] == [own.id]


@pytest.mark.parametrize("vector_only", [False, True])
def test_trusted_name_is_resolved_only_for_its_own_contact(
    memory: Memory, monkeypatch: pytest.MonkeyPatch, vector_only: bool
) -> None:
    service = MemoryService(memory)
    for key in ("a", "b"):
        memory.add_entity(Entity(key, "Person", "张三", [], 0, datetime.now(UTC)))
    memory.create_atom("李四喜欢旅行。", entity_name="李四", entity_type="User")
    first, _, _ = memory.create_atom("张三的邮箱是 first@example.test。", entity_id="a")
    second, _, _ = memory.create_atom("张三的邮箱是 second@example.test。", entity_id="b")
    wrong, _, _ = memory.create_atom("张三记录了李四的邮箱是 other@example.test。", entity_id="a")
    if vector_only:
        # Exercise semantic admission without any lexical votes or an external encoder.
        monkeypatch.setattr(multi_source, "_gather_atoms", lambda *args, **kwargs: [])
        monkeypatch.setattr(multi_source, "vector_with_deadline", lambda search, **_: search())
        monkeypatch.setattr(memory, "_embedding_provider", SimpleNamespace(embed=lambda text: [1.0]))
        index = SimpleNamespace(search=lambda embedding, limit: [wrong.id, first.id, second.id])
        monkeypatch.setattr(memory, "_vector_index", index)

    def hits(*ids: str) -> list[str]:
        result = service.recall("张三的邮箱是什么？", context_entity_ids=ids)
        return [hit.source_id for hit in result.snippets]

    assert hits() == []
    assert hits("a", "b") == []
    assert hits("a") == [first.id]
    assert hits("b") == [second.id]


def test_same_name_across_roles_does_not_disambiguate_other_aliases(memory: Memory) -> None:
    service = MemoryService(memory)
    _, account, _ = memory.create_atom("张三的邮箱是 owner@example.test。", entity_name="张三", entity_type="User")
    correct, person, _ = memory.create_atom(
        "张三的邮箱是 friend@example.test。", entity_name="张三", entity_type="Person"
    )
    for entity in (account, person):
        memory.add_alias(Alias("小张", entity.id, entity.entity_type, "user", datetime.now(UTC)))
    memory.create_atom("小张的邮箱是 ambiguous@example.test。", entity_id=person.id)
    assert not service.recall("张三的邮箱呢？", thread_id="chat").snippets
    direct = service.recall("张三的邮箱呢？", thread_id="chat", context_entity_ids=(person.id,))
    assert [s.source_id for s in direct.snippets] == [correct.id]
    follow_up = service.recall("他的邮箱呢？", thread_id="chat")
    assert [s.source_id for s in follow_up.snippets] == [correct.id]
    assert not service.recall("他的邮箱呢？", thread_id="other").snippets
