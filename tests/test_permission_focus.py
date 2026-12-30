"""Direct permission recall keeps evidence about the requested operation."""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from octop_memory import Memory, MemoryService
from octop_memory.pipeline.promotion.comparison import different_objects
from octop_memory.pipeline.recall.permissions import permission_ids
from octop_memory.storage.vector import EmbeddingProvider, VectorIndex
from octop_memory.types import Candidate


@pytest.mark.parametrize(
    ("topic", "question", "reverse", "overview", "combined", "denial", "condition", "other"),
    [
        (
            "图书馆",
            "图书馆的助理可以导出名单吗？",
            "图书馆的助理能否登记访客证？",
            "图书馆的助理有哪些权限？",
            "图书馆的助理可以登记访客证和导出名单吗？",
            "图书馆的助理不可以导出名单。",
            "图书馆的助理经审批可以导出名单。",
            "图书馆的助理可以登记访客证。",
        ),
        (
            "Events",
            "Can the stewards issue refunds?",
            "Can the stewards scan entry cards?",
            "What can the stewards do?",
            "Can the stewards scan entry cards and issue refunds?",
            "The stewards cannot issue refunds.",
            "The stewards can issue refunds with approval.",
            "The stewards can scan entry cards.",
        ),
    ],
)
def test_direct_question_focuses_only_prompt_recall(
    dual_memory: Memory,
    topic: str,
    question: str,
    reverse: str,
    overview: str,
    combined: str,
    denial: str,
    condition: str,
    other: str,
) -> None:
    service = MemoryService(dual_memory)
    distractor = service.save(other, topic=topic)
    service.save(denial, topic=topic)
    assert [s.text for s in service.recall(question).snippets] == [denial]
    assert [s.text for s in service.recall(reverse).snippets] == [other]
    service.save(condition, topic=topic)
    assert {s.text for s in service.recall(question).snippets} == {denial, condition}
    for query in (overview, combined):
        assert {s.text for s in service.recall(query).snippets} == {denial, condition, other}
    assert {h["snippet"] for h in service.search(question, corpus="memory")["hits"]} == {denial, condition, other}

    provider, index = Mock(spec=EmbeddingProvider), Mock(spec=VectorIndex)
    provider.embed.return_value = [1.0]
    index.search.return_value = [distractor.atom_id]
    dual_memory._embedding_provider, dual_memory._vector_index = provider, index
    assert {s.text for s in service.recall(question).snippets} == {denial, condition}
    index.search.assert_called_once()


def test_permission_filter_needs_explicit_evidence_and_one_owner(dual_memory: Memory) -> None:
    query = "审校员是否可以修改标题？"
    denial, *_ = dual_memory.create_atom("审校员不得修改标题。", entity_name="Journal", entity_type="Project")
    other, *_ = dual_memory.create_atom("审校员可以查看目录。", entity_name="Journal", entity_type="Project")
    hidden = replace(denial, assertion="审校员职责更新。", search_terms=[query], verbatim_quote=denial.assertion)
    assert permission_ids(query, [hidden, other]) == {denial.id, other.id}
    assert permission_ids(query, [denial, other]) == {denial.id}
    assert permission_ids("审校员可以查看目录吗？", [denial, other]) == {other.id}
    conditioned = replace(other, assertion="审校员可以先查看目录。")
    assert permission_ids(query, [denial, conditioned]) == {denial.id, conditioned.id}
    general = replace(denial, assertion="审校员不能执行其他操作。")
    assert permission_ids("审校员可以查看目录吗？", [general, other]) == {general.id, other.id}
    rival = replace(denial, entity_id="another-owner", id="rival")
    assert permission_ids(query, [rival, other]) == {rival.id, other.id}
    assert permission_ids(query, [rival, denial, other]) == {rival.id, denial.id, other.id}


def test_keep_opposing_rules_and_related_or_qualified_actions(dual_memory: Memory) -> None:
    facts = [
        "The tutors may grade essays.",
        "The tutors may not grade essays.",
        "The tutors can grade exams.",
        "The tutors can review essays.",
        "The tutors can schedule meetings with approval.",
        "The tutors can print and send mail.",
        "The tutors cannot do anything else.",
        "The trainers can take attendance.",
        "The tutors can take attendance.",
    ]
    atoms = [dual_memory.create_atom(text, entity_name="Classes", entity_type="Project")[0] for text in facts]
    assert permission_ids("May the tutors grade essays?", atoms) == {a.id for a in atoms[:-1]}
    assert permission_ids("May the tutors grade essays?", [atoms[0], atoms[-1]]) == {atoms[0].id}
    assert permission_ids("May the tutors assess essays?", atoms) == {a.id for a in atoms}


def test_grantee_and_object_do_not_hide_general_prohibitions(dual_memory: Memory) -> None:
    service = MemoryService(dual_memory)
    grant, denial, general = "档案室仅准助理代取印章。", "档案室不准助理代取钥匙。", "档案室不准助理代取任何物件。"
    for text in (grant, denial, general):
        service.save(text, topic="档案室")
    assert {s.text for s in service.recall("档案室助理可以代取印章吗？").snippets} == {grant, general}
    assert {s.text for s in service.recall("档案室的助理能否代取钥匙？").snippets} == {denial, general}
    for question in ("档案室助理有哪些权限？", "档案室助理可以代取钥匙和印章吗？"):
        assert {s.text for s in service.recall(question).snippets} == {grant, denial, general}


def test_only_independent_objects_under_one_explicit_authority(dual_memory: Memory) -> None:
    query = "学会理事可以代签合同吗？"
    rules = [
        "学会允许理事代签合同。",
        "学会禁止理事代签合同。",
        "学会不准理事代签。",
        "学会不准理事代签所有文件。",
        "学会不准理事代签合同附件。",
        "学会不准秘书代签收条。",
        "学会不能授予权限。",
        "学会不准理事代签收条。",
    ]
    atoms = [dual_memory.create_atom(text, entity_name="学会", entity_type="Project")[0] for text in rules]
    assert permission_ids(query, atoms) == {a.id for a in atoms[:-1]}
    assert permission_ids(query, atoms[2:]) == {a.id for a in atoms[2:]}
    other = replace(atoms[-1], entity_id="different-authority")
    assert permission_ids(query, [atoms[0], other]) == {atoms[0].id, other.id}


def test_seasonal_times_coexist_but_same_season_conflicts(dual_memory: Memory) -> None:
    def submit(text: str) -> str:
        event = dual_memory.add_raw(text, event_type="user_message", host="chat", user="owner")
        draft = Candidate(
            id=uuid4().hex,
            raw_event_ids=[event.id],
            quote_event_id=event.id,
            verbatim_quote=text,
            assertion=text,
            candidate_type="Fact",
            status="pending",
            title=text,
            subject_name="游泳馆",
            subject_entity_type="Project",
            target_entity_id=None,
            importance="medium",
            confidence="high",
            recommended_action="promote",
            promotion_reason="",
            extractor_version="v2.8",
            created_at=event.timestamp,
        )
        dual_memory.add_candidate(draft)
        return dual_memory.promote_candidates([draft]).decisions[0].outcome.kind

    spring, autumn = "游泳馆春季每日营业到八点。", "游泳馆秋季每日营业到六点。"
    service = MemoryService(dual_memory)
    assert submit(spring) == "promote"
    assert not service.recall("游泳馆秋季每日营业到几点？").snippets
    assert submit(autumn) == "promote"
    assert submit("游泳馆秋季每日营业到十点。") == "conflict"
    assert {a.assertion for a in dual_memory.list_atoms()} == {spring, autumn}
    assert [s.text for s in service.recall("游泳馆春季每日营业到几点？").snippets] == [spring]
    assert [s.text for s in service.recall("游泳馆秋季每日营业到几点？").snippets] == [autumn]
    assert {s.text for s in service.recall("游泳馆春季和秋季每日营业到几点？").snippets} == {spring, autumn}


def test_seasonal_disambiguation_requires_independent_matching_quotes(dual_memory: Memory) -> None:
    before = dual_memory.create_atom("泳池春季开始入场时间为16:00。", entity_name="泳池", entity_type="Project")[0]
    after = dual_memory.create_atom("泳池秋季开始入场时间为17:00。", entity_name="泳池", entity_type="Project")[0]
    assert different_objects(after, before)
    assert not different_objects(replace(after, verbatim_quote=before.verbatim_quote), before)
    assert not different_objects(after, replace(before, verbatim_quote="泳池每天16:00开放。"))
    for text in (
        "泳池春天开始入场时间为17:00。",
        "泳池春秋季开始入场时间为17:00。",
        "泳池开始入场时间为17:00。",
        "泳池秋季结束入场时间为17:00。",
        "泳池秋季开始入场时间改为17:00。",
        "浴池秋季开始入场时间为17:00。",
    ):
        assert not different_objects(replace(after, assertion=text, verbatim_quote=text), before)
