"""Opt-in Chroma projection against both production relational backends."""

from __future__ import annotations

import threading
from time import monotonic
from uuid import uuid4

import pytest

from octop_memory import Memory, MemoryService
from octop_memory.pipeline.recall.multi_source import gather_candidates
from octop_memory.pipeline.recall.parser import ParsedQuery
from octop_memory.storage.vector.embeddings import OpenAIEmbeddingProvider


@pytest.fixture
def setup_projection(tmp_path, monkeypatch, request):
    pytest.importorskip("chromadb")
    backend = request.param
    settings = (
        {"dsn": request.getfixturevalue("postgres_dsn")} if backend == "postgres" else {"db_path": str(tmp_path / "db")}
    )
    monkeypatch.setenv("EMBEDDING_TEST_KEY", "local")
    config = dict(
        enabled=True,
        model="model-a",
        dimensions=2,
        api_key_env="EMBEDDING_TEST_KEY",
        directory=str(tmp_path / "chroma"),
        query_budget_ms=100,
    )
    ns = "vec_" + uuid4().hex
    return ns, backend, settings, config


@pytest.mark.parametrize("setup_projection", ["sqlite", "postgres"], indirect=True)
def test_generation_restart_isolation_repair_and_rollback(setup_projection, monkeypatch):
    ns, backend, settings, config = setup_projection
    calls = []

    def embed(self, text):
        calls.append(text)
        return [0.0, 1.0] if "unrelated" in text else [1.0, 0.0]

    monkeypatch.setattr(OpenAIEmbeddingProvider, "embed", embed)
    plain = Memory(ns, backend, settings)
    old = plain.store("lunch in the cafeteria").atom_id
    plain.close()
    assert not calls
    mem = Memory(ns, backend, settings, embedding_config=config)
    idx = mem.managed_embedding
    assert idx.sync(1)["indexed"] == 1
    assert idx.sync(1)["current"] == 1
    assert calls == ["lunch in the cafeteria"]
    assert MemoryService(mem).recall("midday meal", min_token_coverage=1).snippets[0].source_id == old
    assert not MemoryService(mem).recall("unrelated").snippets

    with pytest.raises(ValueError, match="rollback"), mem.backend.transaction():
        mem.store("phantom projection")
        mem.deprecate_atom(old)
        raise ValueError("rollback")
    assert "phantom projection" not in calls
    assert idx.index.indexed_ids(0, 5) == [old]
    new = mem.replace_atom(old, assertion="supper at home")
    assert idx.index.indexed_ids(0, 5) == [new.id]
    mem.close()

    other = Memory(ns + "_other", backend, settings, embedding_config=config)
    assert other.managed_embedding.index.indexed_ids(0, 5) == []
    first, _, _ = other.create_atom("first phone runs Android", entity_name="Alice")
    other.create_atom("second phone runs Android", entity_name="Alicia")

    scoped = gather_candidates(
        other, ParsedQuery(text="handset"), sources=("vector",), entity_anchor_ids=[first.entity_id]
    )
    assert [candidate.source_id for candidate in scoped] == [first.id]
    other.close()
    revised = Memory(ns, backend, settings, embedding_config={**config, "model": "another-model"})
    assert revised.managed_embedding.index.indexed_ids(0, 5) == []
    assert revised.managed_embedding.sync(1)["indexed"] == 1
    revised.close()
    reopened = Memory(ns, backend, settings, embedding_config=config)
    assert reopened.managed_embedding.sync(1)["current"] == 1
    assert reopened.deprecate_atom(new.id)
    reopened.managed_embedding.index.upsert(new.id, [1.0, 0.0], {"revision": "stale"})
    assert not MemoryService(reopened).recall("midday meal").snippets
    assert reopened.managed_embedding.sync(1)["removed"] == 1
    reopened.close()


@pytest.mark.parametrize("setup_projection", ["sqlite", "postgres"], indirect=True)
def test_failure_recovery_and_query_wall_clock(setup_projection, monkeypatch):
    ns, backend, settings, config = setup_projection
    mem = Memory(ns, backend, settings, embedding_config={**config, "query_budget_ms": 25})

    def offline(self, text):
        raise ConnectionError("test outage")

    monkeypatch.setattr(OpenAIEmbeddingProvider, "embed", offline)
    atom = mem.store("keyword foxtrot").atom_id
    assert mem.get_atom(atom)
    assert mem.managed_embedding.sync(1)["failed"] == 1
    monkeypatch.setattr(OpenAIEmbeddingProvider, "embed", lambda self, text: [1.0, 0.0])
    assert mem.managed_embedding.sync(1)["indexed"] == 1
    release = threading.Event()
    done = threading.Event()

    def slow(self, text):
        try:
            release.wait(2)
            return [1.0, 0.0]
        finally:
            done.set()

    monkeypatch.setattr(OpenAIEmbeddingProvider, "embed", slow)
    started = monotonic()
    try:
        assert MemoryService(mem).recall("foxtrot").snippets[0].source_id == atom
        assert monotonic() - started < 0.5
    finally:
        release.set()
        assert done.wait(2)
        mem.close()


@pytest.mark.parametrize("setup_projection", ["sqlite", "postgres"], indirect=True)
def test_interrupted_and_concurrent_backfill(setup_projection, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    ns, backend, settings, config = setup_projection
    writer = Memory(ns, backend, settings)
    for word in ("one", "two", "three"):
        writer.store(word)
    writer.close()
    mem = Memory(ns, backend, settings, embedding_config=config)
    idx = mem.managed_embedding
    assert idx.sync(1, status_only=True)["pending"] == 3
    calls = 0

    def interrupt(self, text):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise KeyboardInterrupt
        return [1.0, 0.0]

    monkeypatch.setattr(OpenAIEmbeddingProvider, "embed", interrupt)
    with pytest.raises(KeyboardInterrupt):
        idx.sync(1)
    mem.close()
    mem = Memory(ns, backend, settings, embedding_config=config)
    idx = mem.managed_embedding
    assert idx.sync(1, status_only=True)["pending"] == 2

    in_flight = threading.Event()
    release = threading.Event()
    target_text = []

    def pause_first(self, text):
        if not target_text:
            target_text.append(text)
            in_flight.set()
            assert release.wait(timeout=5)
        return [1.0, 0.0]

    monkeypatch.setattr(OpenAIEmbeddingProvider, "embed", pause_first)
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(idx.sync, 1)
        try:
            assert in_flight.wait(timeout=5)
            obsolete = next(a for a in mem.list_atoms() if a.assertion == target_text[0])
            successor = mem.replace_atom(obsolete.id, assertion="new current fact")
        finally:
            release.set()
        assert job.result(timeout=5)["failed"] == 0
    indexed = idx.index.indexed_ids(0, 5)
    assert obsolete.id not in indexed and successor.id in indexed
    assert idx.sync(1, status_only=True) == dict(current=3, indexed=0, removed=0, failed=0, pending=0, stale=0)
    mem.close()


@pytest.mark.parametrize("setup_projection", ["sqlite", "postgres"], indirect=True)
def test_explicit_atom_search_can_wait_longer_than_prefetch(setup_projection, monkeypatch):
    from time import sleep

    from octop_memory.application.runtime import MemoryRuntime

    ns, backend, settings, config = setup_projection
    mem = Memory(ns, backend, settings, embedding_config={**config, "query_budget_ms": 1200})
    monkeypatch.setattr(OpenAIEmbeddingProvider, "embed", lambda self, text: [1.0, 0.0])
    target = mem.store("lunch in the cafeteria").atom_id

    def slow(self, text):
        sleep(0.4)
        return [1.0, 0.0]

    monkeypatch.setattr(OpenAIEmbeddingProvider, "embed", slow)
    runtime = MemoryRuntime(mem)
    args = {"query": "midday meal", "corpus": "memory", "atomOnly": True}
    assert runtime.memory_search(args)["hits"] == []
    assert [hit["source_id"] for hit in runtime.memory_search(args, active_search=True)["hits"]] == [target]
    mem.close()
