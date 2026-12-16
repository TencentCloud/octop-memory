"""ChromaVectorIndex against a real local ChromaDB (opt-in).

``tests/test_vector_chroma.py`` covers the wiring with an in-memory fake. This
suite runs the same paths through a real ``chromadb.PersistentClient`` in
``tmp_path`` with a deterministic keyword embedding, so it needs no model
download and no network. It is skipped unless ``TEST_CHROMA_REAL`` is set to a
true value and ``chromadb`` is installed:

    TEST_CHROMA_REAL=1 uv run --with chromadb pytest tests/test_vector_chroma_real.py -q -rs
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

if os.environ.get("TEST_CHROMA_REAL", "").strip().lower() not in {"1", "true", "yes", "on"}:
    pytest.skip(
        "real ChromaDB suite is opt-in: set TEST_CHROMA_REAL=1 and install chromadb",
        allow_module_level=True,
    )

try:
    import chromadb
except ImportError:
    pytest.skip(
        "TEST_CHROMA_REAL is set but chromadb is not installed; use `uv run --with chromadb`",
        allow_module_level=True,
    )

from octop_memory.core import Memory
from octop_memory.pipeline.recall import recall_for_prompt
from octop_memory.pipeline.recall.multi_source import gather_candidates
from octop_memory.pipeline.recall.parser import ParsedQuery
from octop_memory.storage.vector.chroma import ChromaVectorIndex


class KeywordEmbedding:
    """Deterministic EmbeddingProvider: one axis per keyword group.

    Texts that share a group point the same way, so query order is predictable
    and a query can match by meaning without sharing a word (``spaceship`` vs
    ``rocket``), which FTS cannot do.
    """

    _GROUPS = (
        ("rocket", "spaceship", "launch"),
        ("garden", "tomato", "harvest"),
        ("invoice", "payment", "budget"),
    )
    vector_size = len(_GROUPS) + 1

    def embed(self, text: str) -> list[float]:
        lowered = text.lower()
        counts = [float(sum(lowered.count(word) for word in group)) for group in self._GROUPS]
        # The constant last axis keeps every vector non-zero for cosine distance.
        return [*counts, 0.1]


@pytest.fixture(autouse=True)
def _offline_chroma(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    # chromadb 0.4.x ships a live PostHog client; keep the suite network-free.
    monkeypatch.setenv("ANONYMIZED_TELEMETRY", "False")
    yield
    # Chroma caches one client per path; drop it so tmp_path directories are released.
    chromadb.api.client.SharedSystemClient.clear_system_cache()


@pytest.fixture
def chroma_dir(tmp_path: Path) -> str:
    return str(tmp_path / "chroma")


@pytest.fixture
def index(chroma_dir: str) -> ChromaVectorIndex:
    idx = ChromaVectorIndex("ns-alpha", persist_directory=chroma_dir)
    idx.ensure_collection(4)
    return idx


MemoryFactory = Callable[[str], Memory]


@pytest.fixture
def make_memory(tmp_path: Path, chroma_dir: str, deterministic_recall: None) -> MemoryFactory:
    """Memory namespaces sharing one SQLite file and one Chroma directory."""

    def build(namespace: str) -> Memory:
        embedder = KeywordEmbedding()
        idx = ChromaVectorIndex(namespace, persist_directory=chroma_dir)
        idx.ensure_collection(embedder.vector_size)
        return Memory(
            namespace,
            backend_config={"db_path": str(tmp_path / "memory.sqlite")},
            vector_index=idx,
            embedding_provider=embedder,
        )

    return build


def _atom_id(memory: Memory, assertion: str) -> str:
    return next(atom.id for atom in memory.list_atoms() if atom.assertion == assertion)


# ---------------------------------------------------------------------------
# Index behaviour
# ---------------------------------------------------------------------------


def test_search_orders_by_cosine_similarity(index: ChromaVectorIndex) -> None:
    index.upsert("far", [0.0, 0.0, 1.0, 0.0], {"entity_id": "e"})
    index.upsert("exact", [1.0, 0.0, 0.0, 0.0], {"entity_id": "e"})
    index.upsert("near", [0.8, 0.6, 0.0, 0.0], {"entity_id": "e"})

    assert index.search([1.0, 0.0, 0.0, 0.0], limit=3) == ["exact", "near", "far"]
    assert index.search([1.0, 0.0, 0.0, 0.0], limit=1) == ["exact"]


def test_upsert_existing_id_replaces_vector(index: ChromaVectorIndex) -> None:
    index.upsert("a", [1.0, 0.0, 0.0, 0.0], {"entity_id": "e"})
    index.upsert("b", [0.0, 1.0, 0.0, 0.0], {"entity_id": "e"})
    index.upsert("a", [0.0, 0.0, 1.0, 0.0], {"entity_id": "e"})

    assert index.search([0.0, 0.0, 1.0, 0.0], limit=1) == ["a"]
    assert sorted(index.search([1.0, 1.0, 1.0, 0.0], limit=10)) == ["a", "b"]


def test_upsert_accepts_payload_without_usable_metadata(index: ChromaVectorIndex) -> None:
    # Chroma rejects an empty metadata dict, and the adapter drops None/list values.
    index.upsert("bare", [1.0, 0.0, 0.0, 0.0], {})
    index.upsert("filtered", [0.0, 1.0, 0.0, 0.0], {"tags": ["x"], "note": None})

    assert index.search([1.0, 0.0, 0.0, 0.0], limit=1) == ["bare"]
    assert index.search([0.0, 1.0, 0.0, 0.0], limit=1) == ["filtered"]


def test_delete_removes_only_that_id(index: ChromaVectorIndex) -> None:
    index.upsert("keep", [1.0, 0.0, 0.0, 0.0], {"entity_id": "e"})
    index.upsert("drop", [0.9, 0.1, 0.0, 0.0], {"entity_id": "e"})

    index.delete("drop")
    index.delete("never-written")

    assert index.search([1.0, 0.0, 0.0, 0.0], limit=10) == ["keep"]


def test_search_on_empty_collection_returns_empty(index: ChromaVectorIndex) -> None:
    assert index.search([1.0, 0.0, 0.0, 0.0], limit=5) == []


def test_limit_larger_than_collection_returns_every_id(index: ChromaVectorIndex) -> None:
    index.upsert("a", [1.0, 0.0, 0.0, 0.0], {"entity_id": "e"})
    index.upsert("b", [0.0, 1.0, 0.0, 0.0], {"entity_id": "e"})

    assert sorted(index.search([1.0, 0.0, 0.0, 0.0], limit=50)) == ["a", "b"]


@pytest.mark.parametrize("limit", [0, -1])
def test_non_positive_limit_returns_empty(index: ChromaVectorIndex, limit: int) -> None:
    index.upsert("a", [1.0, 0.0, 0.0, 0.0], {"entity_id": "e"})

    assert index.search([1.0, 0.0, 0.0, 0.0], limit=limit) == []


def test_where_with_one_key_filters(index: ChromaVectorIndex) -> None:
    index.upsert("a", [1.0, 0.0, 0.0, 0.0], {"entity_id": "proj-a", "importance": "high"})
    index.upsert("b", [1.0, 0.1, 0.0, 0.0], {"entity_id": "proj-b", "importance": "high"})

    assert index.search([1.0, 0.0, 0.0, 0.0], where={"entity_id": "proj-b"}) == ["b"]


def test_where_with_several_keys_matches_all_of_them(index: ChromaVectorIndex) -> None:
    # Same meaning as the Qdrant adapter: every key/value pair must match.
    index.upsert("a", [1.0, 0.0, 0.0, 0.0], {"entity_id": "proj-a", "importance": "high"})
    index.upsert("b", [1.0, 0.1, 0.0, 0.0], {"entity_id": "proj-a", "importance": "low"})
    index.upsert("c", [1.0, 0.2, 0.0, 0.0], {"entity_id": "proj-b", "importance": "high"})

    hits = index.search([1.0, 0.0, 0.0, 0.0], where={"entity_id": "proj-a", "importance": "high"})

    assert hits == ["a"]


def test_where_operator_expressions_pass_through(index: ChromaVectorIndex) -> None:
    index.upsert("a", [1.0, 0.0, 0.0, 0.0], {"entity_id": "proj-a", "importance": "high"})
    index.upsert("b", [1.0, 0.1, 0.0, 0.0], {"entity_id": "proj-b", "importance": "low"})
    index.upsert("c", [1.0, 0.2, 0.0, 0.0], {"entity_id": "proj-c", "importance": "high"})

    either: dict[str, object] = {"$or": [{"entity_id": "proj-a"}, {"entity_id": "proj-b"}]}
    assert index.search([1.0, 0.0, 0.0, 0.0], where=either) == ["a", "b"]

    mixed: dict[str, object] = {"importance": "high", "entity_id": {"$in": ["proj-b", "proj-c"]}}
    assert index.search([1.0, 0.0, 0.0, 0.0], where=mixed) == ["c"]


def test_invalid_where_is_logged_and_returns_empty(index: ChromaVectorIndex, caplog: pytest.LogCaptureFixture) -> None:
    # Direct search() callers keep the empty-result fallback; the warning is the only signal.
    index.upsert("a", [1.0, 0.0, 0.0, 0.0], {"entity_id": "proj-a"})

    with caplog.at_level(logging.WARNING, logger="octop_memory.storage.vector.chroma"):
        hits = index.search([1.0, 0.0, 0.0, 0.0], where={"$and": [{"entity_id": "proj-a"}]})

    assert hits == []
    assert "chroma query failed" in caplog.text


def test_collections_are_isolated_per_namespace(chroma_dir: str) -> None:
    alpha = ChromaVectorIndex("ns-alpha", persist_directory=chroma_dir)
    beta = ChromaVectorIndex("ns-beta", persist_directory=chroma_dir)
    alpha.ensure_collection(4)
    beta.ensure_collection(4)

    alpha.upsert("alpha-only", [1.0, 0.0, 0.0, 0.0], {"entity_id": "e"})
    beta.upsert("beta-only", [1.0, 0.0, 0.0, 0.0], {"entity_id": "e"})
    beta.delete("alpha-only")

    assert alpha.search([1.0, 0.0, 0.0, 0.0]) == ["alpha-only"]
    assert beta.search([1.0, 0.0, 0.0, 0.0]) == ["beta-only"]


def test_reopening_the_directory_keeps_vectors(chroma_dir: str, index: ChromaVectorIndex) -> None:
    index.upsert("a", [1.0, 0.0, 0.0, 0.0], {"entity_id": "e"})
    chromadb.api.client.SharedSystemClient.clear_system_cache()

    reopened = ChromaVectorIndex("ns-alpha", persist_directory=chroma_dir)
    reopened.ensure_collection(4)

    assert reopened.search([1.0, 0.0, 0.0, 0.0]) == ["a"]


def test_ensure_collection_rejects_a_different_vector_size(chroma_dir: str, index: ChromaVectorIndex) -> None:
    index.upsert("a", [1.0, 0.0, 0.0, 0.0], {"entity_id": "e"})

    reopened = ChromaVectorIndex("ns-alpha", persist_directory=chroma_dir)
    with pytest.raises(ValueError, match="4-dimension"):
        reopened.ensure_collection(8)


def test_ensure_collection_accepts_a_new_size_while_empty(chroma_dir: str, index: ChromaVectorIndex) -> None:
    # Chroma fixes the dimension on the first insert, so an empty collection can still switch.
    reopened = ChromaVectorIndex("ns-alpha", persist_directory=chroma_dir)
    reopened.ensure_collection(8)
    reopened.upsert("a", [1.0] + [0.0] * 7, {"entity_id": "e"})

    assert reopened.search([1.0] + [0.0] * 7) == ["a"]


# ---------------------------------------------------------------------------
# Memory and recall through the real index
# ---------------------------------------------------------------------------


def test_store_indexes_atom_for_vector_gather(make_memory: MemoryFactory) -> None:
    mem = make_memory("agent-main")
    mem.store("rocket launch moved to friday", topic="launch")
    mem.store("tomato harvest was early", topic="garden")
    rocket_id = _atom_id(mem, "rocket launch moved to friday")

    candidates = gather_candidates(
        mem,
        ParsedQuery(text="spaceship", raw_tokens=("spaceship",)),
        sources=("vector",),
        per_source_limit=1,
    )

    assert [(c.layer, c.source_id) for c in candidates] == [("atom", rocket_id)]


def test_atom_only_prompt_recall_uses_vector_hits(make_memory: MemoryFactory) -> None:
    mem = make_memory("agent-main")
    mem.store("rocket launch moved to friday", topic="launch")
    mem.store("invoice paid in march", topic="billing")
    rocket_id = _atom_id(mem, "rocket launch moved to friday")

    # No shared word, so only the vector source can find the rocket atom. The
    # vector source has no similarity cutoff, so the invoice atom may follow it.
    result = recall_for_prompt(mem, "spaceship", atom_only=True)

    assert result.snippets[0].source_id == rocket_id
    assert {s.layer for s in result.snippets} == {"atom"}


def test_replace_atom_moves_vector_to_successor(make_memory: MemoryFactory) -> None:
    mem = make_memory("agent-main")
    mem.store("rocket launch moved to friday", topic="launch")
    old_id = _atom_id(mem, "rocket launch moved to friday")

    new_atom = mem.replace_atom(old_id, assertion="rocket launch moved to monday")
    assert new_atom is not None

    hits = mem.vector_index.search(KeywordEmbedding().embed("spaceship"), limit=10)  # type: ignore[union-attr]
    assert hits == [new_atom.id]


def test_deprecated_atom_is_not_recalled_through_vector(make_memory: MemoryFactory) -> None:
    mem = make_memory("agent-main")
    mem.store("rocket launch moved to friday", topic="launch")
    rocket_id = _atom_id(mem, "rocket launch moved to friday")

    assert mem.deprecate_atom(rocket_id)

    assert recall_for_prompt(mem, "spaceship", atom_only=True).snippets == []


def test_retired_atoms_do_not_crowd_out_a_live_one(make_memory: MemoryFactory) -> None:
    mem = make_memory("agent-main")
    for day in range(30):
        mem.store(f"rocket launch slipped to day {day}", topic="launch")
    for atom in mem.list_atoms():
        assert mem.deprecate_atom(atom.id)
    mem.store("the rocket crew keeps a garden", topic="crew")

    # The 30 retired atoms are nearer to the query than the live one. Deprecation removes
    # their vectors after commit, so they no longer take the vector source's slots.
    texts = [s.text for s in recall_for_prompt(mem, "spaceship", atom_only=True).snippets]

    assert texts == ["the rocket crew keeps a garden"]
