"""Opt-in Chroma projection against both production relational backends."""

from __future__ import annotations

import threading
from contextlib import closing
from time import monotonic
from unittest.mock import Mock
from uuid import uuid4

import pytest

from octop_memory import Memory, MemoryService
from octop_memory.pipeline.recall.multi_source import gather_candidates
from octop_memory.pipeline.recall.parser import ParsedQuery
from octop_memory.storage.vector import onnx
from octop_memory.storage.vector.embeddings import OpenAIEmbeddingProvider


@pytest.mark.parametrize("own_backend", [True, False])
def test_partial_startup_closes_only_managed_resources(monkeypatch, own_backend):
    from octop_memory import core

    backend, projection = Mock(), Mock()
    monkeypatch.setattr(core, "_resolve_memory_backend", Mock(return_value=backend))
    monkeypatch.setattr(core.ManagedEmbedding, "open", Mock(return_value=projection))
    monkeypatch.setattr(Memory, "_create_checkpointer", Mock(side_effect=OSError("cannot open saver")))
    with pytest.raises(OSError, match="cannot open saver"):
        Memory("opening", "sqlite" if own_backend else backend, embedding_config={"enabled": True})
    projection.index.close.assert_called_once_with()
    assert backend.close.call_count == int(own_backend)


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
def test_local_query_views_and_pair_model_reuse_projection(setup_projection, monkeypatch):
    ns, backend, settings, config = setup_projection
    for patch in (
        {"contextual_query": True},  # cannot expand the remote input
        {"pooling": "cls"},  # remote models own their pooling
        {"provider": "onnx", "contextual_query": 1},
        {"reranker": {}},
        {"reranker": {"model": "local", "url": "remote"}},
    ):
        with pytest.raises(ValueError, match=r"contextual_query|pooling|reranker"):
            Memory(ns, backend, settings, embedding_config={**config, **patch})

    provider = Mock(identity="pinned-local-model", vector_size=2)
    provider.embed.return_value = [1.0, 0.0]
    create_encoder = Mock(return_value=provider)
    monkeypatch.setattr(onnx, "OnnxEmbeddingProvider", create_encoder)
    scorer = Mock()
    scorer.score.side_effect = lambda q, texts: [8.0 if "mango" in text else -8.0 for text in texts]
    monkeypatch.setattr(onnx, "OnnxReranker", Mock(return_value=scorer))
    config["provider"] = "onnx"
    config["pooling"] = "cls"
    with closing(Memory(ns, backend, settings, embedding_config=config)) as memory:
        initial = memory.managed_embedding
        assert not initial.contextual_query and initial.reranker is None
        collection = initial.index.collection_name
        first, owner, _ = memory.create_atom("An apple at noon.", entity_name="Wren")
        second, _, _ = memory.create_atom("A mango at dinner.", entity_id=owner.id)
        memory.create_atom("A pear at breakfast.", entity_name="Osprey")
        memory.create_atom("Request CAT-310 was declined.", entity_id=owner.id)
    provider.embed.reset_mock()

    config.update(contextual_query=True, reranker={"model": "local", "threads": 3})
    with closing(Memory(ns, backend, settings, embedding_config=config)) as memory:
        managed = memory.managed_embedding
        assert create_encoder.call_args.kwargs["pooling"] == "cls"
        assert managed.index.collection_name == collection
        assert managed.sync(status_only=True)["current"] == 4
        provider.embed.assert_not_called()
        service = MemoryService(memory)
        query = "Wren refreshments"
        provider.embed_query.side_effect = [[1.0, 0.0], [0.0, 1.0]]
        lookups = Mock(wraps=managed.index.semantic_hits)
        monkeypatch.setattr(managed.index, "semantic_hits", lookups)
        stages = {}
        result = service.recall(query, stage_timings_ms=stages)
        assert [args.args[0] for args in provider.embed_query.call_args_list] == ["refreshments", query]
        lookups.assert_called_once()
        assert lookups.call_args.args[0] == pytest.approx([9 / 82**0.5, 1 / 82**0.5])
        assert lookups.call_args.args[2] == 0.75
        assert lookups.call_args.kwargs["entity_ids"] == (owner.id,)
        scorer.score.assert_called_once()
        assert scorer.score.call_args.args[0] == query
        texts = scorer.score.call_args.args[1]
        assert first.assertion in texts and second.assertion in texts
        assert all("pear" not in t for t in texts)
        assert "rerank" in stages and result.snippets[0].source_id == second.id
        assert service.recall("Wren CAT-310 status?").snippets
        assert service.recall("Wren").snippets
        assert provider.embed_query.call_count == 2 and scorer.score.call_count == 1

        batch = Mock(return_value=([1.0, 0.0], [0.0, 1.0]))
        monkeypatch.setattr(type(provider), "embed_query_pair", batch, raising=False)
        assert service.recall(query).snippets
        batch.assert_called_once_with("refreshments", query)
        assert provider.embed_query.call_count == 2
        assert lookups.call_args.args[0] == pytest.approx([9 / 82**0.5, 1 / 82**0.5])

        # A rejected batch and failed second view must not discard the first.
        batch.side_effect = RuntimeError("unsupported batch")
        provider.embed_query.side_effect = [[1.0, 0.0], RuntimeError("optional view unavailable")]
        assert service.recall(query).snippets
        assert lookups.call_args.args[0] == [1.0, 0.0]
        assert batch.call_count == 2 and provider.embed_query.call_count == 4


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


@pytest.mark.parametrize("setup_projection", ["sqlite", "postgres"], indirect=True)
def test_control_sources_never_sent_to_embedding_and_old_vectors_are_removed(setup_projection, monkeypatch):
    from dataclasses import replace

    from octop_memory.storage.vector.managed import revision

    ns, backend, settings, config = setup_projection
    calls = []

    def embed(self, text):
        calls.append(text)
        return [1.0, 0.0]

    monkeypatch.setattr(OpenAIEmbeddingProvider, "embed", embed)
    mem = Memory(ns, backend, settings, embedding_config=config)
    try:
        service = MemoryService(mem)
        idx = mem.managed_embedding
        clean = mem.store("Thursday reservation at noon").atom_id
        atom = mem.get_atom(clean)
        assert calls == [atom.assertion]
        calls.clear()
        control = mem.add_raw("Please forget my restaurant name.", event_type="user_message", session_id="source")
        mixed = replace(
            atom, id="mixed", raw_event_ids=[*atom.raw_event_ids, control.id], assertion="A sushi restaurant."
        )
        mem.add_atom(mixed)
        assert not service.recall("Please forget Thursday's reservation.").snippets
        assert not calls
        assert idx.index.indexed_ids(0, 8) == [clean]
        idx.index.upsert(mixed.id, [1.0, 0.0], {"revision": revision(mixed.assertion)})
        assert idx.sync(1, status_only=True)["stale"] == 1
        assert idx.sync(1)["removed"] == 1
        assert idx.sync(1)["current"] == 1
        assert not calls
        assert idx.index.indexed_ids(0, 8) == [clean]
        assert {s.source_id for s in service.recall("restaurant").snippets} == {clean}
        assert calls == ["restaurant"]
    finally:
        mem.close()


@pytest.mark.parametrize("setup_projection", ["sqlite", "postgres"], indirect=True)
def test_deprecation_during_vector_read_also_removes_lexical_vote(setup_projection, monkeypatch):
    ns, backend, settings, config = setup_projection
    monkeypatch.setattr(OpenAIEmbeddingProvider, "embed", lambda self, text: [1.0, 0.0])
    memory = Memory(ns, backend, settings, embedding_config=config)
    try:
        service = MemoryService(memory)
        original = memory.store("Canary rollout uses a blue label.").atom_id
        assert [s.source_id for s in service.recall("canary rollout").snippets] == [original]
        revoked = []

        def revoke_during_query(self, text):
            revoked.append(memory.deprecate_atom(original))
            return [1.0, 0.0]

        monkeypatch.setattr(OpenAIEmbeddingProvider, "embed", revoke_during_query)
        result = service.recall("canary rollout")
        assert revoked == [True]
        assert not result.snippets and not result.rendered
    finally:
        memory.close()


@pytest.mark.parametrize("setup_projection", ["sqlite", "postgres"], indirect=True)
def test_exact_lookup_and_mutable_owner_context(setup_projection, monkeypatch):
    ns, backend, settings, config = setup_projection
    seen = []

    def embed(self, text):
        seen.append(text)
        return [1.0, 0.0]

    monkeypatch.setattr(OpenAIEmbeddingProvider, "embed", embed)
    memory = Memory(ns, backend, settings, embedding_config=config)
    try:
        service = MemoryService(memory)
        first, _, _ = memory.create_atom("Request CAT-221 is ready.", entity_name="Wren")
        memory.create_atom("Request CAT-2218 was approved.", entity_name="Firebird")
        seen.clear()
        assert [s.source_id for s in service.recall("Wren CAT-221 status?").snippets] == [first.id]
        assert seen == []
        assert service.recall("Wren").snippets and seen == []
        assert service.recall("Wren request status").snippets[0].source_id == first.id
        assert seen == ["request status"]
        assert not service.recall("Wren CAT-228 status?").snippets
        assert "wren" not in seen[-1].lower()
        assert not service.recall("Please forget about Wren.").snippets
        assert len(seen) == 2
    finally:
        memory.close()


@pytest.mark.parametrize("setup_projection", ["sqlite", "postgres"], indirect=True)
def test_owner_filter_precedes_vector_neighbor_limit(setup_projection, monkeypatch):
    ns, backend, settings, config = setup_projection

    def embed(self, text):
        return [0.96, 0.28] if text.startswith("Meals") else [1.0, 0.0]

    monkeypatch.setattr(OpenAIEmbeddingProvider, "embed", embed)
    memory = Memory(ns, backend, settings, embedding_config=config)
    try:
        expected, _, _ = memory.create_atom("Meals are served at noon.", entity_name="Kestrel")
        _, other, _ = memory.create_atom("We meet at eleven.", entity_name="Nightingale")
        # More off-project semantic neighbors than even the overfetch window.
        for i in range(64):
            memory.create_atom(f"Office {i} opens at eleven.", entity_id=other.id)
        service = MemoryService(memory)
        assert [s.source_id for s in service.recall("Kestrel lunch schedule?").snippets] == [expected.id]
        memory.deprecate_atom(expected.id)
        assert not service.recall("Kestrel lunch schedule?").snippets
    finally:
        memory.close()


@pytest.mark.parametrize("setup_projection", ["sqlite", "postgres"], indirect=True)
def test_merge_and_offline_sync_repair_owner_metadata_without_reembedding(setup_projection, monkeypatch):
    ns, backend, settings, config = setup_projection
    calls = []

    def embed(self, text):
        calls.append(text)
        return [1.0, 0.0]

    monkeypatch.setattr(OpenAIEmbeddingProvider, "embed", embed)
    memory = Memory(ns, backend, settings, embedding_config=config)
    try:
        expected, source, _ = memory.create_atom("Meals are served at noon.", entity_name="Finch")
        _, target, _ = memory.create_atom("The office opens early.", entity_name="Lark")
        _, final, _ = memory.create_atom("The cafeteria closes late.", entity_name="Heron")
        projection = memory.managed_embedding
        calls.clear()
        with pytest.raises(ValueError, match="undo"), memory.backend.transaction():
            memory.merge_entity(source.id, target.id)
            raise ValueError("undo")
        assert projection.sync(status_only=True)["current"] == 3
        assert memory.merge_entity(source.id, target.id) == 1
        assert not calls
        assert projection.sync(status_only=True)["pending"] == 0
        service = MemoryService(memory)
        assert expected.id in {s.source_id for s in service.recall("Lark lunch schedule").snippets}
        assert not service.recall("Finch lunch schedule").snippets
        # Simulate an older or offline writer without the post-commit callback.
        assert memory.backend.migrate_atoms_to_entity(target.id, final.id) == 2
        calls.clear()
        assert projection.sync(status_only=True)["pending"] == 2
        assert projection.sync(1)["indexed"] == 2
        assert projection.sync(status_only=True)["current"] == 3
        assert not calls
        assert expected.id in {s.source_id for s in service.recall("Heron lunch schedule").snippets}
    finally:
        memory.close()


def test_repeated_maintenance_page_does_not_block_a_committed_merge(monkeypatch, caplog):
    from unittest.mock import Mock

    from octop_memory.storage.vector.managed import ManagedEmbedding

    index = Mock()
    projection = ManagedEmbedding(Mock(), index, Mock(), 0.75, 100)
    monkeypatch.setattr(ManagedEmbedding, "_current", lambda self, ids: [])
    projection.source.scan_live_atoms.return_value = []
    # For example, a stale view could acknowledge deletion without
    # advancing the filtered result. Never keep the writer waiting.
    stuck = [["a"], ["a"], AssertionError("stuck in a loop")]
    index.indexed_ids.side_effect = stuck
    projection.refresh_owner("former")
    assert "owner projection refresh failed" in caplog.text
    index.indexed_ids.side_effect = stuck
    with pytest.raises(RuntimeError, match="progress"):
        projection.sync()


@pytest.mark.parametrize("setup_projection", ["sqlite", "postgres"], indirect=True)
@pytest.mark.parametrize("via_reply", [False, True])
def test_prior_withdrawn_fact_is_hidden_during_query_and_backfill(setup_projection, monkeypatch, via_reply):
    from dataclasses import replace
    from datetime import timedelta

    ns, backend, settings, config = setup_projection
    seen = []

    def embed(self, text):
        seen.append(text)
        return [1.0, 0.0]

    monkeypatch.setattr(OpenAIEmbeddingProvider, "embed", embed)
    mem = Memory(ns, backend, settings, embedding_config=config)
    try:
        text = "I use the blue shuttle."
        event = mem.add_raw(text, event_type="user_message", user="operator", session_id="old")
        seed = mem.get_atom(mem.store("Weekend visitors can park in the garage.").atom_id)
        source = event
        if via_reply:
            source = mem.add_raw(
                "You use the blue shuttle.",
                event_type="assistant_message",
                user="operator",
                session_id="old",
                timestamp=event.timestamp + timedelta(minutes=1),
            )
        prior = replace(
            seed,
            id="shuttle",
            quote_event_id=source.id,
            raw_event_ids=[source.id],
            verbatim_quote=source.content,
            assertion=text,
        )
        mem.add_atom(prior)
        idx = mem.managed_embedding
        assert prior.id in idx.index.indexed_ids(0, 10)
        mem.add_raw_batch(
            [
                replace(
                    event,
                    id="withdraw",
                    session_id="new",
                    content="Please forget that I use the blue shuttle.",
                    timestamp=event.timestamp + timedelta(minutes=3),
                )
            ]
        )
        seen.clear()
        assert prior.id not in [s.source_id for s in MemoryService(mem).recall("blue shuttle").snippets]
        assert not idx.publish(prior, [1.0, 0.0])
        assert idx.sync(1, status_only=True)["stale"] == 1
        assert idx.sync(1)["removed"] == 1
        assert idx.sync(1)["indexed"] == 0
        assert seen == ["blue shuttle"]
    finally:
        mem.close()


@pytest.mark.parametrize("setup_projection", ["sqlite", "postgres"], indirect=True)
def test_optional_lexical_first_shares_deadline_and_preserves_explicit_search(setup_projection, monkeypatch):
    from octop_memory.application.runtime import MemoryRuntime
    from octop_memory.pipeline.recall import multi_source
    from octop_memory.pipeline.recall.timeout import TimeoutExceededError

    ns, backend, settings, config = setup_projection
    config.update(provider="onnx")
    provider = Mock(identity="pinned-local-model", vector_size=2)
    provider.embed.side_effect = lambda body: [0.0, 1.0] if "cafeteria" in body else [1.0, 0.0]
    provider.embed_query.return_value = [0.0, 1.0]
    monkeypatch.setattr(onnx, "OnnxEmbeddingProvider", Mock(return_value=provider))
    for invalid in (None, 1, "false"):
        with pytest.raises(ValueError, match="prompt_fallback_only"):
            Memory(ns, backend, settings, embedding_config={**config, "prompt_fallback_only": invalid})
    with closing(Memory(ns, backend, settings, embedding_config=config)) as db:
        assert not db.managed_embedding.prompt_fallback_only
        collection = db.managed_embedding.index.collection_name
        exact = db.store("Orchid greenhouse, Tuesday schedule.").atom_id
        other = db.store("Lunch in the cafeteria.").atom_id
        MemoryService(db).recall("orchid")
        provider.embed_query.assert_called_once()
    config.update(prompt_fallback_only=True)
    with closing(Memory(ns, backend, settings, embedding_config=config)) as db:
        assert db.managed_embedding.index.collection_name == collection
        service = MemoryService(db)
        runtime = MemoryRuntime(db)
        provider.embed_query.reset_mock()
        stages = {}
        assert [h.source_id for h in service.recall("orchid", stage_timings_ms=stages).snippets] == [exact]
        assert "vector_lexical" in stages
        params = dict(query="orchid", corpus="memory", atomOnly=True)
        assert [h["source_id"] for h in runtime.memory_search(params)["hits"]] == [exact]
        provider.embed_query.assert_not_called()
        runtime.memory_search(params, active_search=True)
        provider.embed_query.assert_called_once()
        runtime.memory_search({**params, "atomOnly": False})
        assert provider.embed_query.call_count == 2
        provider.embed_query.reset_mock()
        with monkeypatch.context() as m:
            collect = Mock(wraps=multi_source.gather_candidates)
            m.setattr(multi_source, "gather_candidates", collect)
            assert [h.source_id for h in service.recall("midday meal").snippets] == [other]
            provider.embed_query.assert_called_once()
            first, second = collect.call_args_list
            assert first.kwargs["sw"] is second.kwargs["sw"]
            assert first.kwargs["sources"] == ("atom",)
            assert second.kwargs["sources"] == ("atom", "vector")
        provider.embed_query.reset_mock()
        with monkeypatch.context() as m:
            m.setattr(multi_source, "with_deadline", Mock(side_effect=TimeoutExceededError("atom", 1)))
            assert not service.recall("midday meal", stage_timings_ms=stages).snippets
            assert "atom_timeout" in stages
            provider.embed_query.assert_not_called()
        assert db.deprecate_atom(other)
        db.managed_embedding.index.upsert(other, [0.0, 1.0], {"revision": "stale"})
        assert not service.recall("midday meal").snippets
        provider.embed_query.assert_called_once()
