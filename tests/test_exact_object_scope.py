"""Keep exact object references separate even after owner or topic routing."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest

from octop_memory import Memory, MemoryService
from octop_memory.pipeline.recall import recall_for_prompt
from octop_memory.pipeline.recall.cache import RecallCache
from octop_memory.pipeline.recall.scope import PromptScope, identifiers
from octop_memory.storage.vector import EmbeddingProvider, VectorIndex
from octop_memory.types import EntityType


@pytest.fixture(params=["sqlite", "postgres"])
def service(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[MemoryService]:
    config = (
        {"db_path": str(tmp_path / "scope.sqlite")}
        if request.param == "sqlite"
        else {"dsn": request.getfixturevalue("postgres_dsn")}
    )
    with closing(Memory("scope_" + uuid4().hex, request.param, config)) as db:
        try:
            yield MemoryService(db)
        finally:
            if request.param == "postgres":
                assert hasattr(db.backend, "purge_namespace")
                db.backend.purge_namespace()


def test_mixed_identifiers_keep_all_segments_and_boundaries() -> None:
    assert identifiers("订单RQ\uff0dKX09已发货，RQ-KX09B，RQ-KX09-4。") == {"rq-kx09", "rq-kx09b", "rq-kx09-4"}
    assert identifiers("v3.5.7-rc.4+build.21 vs 3.5.7") == {"3.5.7-rc.4+build.21", "3.5.7"}
    assert not identifiers("A 90-day return policy, two-factor login and check-in on 2026-12-16.")
    assert not identifiers("今天跑了 3.2 公里，约 30 分钟，预计 11:20 到达。")
    assert not identifiers("Recorded on 2026.12.16 at noon.")
    assert identifiers("版本 2026.12.16") == identifiers("v2026.12.16") == {"2026.12.16"}
    assert identifiers("Compare reservations KT-P and KT-Q.") == {"kt-p", "kt-q"}
    assert identifiers("订单号：FD-X，航班 GX-W。") == {"fd-x", "gx-w"}
    assert not identifiers("I need Wi-Fi, E-MAIL, USB-C and a COVID test.")
    assert not identifiers("The booking includes Wi-Fi, E-MAIL and a USB-C charger.")
    assert not identifiers("Flight Wi-Fi, ticket E-MAIL, flight en-us and order pre-paid.")


def test_only_requested_objects_are_visible_in_a_prompt(service: MemoryService) -> None:
    correct = service.save("Booking TN-WR08 is confirmed for Friday.", topic="Travel")
    other = service.save("Booking TN-1000 is confirmed for Monday.", topic="Travel")
    service.save("Booking TN-WR080 is confirmed for Tuesday.", topic="Travel")
    mixed = service.save("Bookings TN-WR08 and TN-1000 have a shared invoice.", topic="Travel")
    service.save("Bookings TN-WR08 and TN-Z20 share a shuttle.", topic="Travel")
    for query in ("Booking TN-WR08 status?", "查一下预订编号 TN-WR08 的行程。"):
        assert [s.source_id for s in service.recall(query).snippets] == [correct.atom_id]
    assert not service.recall("How do I change booking TN-WR09?").snippets
    assert [s.source_id for s in service.recall("Booking TN-1000 status?").snippets] == [other.atom_id]
    comparison = service.recall("Compare bookings TN-WR08 and TN-1000.")
    assert {s.source_id for s in comparison.snippets} == {correct.atom_id, other.atom_id, mixed.atom_id}


@pytest.mark.parametrize("binding", ["entity", "topic"])
def test_routing_cannot_hide_a_competing_object(service: MemoryService, binding: str) -> None:
    def save(text: str) -> str:
        if binding == "entity":
            return service.memory.create_atom(text, entity_name="TX-F92", entity_type="Project")[0].id
        saved = service.save(text, topic="TX-F92")
        assert saved.atom_id is not None
        return saved.atom_id

    explicit = save("Booking TX-F92 departs on Tuesday.")
    implicit = save("My booking departs at ten.")
    save("Booking TX-245 departs at six.")
    save("Booking TX-F92 and TX-F921 were cancelled.")
    query = "When does booking TX-F92 depart?"
    assert {s.source_id for s in service.recall(query).snippets} == {explicit, implicit}
    cache = RecallCache()
    first = recall_for_prompt(service.memory, query, thread_id="t", cache=cache)
    second = recall_for_prompt(service.memory, query, thread_id="t", cache=cache)
    for result in (first, second):
        assert {s.source_id for s in result.snippets} == {explicit, implicit}
    if binding == "entity":
        assert second is first
    else:
        assert cache.stats()["size"] == 0


def test_ticket_and_release_constraints_are_independent(service: MemoryService) -> None:
    good = service.save("Ticket OP-931 uses port 8088 on v2.7.1.", topic="Platform")
    service.save("Ticket OP-931 uses port 8088 on v2.7.1-rc.1.", topic="Platform")
    service.save("Ticket OP-932 uses port 8088 on v2.7.1.", topic="Platform")
    service.save("Ticket OP-931 uses port 8080 on v2.7.1.", topic="Platform")
    service.save("Another service uses port 8088 on v2.7.1.", topic="Platform")
    query = "Ticket OP-931 port 8088 version 2.7.1?"
    assert [s.source_id for s in service.recall(query).snippets] == [good.atom_id]
    assert not service.recall("Ticket OP-931 port 8088 version 2.7.10?").snippets
    assert service.recall("Which services use port 8088?").snippets


def test_addresses_and_dates_do_not_conflict_with_releases(service: MemoryService) -> None:
    good = service.save("Server 10.0.0.8 deployed v3.1.4 on 2026.10.18.", topic="Platform")
    service.save("Server 10.0.0.8 deployed v3.1.40 on 2026.10.19.", topic="Platform")
    service.save("Server 10.0.0.9 deployed v3.1.4 on 2026.10.20.", topic="Platform")
    assert [s.source_id for s in service.recall("Server 10.0.0.8 deployed v3.1.4?").snippets] == [good.atom_id]
    assert len(service.recall("Which servers deployed v3.1.4?").snippets) == 2


def test_a_routed_label_alone_does_not_bind_its_number(service: MemoryService) -> None:
    correct = service.save("The staging server uses port 8096.", topic="Port")
    service.save("The internal server uses port 8098.", topic="Port")
    service.save("The preview server uses no ports.", topic="Port")
    assert [s.source_id for s in service.recall("Which server uses port 8096?").snippets] == [correct.atom_id]
    assert not service.recall("Which server uses port 8097?").snippets


def test_comparison_can_include_both_routed_and_unrouted_ids(service: MemoryService) -> None:
    first = service.save("Booking TR-14 is paid.", topic="TR-14")
    second = service.save("Booking TR-F25 is pending.", topic="TR-14")
    service.save("Booking TR-33 is cancelled.", topic="TR-14")
    result = service.recall("Compare bookings TR-14 and TR-F25.")
    assert {s.source_id for s in result.snippets} == {first.atom_id, second.atom_id}


def test_letter_only_references_need_a_business_context(service: MemoryService) -> None:
    first = service.save("KT-P is confirmed.", topic="Travel")
    second = service.save("My reservation KT-Q was delayed.", topic="Travel")
    service.save("My return KT-R was rescheduled.", topic="Travel")
    service.save("My reservation KT-900 was delayed.", topic="Travel")
    service.save("My reservation KT-P replaced KT-R.", topic="Travel")
    for query in ("My flight KT-P was delayed?", "查询预订号 KT-P 是否延误。"):
        assert [s.source_id for s in service.recall(query).snippets] == [first.atom_id]
    result = service.recall("Compare my outbound KT-P and return KT-Q.")
    assert {s.source_id for s in result.snippets} == {first.atom_id, second.atom_id}
    assert not service.recall("Move my outbound KT-Z to the later flight.").snippets


def test_multiple_resolved_owners_cannot_admit_an_unrelated_object(service: MemoryService) -> None:
    def save(text: str, name: str) -> str:
        return service.memory.create_atom(text, entity_name=name, entity_type="Project")[0].id

    correct = save("My reservation HQ-401 is confirmed.", "HQ-401")
    implicit = save("My reservation is on a later flight.", "HQ-401")
    save("Move my outbound HQ-A to a later flight. My user ID is acct_42.", "HQ-A")
    save("Please move my reservation to a later flight. My user ID is acct_43.", "User")
    save("My user ID is acct_42. I prefer later flights.", "User")
    query = "Move my reservation HQ-401 to a later flight. My user ID is acct_42."
    assert {s.source_id for s in service.recall(query).snippets} == {correct, implicit}


def test_only_resolved_object_owners_can_supply_an_implicit_id() -> None:
    scope = PromptScope.parse(
        "Reservation TA-W, user ID 92.", "reservation   ,   id 92.", {"order": "ta-w", "u": "user"}
    )
    assert scope.permits("The reservation is confirmed.", scope_key="order")
    assert scope.permits("Reservation TA-W is confirmed.", scope_key="u")
    assert not scope.permits("The reservation is confirmed.", scope_key="u")
    assert not scope.permits("Reservation TA-Z is confirmed.", scope_key="order")


def test_an_account_code_does_not_turn_a_bound_order_into_a_comparison() -> None:
    scope = PromptScope.parse(
        "My booking WB-56, account ID AC-204.",
        "my booking      , account id ac-204.",
        {"order": "wb-56"},
    )
    assert scope.permits("The booking is confirmed.", scope_key="order")
    assert scope.permits("Booking WB-56 for account ID AC-204 is confirmed.", scope_key="order")
    assert not scope.permits("Booking WB-56 for account ID AC-205 is confirmed.", scope_key="order")
    assert not scope.permits("My account ID is AC-204.", scope_key="user")


@pytest.mark.parametrize(
    "query,conflict",
    [
        ("My order XX-98, user ID acct_100.", "Order XX-98, user ID acct_1000."),
        ("订单 XX-98，用户 ID 为 acct_100。", "订单 XX-98，用户ID为acct_101。"),
        ("My booking XX-98, customer ID 904.", "Booking XX-98, customer ID 905."),
    ],
)
def test_identified_customer_cannot_be_contradicted_by_an_order(query: str, conflict: str) -> None:
    scope = PromptScope.parse(query, query.lower())
    assert scope.permits("Order XX-98 is complete.")
    assert scope.permits(query)
    assert not scope.permits(conflict)


def test_unregistered_han_project_name_in_a_delivery_question(service: MemoryService) -> None:
    good = service.save("苍鹭项目的交付清单包含报价表和流程图。", topic="工作")
    other = service.save("青石项目的交付清单只包含报告。", topic="工作")
    service.save("月桂项目的交付清单包含说明书。", topic="工作")
    for query in ("苍鹭的交付清单有哪些？", "苍鹭这次到底要交付什么？"):
        assert [s.source_id for s in service.recall(query).snippets] == [good.atom_id]
    assert not service.recall("北桥的交付清单呢？").snippets
    assert not service.recall("请问北桥这次要交付什么？").snippets
    assert len(service.recall("这次的交付清单呢？").snippets) == 3
    for query in ("苍鹭和青石的交付清单呢？", "对比苍鹭项目与青石项目的交付清单。"):
        assert {s.source_id for s in service.recall(query).snippets} == {good.atom_id, other.atom_id}


@pytest.mark.parametrize(
    "query,correct,other",
    [
        ("Who runs backups for project Atlas?", "Atlas runs backups.", "Atlas-Demo runs backups."),
        ("苍鹭的交付清单呢？", "苍鹭项目的交付清单包含合同。", "白苍鹭项目的交付清单包含财报。"),
        ("苍鹭这次要交付什么？", "苍鹭项目的交付清单包含合同。", "苍鹭云项目的交付清单包含财报。"),
    ],
)
def test_project_name_is_not_a_fragment_of_another_name(
    service: MemoryService, query: str, correct: str, other: str
) -> None:
    good = service.save(correct, topic="Work")
    service.save(other, topic="Work")
    assert [s.source_id for s in service.recall(query).snippets] == [good.atom_id]


def test_one_character_projects_do_not_share_release_decisions(service: MemoryService) -> None:
    right = service.memory.create_atom(
        "东项目本次发布锁定编译器版本，避免变更依赖。", entity_name="东项目", entity_type="Project"
    )[0]
    service.memory.create_atom("这次发布锁定所有依赖。", entity_name="西团队", entity_type="Project")
    assert [s.source_id for s in service.recall("东项目这次发布能否变更依赖？").snippets] == [right.id]
    assert not service.recall("西项目这次发布能否变更依赖？").snippets
    assert not service.recall("西项目编译器报错，依赖版本怎么排查？").snippets


def test_one_character_project_is_an_exact_label_even_before_registration(service: MemoryService) -> None:
    east = service.save("东项目周报在周一发。", topic="工作")
    west = service.save("西项目周报在周二发。", topic="工作")
    service.save("北项目周报在周三发。", topic="工作")
    service.save("东团队周报在周四发。", topic="工作")
    service.save("远东项目周报在周五发。", topic="工作")
    for query in ("东项目的周报什么时候发？", "本周东项目周报哪天发？"):
        assert [s.source_id for s in service.recall(query).snippets] == [east.atom_id]
    for query in ("对比东项目和西项目的周报时间。", "东项目和西项目分别的周报时间？", "东和西项目的周报哪天发？"):
        assert {s.source_id for s in service.recall(query).snippets} == {east.atom_id, west.atom_id}
    assert service.recall("各项目周报什么时候发？").snippets


def test_a_project_topic_cannot_override_a_visible_competing_project(service: MemoryService) -> None:
    right = service.save("周报在周一发送。", topic="南项目")
    service.save("北项目周报周五发送。", topic="南项目")
    assert [s.source_id for s in service.recall("这周南项目周报哪天发送？").snippets] == [right.atom_id]


def test_comparison_of_long_and_short_names_keeps_both_labels() -> None:
    scope = PromptScope.parse("对比南项目与晴空项目的周报。", "对比南项目与晴空项目的周报。")
    assert scope.permits("晴空项目周报在周五发。")
    assert scope.permits("南项目周报在周四发。")
    assert not scope.permits("西南项目周报在周五发。")


@pytest.mark.parametrize(
    "query",
    [
        "我们这次要交付什么？",
        "我们这次的交付清单呢？",
        "本周的交付清单呢？",
        "目前的交付范围呢？",
        "项目的交付清单",
        "项目组的交付日期",
        "这个项目的发版日期",
        "上次这个项目的交付清单？",
        "本项目发布进展",
        "各项目的发版计划",
        "多项目发布情况的比较",
        "项目概览",
        "按项目汇总周报",
    ],
)
def test_generic_questions_do_not_invent_a_project(query: str) -> None:
    assert not PromptScope.parse(query, query).products


@pytest.mark.parametrize(
    "name,query,change,wrong_field",
    [
        (
            "样本盒",
            "现在样本盒应该存放在哪里？还可以用 G-41 吗？",
            "样本盒现已改放二层冷柜。",
            "样本盒现在改用绿色标签。",
        ),
        ("工牌", "目前工牌在哪里领取？还能沿用 G-41 吗？", "工牌改到西门领取。", "工牌寄存位置改到西门。"),
        (
            "证件",
            "现在证件在哪儿领取？ 还可以沿用 G-41 吗？",
            "证件领取点已改到 G-67。",
            "证件领取订单号改到 G-67。",
        ),
        ("图纸", "图纸现在如何交付？仍然可以用 G-41 吗？", "图纸现在改由专人配送。", "图纸交付日期改到星期六。"),
        (
            "Badges",
            "Where do I pick up badges now? Can I still use G-41?",
            "Badges pickup moved to the main entrance.",
            "Badges are now stored in the safe.",
        ),
        (
            "Drawings",
            "How are drawings delivered now? Is G-41 still valid?",
            "Drawings delivery switched to courier service.",
            "Drawings delivery moved to the east entrance.",
        ),
        (
            "Passes",
            "Where do I pick up passes now? Can I still use G-41?",
            "Passes pickup location moved to G-67.",
            "Passes pickup schedule moved to G-67.",
        ),
    ],
)
def test_current_transfer_and_old_reference_are_independent_questions(
    service: MemoryService, name: str, query: str, change: str, wrong_field: str
) -> None:
    def save(text: str, subject: str, kind: EntityType = "Fact") -> str:
        return service.memory.create_atom(text, entity_name=subject, entity_type=kind)[0].id

    correct = save(change, name)
    old = save("G-41 has been retired.", "G-41")
    save("G-41 has a green label.", "G-41")
    save("G-41 has a green label. Another rule has been retired.", "G-41")
    save("G-41 and G-42 are no longer valid.", "G-41")
    save("The old code has been retired.", "G-41")
    save("G-41 is no longer valid.", "Mira", "Person")
    save("G-41 is no longer valid.", name)
    save(wrong_field, name)
    save(change + " G-42", name)
    save(change, "Mira", "Person")
    save(change, "User", "Person")
    result = service.recall(query)
    assert {s.source_id for s in result.snippets} == {correct, old}
    # Return only distractors from the vector index. Neither side of the
    # independent query may use this route to bypass visible field checks.
    provider, index = Mock(spec=EmbeddingProvider), Mock(spec=VectorIndex)
    provider.embed.return_value = [1.0]
    index.search.return_value = [a.id for a in service.memory.list_atoms() if a.id not in {correct, old}]
    service.memory._embedding_provider, service.memory._vector_index = provider, index
    assert {s.source_id for s in service.recall(query).snippets} == {correct, old}
    index.search.assert_called_once()
    assert correct not in {s.source_id for s in service.recall("Is G-41 still valid?").snippets}


def test_current_question_still_requires_a_supported_change_for_its_own_subject(service: MemoryService) -> None:
    _, owner, _ = service.memory.create_atom("工牌改到西门领取。", entity_name="工牌", entity_type="Fact")
    _, other, _ = service.memory.create_atom("手册在东门。", entity_name="手册", entity_type="Fact")
    _, person, _ = service.memory.create_atom("周明在东门。", entity_name="周明", entity_type="Person")
    _, old, _ = service.memory.create_atom("旧站点已撤销。", entity_name="Z-33", entity_type="Project")

    def parse(question: str, who: str = "工牌", key: str = owner.id) -> PromptScope:
        return PromptScope.parse(
            question, question.replace("Z-33", " "), {key: who, old.id: "z-33"}, get_entity=service.memory.get_entity
        )

    query = "现在工牌在哪里领取？还能沿用 Z-33 吗？"
    scope = parse(query)
    assert scope.permits("工牌改到西门领取。", scope_key=owner.id)
    assert scope.permits("工牌领取位置已改至 Z-82。", scope_key=owner.id)
    assert scope.permits("目前工牌的领取点已改到 Z-82。", scope_key=owner.id)
    assert not scope.permits("工牌领取位置已改至 Z-82。", scope_key=other.id)
    assert not scope.permits("工牌领取位置已改至 Z-82。", scope_key=old.id)
    for status in ("Z-33 取件点已撤销。", "Z-33 仍然有效。", "Z-33 不再使用。", "Z-33 remains valid."):
        assert scope.permits(status, scope_key=old.id)
        assert not scope.permits(status, scope_key=person.id)
        assert not scope.permits(status, scope_key=owner.id)
    for unrelated in ("旧规则已撤掉。", "Z-33 标牌有划痕。", "Z-33 还有效吗？", "Z-33 计划停用。"):
        assert not scope.permits(unrelated, scope_key=old.id)
    for unsupported in (
        "工牌领取时间改到周三。",
        "工牌领取点计划改到西门。",
        "工牌领取点不要改到西门。",
        "工牌以前改到西门领取。",
        "工牌改到西门领取，站点是 Z-39。",
        "工牌领取地点已改到 Z-33。",
        "工牌领取地点已改到 BX-82。",
        "工牌附件领取地点已改到 Z-82。",
        "访客工牌领取地点已改到 Z-82。",
        "工牌领取地点已改到 Z-82，另外一个点是 Z-99。",
        "工牌领取地点将改到 Z-82。",
        "工牌领取地点改到 Z-82，用户 ID 是 cust_892。",
        "工牌领取地点已改到东门，另附发票 Z-82。",
        "工牌已领取，手册领取地点已改至 Z-82。",
        "工牌改到西门领取，用户 ID 是 cust_892。",
        "工牌还在印制，手册改到西门领取。",
        "工牌在西门领取。",
    ):
        assert not scope.permits(unsupported, scope_key=owner.id)
    assert not scope.permits("工牌改到西门领取。", scope_key=other.id)
    assert not scope.permits("工牌改到西门领取。", scope_key=person.id)
    assert not parse(query.replace("工牌", "周明"), "周明", person.id).current_transfer
    assert not parse(query.replace("现在", "")).current_transfer
    assert not parse(query.replace("？还能", "还是")).current_transfer
    assert not parse(query.replace("还能沿用", "谁负责")).current_transfer
    assert not parse(query.replace("Z-33", "Z-33 或 Z-39")).current_transfer
