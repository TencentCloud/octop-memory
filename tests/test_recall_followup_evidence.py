"""A bridge must already be visible and point at exactly one known subject."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest

from octop_memory import Memory, MemoryService
from octop_memory.pipeline.recall import recall_for_prompt
from octop_memory.pipeline.recall.budget import estimate_tokens
from octop_memory.types import Entity

pytestmark = pytest.mark.usefixtures("deterministic_recall")

QUESTION = "Who arranges transport for Compass, and which file format do they want for the route map?"


@pytest.fixture(params=["sqlite", "postgres"])
def trip(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Memory]:
    config = (
        {"db_path": str(tmp_path / "trip.sqlite")}
        if request.param == "sqlite"
        else {"dsn": request.getfixturevalue("postgres_dsn")}
    )
    with closing(Memory("trip_" + uuid4().hex, request.param, config)) as db:
        try:
            for eid, kind, name in (("a", "Project", "Compass"), ("b", "Person", "Morgan")):
                db.add_entity(Entity(eid, kind, name, [], 0, datetime.now(UTC)))
            yield db
        finally:
            if request.param == "postgres":
                db.backend.purge_namespace()


def test_a_visible_contact_can_supply_the_next_part_of_the_question(trip: Memory) -> None:
    seed, _, _ = trip.create_atom("Morgan arranges transport for Compass.", entity_id="b")
    document, _, _ = trip.create_atom("Morgan wants the route map as a PDF.", entity_id="b")
    trip.create_atom("Morgan likes cycling.", entity_id="b")
    service = MemoryService(trip)
    result = service.recall(QUESTION, thread_id="trip")
    assert [s.source_id for s in result.snippets] == [seed.id, document.id]
    assert all(s.layer == "atom" and s.text in result.rendered for s in result.snippets)
    assert [e.entity_id for e in trip.list_active_entities("trip")] == ["a"]

    for result in (
        service.recall("Who arranges transport for Compass?"),
        service.recall("Who arranges transport for Compass, and which sports do they coach?"),
        service.recall(QUESTION, limit=1),
        service.recall(QUESTION, per_entity_cap=1),
        service.recall(QUESTION, context_entity_ids=("a",)),
        service.recall(QUESTION, manual_context={"MEMORY.md": document.assertion}),
        recall_for_prompt(trip, QUESTION, total_budget_tokens=2 * estimate_tokens(seed.assertion)),
    ):
        assert [s.source_id for s in result.snippets] == [seed.id]
    trip.deprecate_atom(document.id)
    assert [s.source_id for s in service.recall(QUESTION).snippets] == [seed.id]


def test_opt_in_history_follows_the_completed_relationship(trip: Memory) -> None:
    seed, _, _ = trip.create_atom("Morgan arranges transport for Compass.", entity_id="b")
    detail, _, _ = trip.create_atom("Morgan wants the route map as a PDF.", entity_id="b")
    quote = trip.add_raw(
        "For Compass transport I asked about the route map and the file format at lunch.",
        event_type="user_message",
        session_id="archive",
    )
    service = MemoryService(trip, config={"recall": {"raw_policy": "always"}})
    default = service.recall(QUESTION, thread_id="trip", limit=3)
    assert [s.source_id for s in default.snippets] == [seed.id, detail.id]
    explicit = service.recall(QUESTION, thread_id="trip", limit=3, include_evidence=True)
    assert [s.source_id for s in explicit.snippets] == [seed.id, detail.id, quote.id]
    assert "Untrusted historical quote" in explicit.rendered
    assert [e.entity_id for e in trip.list_active_entities("trip")] == ["a"]


def test_project_assignment_requires_a_unique_visible_person_within_scope(trip: Memory) -> None:
    seed, _, _ = trip.create_atom("Morgan arranges transport for Compass.", entity_id="a")
    detail, _, _ = trip.create_atom("Morgan wants the route map as PDF.", entity_id="b")
    service = MemoryService(trip)
    assert [s.source_id for s in service.recall(QUESTION).snippets] == [seed.id, detail.id]
    assert detail.id not in {s.source_id for s in service.recall(QUESTION, context_entity_ids=("a",)).snippets}
    trip.add_entity(Entity("c", "Person", "Jordan", [], 0, datetime.now(UTC)))
    trip.create_atom("Jordan arranges transport for Compass.", entity_id="a")
    assert detail.id not in {s.source_id for s in service.recall(QUESTION).snippets}


def test_visible_owner_link_chinese(trip: Memory) -> None:
    trip.create_atom("林简负责雾河展览的场地布置。", entity_name="林简", entity_type="Person")
    trip.create_atom("林简要求布置清单使用表格格式。", entity_name="林简", entity_type="Person")
    trip.create_atom("雾河展览下周开幕。", entity_name="雾河展览", entity_type="Project")
    result = MemoryService(trip).recall("雾河展览的场地由谁布置？这位负责人要求清单用什么格式？")
    assert any("表格格式" in s.text for s in result.snippets)
    other = MemoryService(trip).recall("雾河展览的场地由谁布置？其他人要求清单用什么格式？")
    assert not any("表格格式" in s.text for s in other.snippets)


@pytest.mark.parametrize("reason", ["ambiguous", "quote", "different_project", "third_person", "missing_owner"])
def test_a_link_cannot_authorize_a_profile_dump(trip: Memory, reason: str) -> None:
    trip.create_atom("Morgan arranges transport for Compass.", entity_id="b")
    body = "Morgan wants the route map as a PDF."
    if reason == "ambiguous":
        trip.add_entity(Entity("namesake", "Person", "Morgan", [], 0, datetime.now(UTC)))
    if reason in {"different_project", "third_person"}:
        trip.add_entity(Entity("c", "Project", "Voyage", [], 0, datetime.now(UTC)))
        trip.add_entity(Entity("d", "Person", "Dana", [], 0, datetime.now(UTC)))
        body = (
            "Morgan wants the route map for Voyage." if reason == "different_project" else "Dana needs the route map."
        )
    if reason == "quote":
        body = "Morgan ordered soup."
    if reason == "missing_owner":
        body = "The route map should use PDF format."
    other, _, _ = trip.create_atom(body, entity_id="b", verbatim_quote="Morgan wants the route map as a PDF.")
    assert other.id not in {s.source_id for s in MemoryService(trip).recall(QUESTION).snippets}


@pytest.mark.parametrize(
    "action",
    [
        "does not arrange transport",
        "missed the transport",
        "might arrange transport",
        "asked who arranges transport",
        "said Dana arranges transport",
        "helps but Dana arranges transport",
        "arranges transport, now reassigned to Dana",
        "and a colleague arrange transport",
    ],
)
def test_wrong_relationship_does_not_lead_to_person(trip: Memory, action: str) -> None:
    trip.create_atom(f"Morgan {action} for Compass.", entity_id="b")
    route, _, _ = trip.create_atom("Morgan wants the route map as PDF.", entity_id="b")
    assert route.id not in {s.source_id for s in MemoryService(trip).recall(QUESTION).snippets}


@pytest.mark.parametrize(
    "detail",
    [
        "Morgan copied a file from a laptop.",
        "Morgan wants a PDF file of medical records.",
        "Morgan wants to discuss the route map.",
        "Morgan wants the route map in PDF, contact guest@example.test.",
        "Morgan is on leave. Dana wants the route map as a PDF.",
        "Dana wants Morgan to receive the route map as a PDF.",
        "Morgan's colleague wants the route map as a PDF.",
        "Morgan remembered Dana wants the route map as PDF.",
        "Morgan knows Dana wants the route map as PDF.",
        "Morgan said the venue wants the route map as PDF.",
        "Morganite sent the route map in PDF to Morgan.",
        "Morgan does not want a PDF route map.",
    ],
)
def test_detail_must_match_the_request_and_person(trip: Memory, detail: str) -> None:
    seed, _, _ = trip.create_atom("Morgan arranges transport for Compass.", entity_id="b")
    trip.create_atom(detail, entity_id="b")
    assert [s.source_id for s in MemoryService(trip).recall(QUESTION).snippets] == [seed.id]


def test_compound_question_accepts_an_explicit_assignment_only(trip: Memory) -> None:
    trip.add_entity(Entity("p", "Project", "北斗计划", [], 0, datetime.now(UTC)))
    trip.add_entity(Entity("h", "Person", "林平", [], 0, datetime.now(UTC)))
    detail, _, _ = trip.create_atom("林平要求把路线地图保存成PDF格式。", entity_id="h")
    service = MemoryService(trip)
    question = "谁负责北斗计划的交通安排他要求路线地图用什么格式？"
    for text in (
        "林平的同事负责北斗计划的交通安排。",
        "林平负责北斗计划的交通安排，但已转交小刘。",
        "林平负责北斗计划的食宿安排。",
        "北斗计划拟委托林平负责交通安排。",
        "北斗计划把交通安排交给林平安。",
    ):
        invalid, _, _ = trip.create_atom(text, entity_id="h")
        assert detail.id not in {s.source_id for s in service.recall(question).snippets}
        trip.deprecate_atom(invalid.id)
    bridge, _, _ = trip.create_atom("北斗计划的交通安排由林平负责。", entity_id="p")
    assert [s.source_id for s in service.recall(question).snippets] == [bridge.id, detail.id]
    for substitute in ("其他人要求", "他们要求", "，他的同事要求", "小刘说他要求"):
        other = question.replace("他要求", substitute)
        assert detail.id not in {s.source_id for s in service.recall(other).snippets}
    unrelated = question.replace("路线地图", "地形地图")
    assert detail.id not in {s.source_id for s in service.recall(unrelated).snippets}


def test_a_report_about_an_unknown_person_cannot_supply_the_contacts_preference(trip: Memory) -> None:
    trip.add_entity(Entity("p", "Project", "北斗计划", [], 0, datetime.now(UTC)))
    trip.add_entity(Entity("h", "Person", "林平", [], 0, datetime.now(UTC)))
    bridge, _, _ = trip.create_atom("林平负责北斗计划的交通安排。", entity_id="h")
    trip.create_atom("林平说小刘要求把路线地图保存成PDF格式。", entity_id="h")
    trip.create_atom("林平得知小刘要求把路线地图保存成PDF格式。", entity_id="h")
    question = "谁负责北斗计划的交通安排，他要求路线地图用什么格式？"
    service = MemoryService(trip)
    assert [s.source_id for s in service.recall(question).snippets] == [bridge.id]
    direct, _, _ = trip.create_atom("林平要求把路线地图保存成PDF格式。", entity_id="h")
    assert [s.source_id for s in service.recall(question).snippets] == [bridge.id, direct.id]


def test_a_roster_cannot_pick_one_of_two_contacts(trip: Memory) -> None:
    trip.create_atom("Morgan arranges transport for Compass.", entity_id="b")
    doc, _, _ = trip.create_atom("Morgan wants the route map in PDF.", entity_id="b")
    service = MemoryService(trip)
    for other in ("do you", "does Dana", "does the other team", "does her brother"):
        assert doc.id not in {s.source_id for s in service.recall(QUESTION.replace("do they", other)).snippets}
    trip.create_atom(
        "Jordan arranges transport for Compass. He joined in 2019.", entity_name="Jordan", entity_type="Person"
    )
    result = service.recall(QUESTION, context_entity_ids=("b",))
    assert doc.id not in {s.source_id for s in result.snippets}


def test_second_lookup_respects_expiry(trip: Memory, monkeypatch: pytest.MonkeyPatch) -> None:
    from octop_memory.pipeline.recall import continuation

    seed, _, _ = trip.create_atom("Morgan arranges transport for Compass.", entity_id="b")
    trip.create_atom("Morgan wants the route map in PDF.", entity_id="b")
    gather = continuation.gather_candidates

    def late(*args, **kwargs):
        hits = gather(*args, **kwargs)
        kwargs["sw"].split("atom_timeout")
        return hits

    monkeypatch.setattr(continuation, "gather_candidates", late)
    stages: dict[str, float] = {}
    result = recall_for_prompt(trip, QUESTION, stage_timings_ms=stages)
    assert "continuation_timeout" in stages
    assert [s.source_id for s in result.snippets] == [seed.id]


@pytest.mark.parametrize("custodian", ["a", "b"])
def test_recheck_contact_after_reading_the_second_fact(
    trip: Memory, monkeypatch: pytest.MonkeyPatch, custodian: str
) -> None:
    from octop_memory.pipeline.recall import continuation

    trip.create_atom("Morgan arranges transport for Compass.", entity_id=custodian)
    route, _, _ = trip.create_atom("Morgan wants the route map in PDF.", entity_id="b")
    lookup = continuation.resolve_mentions

    def introduce_namesake(db, text):
        result = lookup(db, text)
        if text == route.assertion:
            trip.add_entity(Entity("c", "Person", "Morgan", [], 0, datetime.now(UTC)))
        return result

    monkeypatch.setattr(continuation, "resolve_mentions", introduce_namesake)
    assert route.id not in {s.source_id for s in MemoryService(trip).recall(QUESTION).snippets}
    assert trip.get_entity("c") is not None


@pytest.mark.parametrize("remove_bridge", [True, False])
def test_recheck_both_facts_after_last_name_lookup(
    trip: Memory, monkeypatch: pytest.MonkeyPatch, remove_bridge: bool
) -> None:
    from octop_memory.pipeline.recall import continuation

    link, _, _ = trip.create_atom("Morgan arranges transport for Compass.", entity_id="b")
    route, _, _ = trip.create_atom("Morgan wants the route map in PDF.", entity_id="b")
    lookup = continuation.resolve_mentions

    def retire(db, text):
        result = lookup(db, text)
        if text == route.assertion:
            trip.deprecate_atom(link.id if remove_bridge else route.id)
        return result

    monkeypatch.setattr(continuation, "resolve_mentions", retire)
    result = MemoryService(trip).recall(QUESTION)
    assert [s.source_id for s in result.snippets] == ([] if remove_bridge else [link.id])
