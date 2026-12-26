"""A personal pronoun must not broaden an automatic lookup to other people."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from octop_memory import Memory, MemoryService
from octop_memory.pipeline.recall import recall_for_prompt
from octop_memory.pipeline.recall.cache import RecallCache
from octop_memory.pipeline.recall.parser import person_follow_up_topic
from octop_memory.types import Entity


@pytest.fixture(params=["sqlite", "postgres"])
def people(request, tmp_path):
    settings = (
        {"dsn": request.getfixturevalue("postgres_dsn")}
        if request.param == "postgres"
        else {"db_path": str(tmp_path / "people.sqlite")}
    )
    memory = Memory("people_" + uuid4().hex, request.param, settings)
    try:
        for eid, kind, name, instrument in (
            ("one", "Person", "Riley", "violin"),
            ("two", "User", "Riley", "piano"),
            ("three", "Person", "Dana", "harp"),
        ):
            memory.add_entity(Entity(eid, kind, name, [], 0, datetime.now(UTC)))
            memory.create_atom(f"{name} plays an instrument, the {instrument}.", entity_id=eid)
            memory.create_atom(f"{name} 喜欢的乐器是 {instrument}。", entity_id=eid)
        yield memory
    finally:
        if request.param == "postgres":
            memory.backend.purge_namespace()
        memory.close()


def test_named_person_preserves_focus_across_followups_and_cache(people):
    cache = RecallCache()

    def owners(query, *ids):
        result = recall_for_prompt(people, query, thread_id="same", cache=cache, context_entity_ids=ids)
        return [people.get_atom(s.source_id).entity_id for s in result.snippets]

    assert owners("What instrument does Riley play?", "one") == ["one"]
    assert owners("What instrument does she play?") == ["one"]
    assert owners("她喜欢的乐器是什么？") == ["one"]
    assert owners("What is her instrument?") == ["one"]
    assert owners("What is her instrument?", "two") == []
    assert owners("What is her instrument?") == []
    assert owners("What instrument does Riley play?", "two") == ["two"]
    assert owners("What is his instrument?") == ["two"]
    assert owners("What instrument does he play?") == ["two"]
    assert owners("他喜欢的乐器是什么？") == ["two"]
    assert owners("What instrument does she play?") == ["two"]
    assert not owners("What instrument does Riley play?")
    assert not owners("What instrument does she play?")


def test_roster_topical_hit_or_different_thread_is_not_a_person_mention(people):
    service = MemoryService(people)
    question = "What instrument does he play?"
    assert not service.recall(question, context_entity_ids=("one",)).snippets
    assert not service.recall(question, thread_id="t", context_entity_ids=("one",)).snippets
    assert service.recall("violin", thread_id="t").snippets
    assert people.list_active_entities("t")[0].source == "recall_hit"
    assert not service.recall(question, thread_id="t").snippets
    assert service.recall("Dana", thread_id="t").snippets
    assert not service.recall(question, thread_id="other").snippets
    assert not service.recall("What did she tell Riley?", thread_id="t", context_entity_ids=("one",)).snippets
    assert not service.recall(question, thread_id="t").snippets
    service.recall("Riley and Dana", thread_id="t", context_entity_ids=("one",))
    assert not service.recall(question, thread_id="t").snippets


def test_person_and_project_followups_stay_distinct(people):
    service = MemoryService(people)
    project, _, _ = people.create_atom("Atlas uses port 4231.", entity_type="Project", entity_name="Atlas")
    assert service.recall("Atlas", thread_id="t").snippets
    assert not service.recall("What is his port?", thread_id="t").snippets
    assert [s.source_id for s in service.recall("What is its port?", thread_id="t").snippets] == [project.id]


def test_semantic_followup_keeps_the_explicit_person(people, monkeypatch):
    service = MemoryService(people)
    service.recall("Riley", thread_id="t", context_entity_ids=("one",))
    order = [people.list_atoms(entity_id=key, limit=1)[0].id for key in ("two", "three", "one")]
    monkeypatch.setattr(people, "_embedding_provider", SimpleNamespace(embed=lambda text: [1.0]))
    monkeypatch.setattr(people, "_vector_index", SimpleNamespace(search=lambda vector, limit: order))
    result = service.recall("What is her musical hobby?", thread_id="t")
    assert [s.source_id for s in result.snippets] == [order[-1]]


@pytest.mark.parametrize(
    "query", ["其他人的乐器呢？", "他们喜欢什么？", "我喜欢什么乐器？", "I asked her.", "What instrument do I play?"]
)
def test_non_person_followups_do_not_take_the_latest_person(query):
    assert person_follow_up_topic(query) is None


def test_ambiguous_name_is_still_required_in_explicit_history(people):
    for name, instrument in (("Riley", "violin"), ("Dana", "harp"), ("RileyAnn", "cello")):
        people.add_raw(
            f"{name} plays an instrument, the {instrument}.", event_type="user_message", thread_id=name, session_id=name
        )
    query = "What instrument does Riley play?"
    assert not recall_for_prompt(people, query).snippets
    assert not recall_for_prompt(people, query, atom_only=False, raw_policy="never").snippets
    snippets = recall_for_prompt(people, query, atom_only=False).snippets
    assert snippets and all(s.layer == "raw" and "Riley " in s.text for s in snippets)
    assert all("Dana" not in s.text and "RileyAnn" not in s.text for s in snippets)
