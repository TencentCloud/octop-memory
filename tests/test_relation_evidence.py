"""Project roles may supply a question's missing subject only through visible facts."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from octop_memory import Memory, MemoryService
from octop_memory.pipeline.recall import continuation, recall_for_prompt
from octop_memory.pipeline.recall.budget import estimate_tokens
from octop_memory.pipeline.recall.multi_source import gather_candidates
from octop_memory.pipeline.recall.rerank import RerankCandidate
from octop_memory.types import Entity

pytestmark = pytest.mark.usefixtures("deterministic_recall")

QUESTION = "Which file format does the field coordinator for Compass prefer for the route map?"
ASSIGNMENT = "The field coordinator for Compass is Morgan."
FORMAT = "Morgan prefers the route map in PDF."
ROUTINE = "山桐专项的现场联络人什么时候核对交接清单，在值班群里用什么代号？"


@pytest.fixture(params=["sqlite", "postgres"])
def projects(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Memory]:
    config = (
        {"db_path": str(tmp_path / "roles.sqlite")}
        if request.param == "sqlite"
        else {"dsn": request.getfixturevalue("postgres_dsn")}
    )
    with closing(Memory("roles_" + uuid4().hex, request.param, config)) as db:
        try:
            db.add_entity(Entity("project", "Project", "Compass", [], 0, datetime.now(UTC)))
            db.add_entity(Entity("person", "Person", "Morgan", [], 0, datetime.now(UTC)))
            db.add_entity(Entity("p", "Project", "山桐专项", [], 0, datetime.now(UTC)))
            db.add_entity(Entity("h", "Person", "许梨", [], 0, datetime.now(UTC)))
            yield db
        finally:
            if request.param == "postgres":
                from octop_memory.storage.backends.postgres import PostgresMemoryBackend

                assert isinstance(db.backend, PostgresMemoryBackend)
                db.backend.purge_namespace()


@pytest.mark.parametrize(
    ("owner", "assignment"),
    [("project", ASSIGNMENT), ("person", "Morgan is the field coordinator for Compass.")],
)
def test_role_lookup_keeps_the_project_and_existing_recall_limits(
    projects: Memory, owner: str, assignment: str
) -> None:
    link, _, _ = projects.create_atom(assignment, entity_id=owner)
    detail, _, _ = projects.create_atom(FORMAT, entity_id="person")
    projects.create_atom("Morgan enjoys route planning.", entity_id="person")
    service = MemoryService(projects)
    result = service.recall(QUESTION, thread_id="outing")
    assert [s.source_id for s in result.snippets] == [link.id, detail.id]
    assert all(s.layer == "atom" and s.text in result.rendered for s in result.snippets)
    assert [e.entity_id for e in projects.list_active_entities("outing")] == ["project"]
    banner, _, _ = projects.create_atom("Compass uses a green banner.", entity_id="project")
    projects.create_atom("Morgan uses a red banner.", entity_id="person")
    follow = service.recall("What is its banner color?", thread_id="outing")
    assert [s.source_id for s in follow.snippets] == [banner.id]

    for limited in (
        service.recall(QUESTION, limit=1),
        service.recall(QUESTION, per_entity_cap=1),
        service.recall(QUESTION, context_entity_ids=("project",)),
        service.recall(QUESTION, manual_context={"MEMORY.md": FORMAT}),
        service.recall(QUESTION, now=link.occurred_at),
        recall_for_prompt(projects, QUESTION, total_budget_tokens=2 * estimate_tokens(assignment)),
    ):
        assert [s.source_id for s in limited.snippets] == [link.id]
    projects.deprecate_atom(detail.id)
    assert [s.source_id for s in service.recall(QUESTION).snippets] == [link.id]


def test_requested_personal_field_requires_the_same_owner_and_property(projects: Memory) -> None:
    link, _, _ = projects.create_atom("Compass's field coordinator is Morgan.", entity_id="project")
    projects.create_atom("Morgan's colleague's badge color is brown.", entity_id="person")
    projects.create_atom("Morgan's badge number is fifty.", entity_id="person")
    badge, _, _ = projects.create_atom("Morgan's badge color is indigo.", entity_id="person")
    question = "What is the badge color of the field coordinator for Compass?"
    service = MemoryService(projects)
    assert [s.source_id for s in service.recall(question).snippets] == [link.id, badge.id]
    projects.create_atom("Morgan's badge color is green.", entity_id="person")
    assert [s.source_id for s in service.recall(question).snippets] == [link.id]


def test_the_person_who_must_perform_the_exact_action_for_this_project(projects: Memory) -> None:
    link, _, _ = projects.create_atom("Morgan arranges transport for Compass.", entity_id="person")
    detail, _, _ = projects.create_atom(FORMAT, entity_id="person")
    service = MemoryService(projects)
    direct = QUESTION.replace("field coordinator", "person who arranges transport")
    assert [s.source_id for s in service.recall(direct).snippets] == [link.id, detail.id]
    for other in ("arranges catering", "arranges cargo transport", "might arrange transport", "requested transport"):
        result = service.recall(direct.replace("arranges transport", other))
        assert detail.id not in {s.source_id for s in result.snippets}

    cn, _, _ = projects.create_atom("许梨负责山桐专项的场地布置。", entity_id="h")
    layout, _, _ = projects.create_atom("许梨要求交接清单使用PDF格式。", entity_id="h")
    ask = "负责山桐专项的场地布置的人要求交接清单用什么格式？"
    assert [s.source_id for s in service.recall(ask).snippets] == [cn.id, layout.id]
    other_task = service.recall(ask.replace("场地布置", "舞台布置"))
    assert layout.id not in {s.source_id for s in other_task.snippets}


def test_chinese_role_fills_distinct_fields_without_the_rest_of_the_profile(projects: Memory) -> None:
    link, _, _ = projects.create_atom("山桐专项的现场联络人是许梨。", entity_id="p")
    time, _, _ = projects.create_atom("许梨只在每周一核对交接清单。", entity_id="h")
    label, _, _ = projects.create_atom("许梨的值班群代号是「山泉」。", entity_id="h")
    projects.create_atom("许梨的同事每周五核对交接清单。", entity_id="h")
    projects.create_atom("许梨的值班群管理员是小禾。", entity_id="h")
    projects.create_atom("许梨之前在周二核对交接清单。", entity_id="h")
    service = MemoryService(projects)
    result = service.recall(ROUTINE, limit=3, per_entity_cap=2)
    assert result.snippets[0].source_id == link.id
    assert {s.source_id for s in result.snippets[1:]} == {time.id, label.id}
    assert len(service.recall(ROUTINE, limit=2).snippets) == 2
    assert [s.source_id for s in service.recall(ROUTINE.replace("联络人", "联络人的同事")).snippets] == [link.id]
    mixed = service.recall(ROUTINE.replace("在值班群里用什么代号", "小张的值班群代号是什么"))
    assert [s.source_id for s in mixed.snippets] == [link.id, time.id]


def test_an_unindexed_intervening_subject_cannot_inherit_the_original_holders_details(projects: Memory) -> None:
    link, _, _ = projects.create_atom("山桐专项的现场联络人是许梨。", entity_id="p")
    projects.create_atom("许梨只在每周一核对交接清单。", entity_id="h")
    projects.create_atom("许梨的值班群代号是「山泉」。", entity_id="h")
    projects.create_atom("许梨要求交接清单使用PDF格式。", entity_id="h")
    service = MemoryService(projects)
    for rest in (
        "的妹妹什么时候核对交接清单，在值班群里用什么代号",
        "让小彭什么时候核对交接清单",
        "在风铃项目什么时候核对交接清单",
        "在风铃项目的值班群代号是什么",
        "在值班群里小张用什么代号",
        "的妹妹要求交接清单用什么格式",
    ):
        result = service.recall(f"山桐专项的现场联络人{rest}？")
        assert {s.source_id for s in result.snippets} <= {link.id}


def test_chinese_assigned_item_and_format_must_match_the_requested_object(projects: Memory) -> None:
    link, _, _ = projects.create_atom("山桐专项的现场联络人是许梨。", entity_id="p")
    item, _, _ = projects.create_atom("许梨领取的库存登记册编号为 PA-123。", entity_id="h")
    layout, _, _ = projects.create_atom("许梨要求交接清单使用PDF格式。", entity_id="h")
    projects.create_atom("许梨领取的仓储登记册编号为 PA-321。", entity_id="h")
    projects.create_atom("许梨要求检查清单使用表格格式。", entity_id="h")
    service = MemoryService(projects)
    which = service.recall("山桐专项那位现场联络人领取的库存登记册是哪一号？")
    assert [s.source_id for s in which.snippets] == [link.id, item.id]
    layout_request = service.recall("山桐专项的现场联络人要求交接清单用什么格式？")
    assert [s.source_id for s in layout_request.snippets] == [link.id, layout.id]


def test_no_relation_probe_from_a_name_alone_or_an_indirect_assignment(projects: Memory) -> None:
    detail, _, _ = projects.create_atom(FORMAT, entity_id="person")
    service = MemoryService(projects)
    for text in (
        "Morgan met the field coordinator for Compass.",
        "The field coordinator for Compass might be Morgan.",
        "The field coordinator for Compass is not Morgan.",
        "The field coordinator for Compass is Morgan's colleague.",
        "The backup field coordinator for Compass is Morgan.",
        "The field coordinator for Compass is Morgan, now replaced by Pat.",
    ):
        link, _, _ = projects.create_atom(text, entity_id="project", verbatim_quote=ASSIGNMENT)
        stages: dict[str, float] = {}
        result = service.recall(QUESTION, stage_timings_ms=stages)
        assert detail.id not in {s.source_id for s in result.snippets}
        assert "continuation" not in stages
        projects.deprecate_atom(link.id)


def test_competing_assignments_and_namesakes_are_not_tiebroken_by_context(projects: Memory) -> None:
    projects.create_atom(ASSIGNMENT, entity_id="project")
    detail, _, _ = projects.create_atom(FORMAT, entity_id="person")
    projects.add_entity(Entity("another", "Person", "Cameron", [], 0, datetime.now(UTC)))
    second, _, _ = projects.create_atom(ASSIGNMENT.replace("Morgan", "Cameron"), entity_id="project")
    service = MemoryService(projects)
    assert detail.id not in {s.source_id for s in service.recall(QUESTION, context_entity_ids=("person",)).snippets}
    projects.deprecate_atom(second.id)
    projects.add_entity(Entity("namesake", "Person", "Morgan", [], 0, datetime.now(UTC)))
    assert detail.id not in {s.source_id for s in service.recall(QUESTION, context_entity_ids=("person",)).snippets}


def test_project_identifier_does_not_also_identify_an_implicit_person(projects: Memory) -> None:
    projects.add_entity(Entity("coded", "Project", "Harbor-405", [], 0, datetime.now(UTC)))
    link, _, _ = projects.create_atom(ASSIGNMENT.replace("Compass", "Harbor-405"), entity_id="coded")
    projects.create_atom(FORMAT, entity_id="person")
    stages: dict[str, float] = {}
    result = MemoryService(projects).recall(QUESTION.replace("Compass", "Harbor-405"), stage_timings_ms=stages)
    assert [s.source_id for s in result.snippets] == [link.id]
    assert "continuation" not in stages


def test_unindexed_other_project_or_person_and_indirect_preferences_stay_out(projects: Memory) -> None:
    link, _, _ = projects.create_atom(ASSIGNMENT, entity_id="project")
    service = MemoryService(projects)
    for text in (
        "Morgan prefers the route map in PDF for Voyager.",
        "Morgan prefers the cargo route map in PDF.",
        "Morgan's colleague wants the route map in PDF.",
        "Morgan remembered Dana prefers the route map in PDF.",
        "Morgan asked Dana if the route map should be in PDF.",
        "Morgan wanted the route map in PDF last year.",
        "Morgan does not want a route map in PDF.",
        "Morgan wants the route map in PDF, contact visitor@example.test.",
    ):
        projects.create_atom(text, entity_id="person", verbatim_quote=FORMAT)
        assert [s.source_id for s in service.recall(QUESTION).snippets] == [link.id]


@pytest.mark.parametrize("phase", ["role", "detail"])
def test_withdrawal_during_either_probe_does_not_leak_the_link_or_detail(
    projects: Memory, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    link, _, _ = projects.create_atom(ASSIGNMENT, entity_id="project")
    projects.create_atom(FORMAT, entity_id="person")

    def withdraw(*args: Any, **kwargs: Any) -> list[RerankCandidate]:
        if kwargs["entity_anchor_ids"] == (("project",) if phase == "role" else ("person",)):
            projects.deprecate_atom(link.id)
        return gather_candidates(*args, **kwargs)

    monkeypatch.setattr(continuation, "gather_candidates", withdraw)
    assert not MemoryService(projects).recall(QUESTION).snippets


@pytest.mark.parametrize("deadline", [1, 2])
@pytest.mark.parametrize("expiry", ["atom_timeout", "probe_budget"])
def test_a_timed_out_role_or_detail_probe_only_preserves_the_live_initial_hit(
    projects: Memory, monkeypatch: pytest.MonkeyPatch, deadline: int, expiry: str
) -> None:
    link, _, _ = projects.create_atom(ASSIGNMENT, entity_id="project")
    projects.create_atom(FORMAT, entity_id="person")
    probes = []

    def late(*args: Any, **kwargs: Any) -> list[RerankCandidate]:
        probes.append(kwargs["entity_anchor_ids"])
        assert kwargs["sources"] == ("atom",)
        timer = kwargs["sw"]
        assert 0 < timer.total_budget_ms <= 15
        hits = gather_candidates(*args, **kwargs)
        if len(probes) == deadline:
            if expiry == "atom_timeout":
                timer.split("atom_timeout")
            else:
                timer.total_budget_ms = 0
        return hits

    monkeypatch.setattr(continuation, "gather_candidates", late)
    stages: dict[str, float] = {}
    result = MemoryService(projects).recall(QUESTION, stage_timings_ms=stages)
    assert "continuation_timeout" in stages
    assert probes == [("project",), ("person",)][:deadline]
    assert [s.source_id for s in result.snippets] == [link.id]
