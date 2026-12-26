"""Edits to thread focus, field ownership and tool permissions during inference."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest

from octop_memory import Memory, MemoryService
from octop_memory.pipeline.recall import recall_for_prompt
from octop_memory.pipeline.recall.cache import RecallCache
from octop_memory.storage.vector.managed import ManagedEmbedding, revision
from octop_memory.types import AtomCard, Entity, EntityPage


@pytest.fixture(params=["sqlite", "postgres"])
def memory(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Memory]:
    settings = (
        {"db_path": str(tmp_path / "inference.sqlite")}
        if request.param == "sqlite"
        else {"dsn": request.getfixturevalue("postgres_dsn")}
    )
    store = Memory("wait_" + uuid4().hex, request.param, settings)
    try:
        yield store
    finally:
        if request.param == "postgres":
            store.backend.purge_namespace()
        store.close()


def _during(memory: Memory, stage: str, update: Callable[[], None], *neighbors: AtomCard) -> Mock:
    """Complete another request while the worker holds the first request's inputs."""
    provider, index, scorer = Mock(), Mock(), Mock()
    index.semantic_hits.return_value = [(a.id, revision(a.assertion)) for a in neighbors]
    provider.embed_query.return_value = [1.0]
    scorer.score.return_value = [0.0] * len(neighbors)
    memory._embedding_provider, memory._vector_index = provider, index
    memory.managed_embedding = ManagedEmbedding(memory.backend, index, provider, 0.32, 150, reranker=scorer)
    callback = provider.embed_query if stage == "vector" else scorer.score
    action = Mock(side_effect=update)

    def once(*args):
        callback.side_effect = None
        action()
        return callback.return_value

    callback.side_effect = once
    return action


@pytest.mark.parametrize("stage", ["vector", "rerank"])
def test_field_owner_can_change_without_a_new_query_match(memory: Memory, stage: str) -> None:
    a, owner, _ = memory.create_atom("Avery's email is a@example.test.", entity_name="Avery", entity_type="Person")
    # A legacy import attached another person's contact to the same profile.
    b, _, _ = memory.create_atom("Morgan's email is m@example.test.", entity_id=owner.id)
    other = Entity("other", "Person", "Morgan", [], 0, datetime.now(UTC))
    action = _during(memory, stage, lambda: memory.add_entity(other), a, b)
    result = MemoryService(memory).recall("What is Avery's email?")
    action.assert_called_once()
    assert [s.source_id for s in result.snippets] == [a.id]


@pytest.mark.parametrize("stage", ["vector", "rerank"])
def test_late_topical_hit_preserves_a_newer_explicit_mention(memory: Memory, stage: str) -> None:
    a, owner, _ = memory.create_atom("Avery plays the piano.", entity_name="Avery", entity_type="Person")
    b, _, _ = memory.create_atom("Avery plays at recitals.", entity_id=owner.id)
    service = MemoryService(memory)
    start = datetime.now(UTC)

    def mention() -> None:
        service.recall("What instrument does Avery play?", thread_id="t", now=start + timedelta(seconds=1))
        assert memory.list_active_entities("t")[0].source == "query_mention"

    action = _during(memory, stage, mention, a, b)
    assert service.recall("piano", thread_id="t", now=start).snippets
    action.assert_called_once()
    assert memory.list_active_entities("t")[0].source == "query_mention"
    assert service.recall("What instrument does she play?", thread_id="t").snippets


def test_tool_omits_page_invalidated_by_retirement(memory: Memory) -> None:
    atom, owner, _ = memory.create_atom("Chooses white paper.", entity_name="Kestrel", entity_type="Project")
    now = datetime.now(UTC)
    memory.upsert_entity_page(EntityPage("page", owner.id, "Paper choices", "Vellum proof", [], False, 0, 1, now, now))
    service = MemoryService(memory)
    assert service.search("Kestrel vellum", corpus="memory")["hits"][0]["layer"] == "page"

    def retire() -> None:
        assert memory.deprecate_atom(atom.id)

    action = _during(memory, "vector", retire)
    result = service.search("Kestrel vellum", corpus="memory")
    action.assert_called_once()
    assert not result["hits"]


@pytest.mark.parametrize("policy", ["fallback", "always"])
def test_tool_rechecks_manual_conflicts_before_raw_fallback(memory: Memory, policy: str) -> None:
    # Only the raw source mentions the query term. A review retires the
    # related fact after raw search, before the vector call returns.
    raw = memory.add_raw("I want answers in English.", event_type="user_message", session_id="old")
    memory.add_entity(Entity("writer", "Fact", "writer", [], 0, raw.timestamp))
    fact = AtomCard(
        uuid4().hex,
        "writer",
        uuid4().hex,
        [raw.id],
        "The user prefers English replies.",
        "I want",
        raw.id,
        [],
        raw.timestamp,
        "high",
        "medium",
        raw.timestamp,
    )
    memory.add_atom(fact)
    docs = {"USER.md": "The user prefers Chinese replies."}
    model = Mock()
    model.call_llm.return_value = json.dumps(
        {
            "matches": [
                {
                    "atom_id": fact.id,
                    "relation": "conflict",
                    "document": "USER.md",
                    "quote": docs["USER.md"],
                    "confidence": "high",
                    "same_subject": True,
                    "same_scope": True,
                }
            ]
        }
    )
    service = MemoryService(memory, config={"recall": {"raw_policy": policy}}, llm=model)
    assert service.search("answers", corpus="memory")["hits"][0]["layer"] == "raw"

    def review() -> None:
        assert service.reconcile_manual_documents(docs)["conflicts"] == 1

    action = _during(memory, "vector", review, fact)
    result = service.search("answers", corpus="memory")
    action.assert_called_once()
    assert not result["hits"]


def test_cached_field_rechecks_new_contact_owner(memory: Memory) -> None:
    a, owner, _ = memory.create_atom("Avery's email is a@example.test.", entity_name="Avery", entity_type="Person")
    memory.create_atom("Morgan's email is m@example.test.", entity_id=owner.id)
    cache = RecallCache()

    def contacts():
        return recall_for_prompt(memory, "What is Avery's email?", thread_id="t", cache=cache)

    first = contacts()
    assert a.id in {s.source_id for s in first.snippets}
    assert cache.stats()["size"] == 1
    assert contacts() is first
    memory.add_entity(Entity("other", "Person", "Morgan", [], 0, datetime.now(UTC)))
    assert {s.source_id for s in contacts().snippets} == {a.id}


@pytest.mark.parametrize("vector", [False, True])
def test_recheck_subject_when_detail_lookup_adds_a_namesake(
    memory: Memory, vector: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from octop_memory.pipeline.recall import continuation

    memory.add_entity(Entity("project", "Project", "Compass", [], 0, datetime.now(UTC)))
    seed, owner, _ = memory.create_atom(
        "Morgan arranges transport for Compass.", entity_name="Morgan", entity_type="Person"
    )
    memory.create_atom("Morgan wants the route map as a PDF.", entity_id=owner.id)
    if vector:
        _during(memory, "vector", lambda: None, seed)
    gather = continuation.gather_candidates
    update = Mock(side_effect=lambda: memory.add_entity(Entity("new", "Project", "Compass", [], 0, datetime.now(UTC))))

    def change(*args, **kwargs):
        rows = gather(*args, **kwargs)
        if kwargs["entity_anchor_ids"] == (owner.id,):
            update()
        return rows

    monkeypatch.setattr(continuation, "gather_candidates", change)
    question = "Who arranges transport for Compass, and which file format do they want for the route map?"
    result = MemoryService(memory).recall(question, thread_id="trip")
    update.assert_called_once()
    assert not result.snippets
    assert not memory.list_active_entities("trip")


def test_empty_timeout_does_not_reacquire_the_worker_lock(memory: Memory, monkeypatch: pytest.MonkeyPatch) -> None:
    from octop_memory.pipeline.recall import multi_source, router

    _during(memory, "vector", lambda: None)
    resolve = Mock(wraps=router.route)

    def expired(*args, **kwargs):
        kwargs["sw"].split("vector_timeout")
        return []

    monkeypatch.setattr(router, "route", resolve)
    monkeypatch.setattr(multi_source, "gather_candidates", expired)
    assert not MemoryService(memory).recall("Which train did I take?").snippets
    resolve.assert_called_once()


def test_empty_timeout_must_not_leave_an_ambiguous_pronoun_target(
    memory: Memory, monkeypatch: pytest.MonkeyPatch
) -> None:
    from octop_memory.pipeline.recall import multi_source

    memory.create_atom("Contact email is a@example.test.", entity_name="Avery", entity_type="Person")
    service = MemoryService(memory)
    _during(memory, "vector", lambda: None)

    def expire(*args, **kwargs):
        memory.add_entity(Entity("new", "Person", "Avery", [], 0, datetime.now(UTC)))
        kwargs["sw"].split("vector_timeout")
        return []

    with monkeypatch.context() as patch:
        patch.setattr(multi_source, "gather_candidates", expire)
        assert not service.recall("Avery exotic paintings", thread_id="t").snippets
    assert not memory.list_active_entities("t")
    assert not service.recall("What is his email?", thread_id="t").snippets
