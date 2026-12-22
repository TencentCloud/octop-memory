"""Tests for M2.9 multi-source recall (atom main + raw fallback)."""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import pytest

from octop_memory.core import Memory
from octop_memory.pipeline.recall import (
    RecallSnippet,
    multi_source,
    recall_for_prompt,
    recall_multi_source,
)
from octop_memory.storage.backends.sqlite import SqliteMemoryBackend
from octop_memory.types import AtomCard, Entity, MemoryNode, RawEvent


def _now() -> datetime:
    return datetime.now(UTC)


def _wait_until(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.perf_counter() + timeout
    while not condition() and time.perf_counter() < deadline:
        time.sleep(0.01)
    assert condition()


@pytest.fixture
def memory(tmp_path: Path) -> Memory:
    backend = SqliteMemoryBackend(namespace="rec", db_path=tmp_path / "rec.sqlite")
    return Memory(namespace="rec", backend=backend)


def _seed_raw(memory: Memory, content: str) -> RawEvent:
    """Insert a raw event and return it."""
    return memory.add_raw(content=content, event_type="user_message")


def _seed_entity(memory: Memory) -> Entity:
    ent = Entity(
        id=str(uuid.uuid4()),
        entity_type="Project",
        canonical_name="Project",
        aliases=[],
        atom_count=0,
        created_at=_now(),
    )
    memory.add_entity(ent)
    return ent


def _seed_atom(
    memory: Memory,
    *,
    entity_id: str,
    raw_event_id: str,
    assertion: str,
    importance: str = "high",
) -> AtomCard:
    atom = AtomCard(
        id=str(uuid.uuid4()),
        entity_id=entity_id,
        candidate_id="seeded",
        raw_event_ids=[raw_event_id],
        assertion=assertion,
        verbatim_quote=assertion,
        quote_event_id=raw_event_id,
        search_terms=[],
        occurred_at=_now(),
        confidence="high",
        importance=importance,  # type: ignore[arg-type]
        created_at=_now(),
    )
    memory.add_atom(atom)
    return atom


# ---------------------------------------------------------------------------
# Default behaviour: atom-first, raw fallback
# ---------------------------------------------------------------------------


class TestDefaultMultiSource:
    def test_atom_layer_returned_when_atom_matches(self, memory: Memory) -> None:
        ev = _seed_raw(memory, "我们项目用 PostgreSQL 16")
        ent = _seed_entity(memory)
        _seed_atom(memory, entity_id=ent.id, raw_event_id=ev.id, assertion="项目用 PostgreSQL 16")

        result = recall_multi_source(memory, "PostgreSQL")

        assert len(result.snippets) == 1
        s = result.snippets[0]
        assert s.layer == "atom"
        assert s.role_hint.startswith("atom:")
        assert "[atom]" in result.rendered

    def test_raw_fallback_when_no_atom_matches(self, memory: Memory) -> None:
        # Raw exists, no atom — should still recall via raw fallback
        _seed_raw(memory, "Hermes adapter discussion only in raw")

        result = recall_multi_source(memory, "Hermes")
        assert len(result.snippets) == 1
        assert result.snippets[0].layer == "raw"
        assert "[raw]" in result.rendered

    def test_atom_suppresses_underlying_raw_event(self, memory: Memory) -> None:
        # Same content lives both as raw and as the atom that quotes it
        ev = _seed_raw(memory, "项目用 PostgreSQL 16 unique-keyword-zzy")
        ent = _seed_entity(memory)
        _seed_atom(
            memory,
            entity_id=ent.id,
            raw_event_id=ev.id,
            assertion="项目用 PostgreSQL 16 unique-keyword-zzy",
        )

        result = recall_multi_source(memory, "unique-keyword-zzy")

        # Should return ONLY the atom (raw is deduped because it underlies
        # the atom we just returned).
        layers = [s.layer for s in result.snippets]
        assert layers.count("atom") == 1
        assert layers.count("raw") == 0

    def test_atom_then_raw_when_distinct_matches(self, memory: Memory) -> None:
        # Atom matches one phrasing; a different raw matches another.
        ev1 = _seed_raw(memory, "alpha-token sentence 1")
        _seed_raw(memory, "alpha-token sentence 2")
        ent = _seed_entity(memory)
        _seed_atom(
            memory,
            entity_id=ent.id,
            raw_event_id=ev1.id,
            assertion="alpha-token sentence 1",
        )

        result = recall_multi_source(memory, "alpha-token")
        layers = [s.layer for s in result.snippets]
        assert "atom" in layers
        assert "raw" in layers


# ---------------------------------------------------------------------------
# Source override
# ---------------------------------------------------------------------------


class TestSourcesParameter:
    def test_sources_raw_only_keeps_m1_behaviour(self, memory: Memory) -> None:
        ev = _seed_raw(memory, "Hermes legacy raw match")
        ent = _seed_entity(memory)
        _seed_atom(
            memory,
            entity_id=ent.id,
            raw_event_id=ev.id,
            assertion="Hermes legacy raw match",
        )

        result = recall_multi_source(memory, "Hermes", sources=("raw",))
        assert all(s.layer == "raw" for s in result.snippets)
        assert result.snippets, "raw-only must still return the underlying raw event"

    def test_sources_atom_only_skips_raw_fallback(self, memory: Memory) -> None:
        _seed_raw(memory, "Hermes ONLY in raw")
        result = recall_multi_source(memory, "Hermes", sources=("atom",))
        # No atom exists; atom-only must NOT fall back to raw.
        assert result.snippets == []
        assert result.rendered == ""

    def test_unknown_source_raises(self, memory: Memory) -> None:
        with pytest.raises(ValueError, match="unknown source layer"):
            recall_multi_source(memory, "anything", sources=("graph",))  # type: ignore[arg-type]

    def test_empty_sources_returns_empty(self, memory: Memory) -> None:
        _seed_raw(memory, "anything Hermes")
        result = recall_multi_source(memory, "Hermes", sources=())
        assert result.snippets == []


# ---------------------------------------------------------------------------
# Limits + budget
# ---------------------------------------------------------------------------


class TestLimitsAndBudget:
    def test_limit_caps_total_across_layers(self, memory: Memory) -> None:
        ent = _seed_entity(memory)
        for i in range(3):
            ev = _seed_raw(memory, f"alpha hit {i}")
            _seed_atom(
                memory,
                entity_id=ent.id,
                raw_event_id=ev.id,
                assertion=f"alpha hit {i}",
            )
        for i in range(3):
            _seed_raw(memory, f"alpha extra {i}")

        result = recall_multi_source(memory, "alpha", limit=2)
        assert len(result.snippets) == 2

    def test_total_chars_stops_appending(self, memory: Memory) -> None:
        ev = _seed_raw(memory, "alpha-token long content " + "x" * 400)
        ent = _seed_entity(memory)
        _seed_atom(
            memory,
            entity_id=ent.id,
            raw_event_id=ev.id,
            assertion="alpha-token long content " + "y" * 400,
        )
        _seed_raw(memory, "alpha-token short raw")

        # Tight budget: only one atom snippet should fit
        result = recall_multi_source(
            memory,
            "alpha-token",
            per_snippet_chars=200,
            total_chars=200,
        )
        assert len(result.snippets) == 1


# ---------------------------------------------------------------------------
# Backward compat for the layer field
# ---------------------------------------------------------------------------


class TestLayerField:
    def test_default_construction_layer_is_raw(self) -> None:
        # Construct directly to confirm dataclass default — old callers
        # that didn't pass ``layer`` get backward-compat behaviour.
        s = RecallSnippet(
            source_id="x",
            timestamp_iso="2026-06-03T00:00:00+00:00",
            role_hint="user",
            text="hi",
        )
        assert s.layer == "raw"


# ---------------------------------------------------------------------------
# A slow source leaves bounded work behind and recovers afterwards
# ---------------------------------------------------------------------------


class _BlockingProvider:
    """Blocks inside ``embed`` while ``blocked`` is set, and records every call.

    Otherwise it answers after ``delay`` seconds, like a healthy embedding service.
    """

    vector_size = 4

    def __init__(self) -> None:
        self.blocked = threading.Event()
        self.release = threading.Event()
        self.embeds: list[str] = []
        self.delay = 0.0

    def embed(self, text: str) -> list[float]:
        self.embeds.append(text)
        if self.blocked.is_set():
            self.release.wait(5)
        time.sleep(self.delay)
        return [1.0, 0.0, 0.0, 0.0]


class _RecordingIndex:
    """Answers every query with one fixed atom and counts the searches."""

    hit = ""

    def __init__(self) -> None:
        self.searches: list[list[float]] = []

    def ensure_collection(self, vector_size: int) -> None:
        pass

    def upsert(self, atom_id: str, embedding: list[float], payload: dict[str, object]) -> None:
        pass

    def delete(self, atom_id: str) -> None:
        pass

    def search(
        self,
        embedding: list[float],
        *,
        limit: int = 10,
        where: dict[str, object] | None = None,
    ) -> list[str]:
        self.searches.append(embedding)
        return [self.hit]


def _memory_with_vector_source(
    tmp_path: Path,
    *,
    embed_delay: float = 0.0,
) -> tuple[Memory, MemoryNode, MemoryNode, _BlockingProvider, _RecordingIndex]:
    """A memory whose vector source returns a second atom that the keyword search misses."""
    backend = SqliteMemoryBackend(namespace="rec", db_path=tmp_path / "rec.sqlite")
    provider = _BlockingProvider()
    provider.delay = embed_delay
    index = _RecordingIndex()
    memory = Memory(namespace="rec", backend=backend, vector_index=index, embedding_provider=provider)
    lexical = memory.store("PostgreSQL 默认端口是 5432", topic="db")
    semantic = memory.store("团队每周五下午做代码评审", topic="team")
    index.hit = semantic.atom_id or ""
    assert len(provider.embeds) == 2  # indexing the two atoms
    return memory, lexical, semantic, provider, index


def _release_vector_source(provider: _BlockingProvider) -> None:
    provider.release.set()
    provider.blocked.clear()


def test_repeated_vector_timeouts_are_bounded_and_recover(tmp_path: Path) -> None:
    memory, lexical, semantic, provider, index = _memory_with_vector_source(tmp_path)
    provider.blocked.set()
    try:
        for _ in range(4):
            # atom_only recall consults the atom source and, because a vector
            # index is configured, the vector source.
            result = recall_for_prompt(memory, "PostgreSQL")
            # The healthy source still gets to run while the vector source is stuck.
            assert lexical.atom_id in {snippet.source_id for snippet in result.snippets}
        # Only the first call reached the provider. The other three were refused
        # because its worker was still running.
        assert len(provider.embeds) == 3
        assert index.searches == []
    finally:
        _release_vector_source(provider)

    # The one abandoned worker queries the index once, then the source is
    # available again.
    _wait_until(lambda: multi_source._STAGE_SLOTS.running(("vector", id(memory))) == 0)
    assert len(index.searches) == 1
    result = recall_for_prompt(memory, "PostgreSQL")
    assert len(provider.embeds) == 4
    assert {lexical.atom_id, semantic.atom_id} <= {snippet.source_id for snippet in result.snippets}


def test_concurrent_vector_timeouts_leave_one_worker_running(tmp_path: Path) -> None:
    memory, lexical, _semantic, provider, index = _memory_with_vector_source(tmp_path)
    provider.blocked.set()
    try:
        with ThreadPoolExecutor(max_workers=4) as callers:
            recalls = [callers.submit(recall_for_prompt, memory, "PostgreSQL") for _ in range(4)]
            results = [recall.result(timeout=10) for recall in recalls]
        # Every caller still gets the healthy source. Only the first one reached
        # the provider; the others ask for the same query, so they wait on its
        # worker and give up when their own budgets run out.
        for result in results:
            assert lexical.atom_id in {snippet.source_id for snippet in result.snippets}
        assert len(provider.embeds) == 3
        assert index.searches == []
        assert multi_source._STAGE_SLOTS.running(("vector", id(memory))) == 1
    finally:
        _release_vector_source(provider)

    _wait_until(lambda: multi_source._STAGE_SLOTS.running(("vector", id(memory))) == 0)
    assert len(index.searches) == 1
    assert len(recall_for_prompt(memory, "PostgreSQL").snippets) == 2


def _recall_together(memory: Memory, prompts: list[str]) -> list[set[str]]:
    """Start one recall per prompt at the same moment and collect what each one returns."""
    gate = threading.Barrier(len(prompts))

    def call(prompt: str) -> set[str]:
        gate.wait()
        return {snippet.source_id for snippet in recall_for_prompt(memory, prompt).snippets}

    with ThreadPoolExecutor(max_workers=len(prompts)) as callers:
        return [future.result(timeout=10) for future in [callers.submit(call, prompt) for prompt in prompts]]


def test_concurrent_recalls_for_one_query_keep_the_vector_hit(tmp_path: Path) -> None:
    # A 30 ms embedding call under the 50 ms vector budget: waiting for another
    # caller's worker and then running would not fit in the budget.
    memory, _lexical, semantic, provider, _index = _memory_with_vector_source(tmp_path, embed_delay=0.03)
    hits = _recall_together(memory, ["PostgreSQL"] * 4)
    # The callers ask for the same thing, so one worker answers all of them.
    for hit in hits:
        assert semantic.atom_id in hit
    assert len(provider.embeds) == 3  # two for indexing, one for the query


def test_concurrent_recalls_for_different_queries_keep_their_vector_hits(tmp_path: Path) -> None:
    memory, _lexical, semantic, provider, _index = _memory_with_vector_source(tmp_path, embed_delay=0.03)
    hits = _recall_together(memory, ["PostgreSQL", "MySQL", "Redis", "SQLite"])
    # Different queries cannot share a worker, so they take turns. Each caller
    # waits while the workers ahead of it finish on time, then runs its own.
    for hit in hits:
        assert semantic.atom_id in hit
    assert len(provider.embeds) == 6  # two for indexing, one per query
