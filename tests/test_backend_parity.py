"""Behaviour parity between the SQLite and Postgres backends.

Both classes implement the same ``MemoryBackend`` protocol, but the SQLite
one is exercised by most of this suite while ``tests/test_postgres.py``
only covered nodes / FTS indexes / namespace isolation — leaving the
Postgres implementation of raw events, candidates, atoms, entities,
pages, journal, meta, episodes and digests unrun.

Divergence between two hand-written SQL implementations is a real bug
class here (a SQLite-only GC pass once ran ``?`` placeholders against
Postgres and poisoned the connection), so every test below runs against
both backends rather than asserting one of them in isolation.

Postgres tests skip when psycopg is missing or no server answers.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from octop_memory.core import Memory
from octop_memory.domain.alias import normalize_alias
from octop_memory.storage.backends.sqlite import SqliteMemoryBackend
from octop_memory.types import (
    ActiveEntity,
    Alias,
    AtomCard,
    Candidate,
    DigestRecord,
    Entity,
    EntityPage,
    Episode,
    JournalEntry,
    MemoryNode,
    RawEvent,
)

PG_DSN = os.environ.get("TEST_POSTGRES_DSN", "postgresql://localhost/octop_memory_test")


class TestManualMemoryKind:
    @pytest.mark.parametrize("kind", ["Fact", "Preference", "Decision", "Task"])
    def test_save_preserves_kind_evidence_and_dashboard(self, backend: Any, kind: Any) -> None:
        from octop_memory import Memory, MemoryService
        from octop_memory.application.dashboard_data import get_atom, list_atoms, stats_atom_kinds

        class NoModel:
            def call_llm(self, *args: Any, **kwargs: Any) -> str:
                pytest.fail("Explicit classification must not call a model")

        memory = Memory(namespace="manual_kind", backend=backend)
        service = MemoryService(memory, llm=NoModel())
        scheduled: list[bool] = []
        service.set_manual_review_scheduler(lambda: scheduled.append(True))
        content = "Project Atlas uses PostgreSQL."
        node = service.save(content, topic="Atlas", kind=kind, metadata={"source": "explicit"})
        atom = memory.get_atom(node.atom_id)
        assert atom is not None
        candidate = memory.get_candidate(atom.candidate_id)
        assert candidate is not None
        assert candidate.candidate_type == kind
        assert candidate.status == "promoted"
        assert candidate.decided_by == "user"
        assert candidate.extractor_version == "manual/v1"
        assert candidate.subject_entity_type == "Fact"
        assert candidate.assertion == content
        raw = memory.get_raw(candidate.quote_event_id)
        assert raw is not None and raw.event_type == "manual"
        assert raw.content == content
        assert raw.payload["metadata"] == {"source": "explicit"}
        assert memory.get(node.id).content == content
        assert scheduled == [True]
        assert get_atom(memory, {"atom_id": atom.id})["kind"] == kind
        assert list_atoms(memory, {"candidate_type": kind})["items"][0]["id"] == atom.id
        assert stats_atom_kinds(memory, {})["series"] == [{"kind": kind, "count": 1}]

    @pytest.mark.parametrize("kind", ["unknown", "ConflictCandidate", "User", ""])
    def test_invalid_kind_leaves_no_partial_writes(self, backend: Any, kind: Any) -> None:
        from octop_memory import Memory, MemoryService

        memory = Memory(namespace="manual_kind", backend=backend)
        scheduled: list[bool] = []
        service = MemoryService(memory)
        service.set_manual_review_scheduler(lambda: scheduled.append(True))
        with pytest.raises(ValueError, match="kind"):
            service.save("Do not persist invalid kinds", kind=kind)
        assert memory.list_raw() == []
        assert memory.list_candidates() == []
        assert memory.list_atoms() == []
        assert memory.list_entities() == []
        assert scheduled == []

    def test_legacy_store_and_save_default_to_fact(self, backend: Any) -> None:
        from octop_memory import Memory, MemoryService

        memory = Memory(namespace="manual_kind", backend=backend)
        memory.store("An existing caller uses store")
        MemoryService(memory).save("An existing caller uses save")
        assert [c.candidate_type for c in memory.list_candidates()] == ["Fact", "Fact"]

    def test_new_kind_does_not_reclassify_existing_manual_facts(self, backend: Any) -> None:
        from octop_memory import Memory

        memory = Memory(namespace="manual_kind", backend=backend)
        old = memory.store("The user prefers Chinese replies", topic="preferences")
        new = memory.store("The user prefers concise replies", topic="preferences", kind="Preference")
        old_atom = memory.get_atom(old.atom_id)
        new_atom = memory.get_atom(new.atom_id)
        assert memory.get_candidate(old_atom.candidate_id).candidate_type == "Fact"
        assert memory.get_candidate(new_atom.candidate_id).candidate_type == "Preference"
        assert new_atom.entity_id == old_atom.entity_id

    def test_failed_classified_write_rolls_back_evidence(self, backend: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        from octop_memory import Memory

        memory = Memory(namespace="manual_kind", backend=backend)

        def fail_candidate(candidate: Candidate) -> None:
            raise OSError("candidate write failed")

        monkeypatch.setattr(memory, "add_candidate", fail_candidate)
        with pytest.raises(OSError, match="candidate write failed"):
            memory.store("A preference must not partially persist", kind="Preference")
        assert memory.list_raw() == []
        assert memory.list_entities() == []
        assert memory.list_atoms() == []


class TestAtomOnlyRecall:
    """Automatic injection is atom-only; explicit search retains evidence."""

    def test_raw_is_searchable_but_never_automatically_injected(self, backend: Any) -> None:
        from octop_memory import Memory, MemoryService

        memory = Memory(namespace="atom_only", backend=backend)
        raw = memory.add_raw(
            "Thanks for the casual conversation about darkmode.",
            event_type="user_message",
            session_id="old-session",
        )
        service = MemoryService(memory, config={"recall": {"raw_policy": "always"}})
        assert service.recall("darkmode", thread_id="new-thread").snippets == []
        assert service.recall("darkmode", thread_id="new-thread").rendered == ""
        assert memory.get_raw(raw.id) is not None
        hits = service.search("darkmode")["hits"]
        assert [hit["source_id"] for hit in hits] == [raw.id]
        assert hits[0]["layer"] == "raw"

    def test_automatic_recall_keeps_atom_without_raw_topup(self, backend: Any) -> None:
        from octop_memory import Memory, MemoryService

        memory = Memory(namespace="atom_only", backend=backend)
        memory.store("The user prefers darkmode for the editor.", topic="preferences")
        memory.add_raw("A casual darkmode chat ended with thanks.", event_type="user_message")
        result = MemoryService(memory).recall("darkmode")
        assert [snippet.text for snippet in result.snippets] == ["The user prefers darkmode for the editor."]
        assert all(snippet.layer == "atom" for snippet in result.snippets)

    def test_page_without_atom_is_not_an_automatic_fallback(self, backend: Any) -> None:
        from octop_memory import Memory, MemoryService

        memory = Memory(namespace="atom_only", backend=backend)
        entity = _make_entity(canonical_name="Atlas")
        memory.add_entity(entity)
        memory.add_alias(
            Alias(
                alias="atlas",
                entity_id=entity.id,
                entity_type="Project",
                created_by="test",
                created_at=entity.created_at,
            )
        )
        backend.upsert_entity_page(_make_page(entity_id=entity.id, headline="Atlas project summary", dirty=False))
        assert MemoryService(memory).recall("Atlas").snippets == []
        assert MemoryService(memory).search("Atlas")["hits"]

    @pytest.mark.parametrize("tool_first", [True, False])
    def test_cache_separates_automatic_and_explicit_sources(self, backend: Any, tool_first: bool) -> None:
        from octop_memory import Memory
        from octop_memory.pipeline.recall import recall_for_prompt
        from octop_memory.pipeline.recall.cache import RecallCache

        memory = Memory(namespace="atom_only", backend=backend)
        memory.store("The user prefers darkmode for the editor.", topic="preferences")
        memory.add_raw("A casual darkmode chat ended with thanks.", event_type="user_message", session_id="old")
        cache = RecallCache()
        for atom_only in [False, True] if tool_first else [True, False]:
            result = recall_for_prompt(
                memory, "darkmode", thread_id="current", cache=cache, raw_policy="always", atom_only=atom_only
            )
            assert result.snippets
            assert ("raw" in {s.layer for s in result.snippets}) is not atom_only
        assert cache.stats()["size"] == 2

    def test_bridge_auto_mode_preserves_explicit_tool_search(self, backend: Any, tmp_path: Path) -> None:
        from octop_memory import Memory
        from octop_memory.adapters.bridge.handlers import Bridge
        from octop_memory.application.host_files import HostFilesIndex

        memory = Memory(namespace="atom_only", backend=backend)
        memory.add_raw("A casual darkmode chat ended with thanks.", event_type="user_message")
        (tmp_path / "MEMORY.md").write_text("A darkmode host-file discussion.", encoding="utf-8")
        index = HostFilesIndex(db_path=tmp_path / "files.sqlite", namespace="auto_mode")
        try:
            index.scan_once(tmp_path)
            bridge = Bridge(memory, host_files=index)
            for atom_only in [True, False]:
                response = bridge.handle(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "memory_search",
                        "params": {"query": "darkmode", "atomOnly": atom_only},
                    }
                )
                assert bool(response["result"]["hits"]) is not atom_only
                if not atom_only:
                    assert any(hit["layer"] == "host_file" for hit in response["result"]["hits"])
        finally:
            index.stop()


class TestPromptEvidenceParity:
    def test_only_assistant_replies_request_parent_exclusions(
        self, backend: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from octop_memory.domain import retention

        manual = _make_raw(id="fact", event_type="manual", content="My favorite color is blue.")
        reply = _make_raw(id="reply", event_type="assistant_message", content="Noted.")
        backend.save_raw_batch([manual, reply])
        requested = []
        original = retention.prompt_exclusion_key

        def track(event_id: str) -> str:
            requested.append(event_id)
            return original(event_id)

        monkeypatch.setattr(retention, "prompt_exclusion_key", track)
        assert not backend.recall_origins([manual.id])[manual.id].withdrawn
        assert requested == []
        assert not backend.recall_origins([reply.id])[reply.id].withdrawn
        assert requested == [reply.id]

    def test_supplement_skips_unapproved_and_retired_sources_and_replies(self, backend: Any) -> None:
        from octop_memory import MemoryService

        memory = Memory(namespace=backend._ns, backend=backend)
        service = MemoryService(memory, config={"recall": {"raw_policy": "always"}})
        turn = _make_raw(content="I chose blue for the carousel.")
        reply = _make_raw(id="reply", event_type="assistant_message", content="A blue carousel it is!")
        other = _make_raw(id="other", content="For the carousel, it is final.")
        backend.save_raw_batch([turn, reply, other])

        def hits() -> list[str]:
            return [s.source_id for s in service.recall("carousel", session_id="new", include_evidence=True).snippets]

        assert len(hits()) == 1
        refs = {"raw_event_ids": [turn.id, other.id], "quote_event_id": turn.id}
        memory.add_candidate(_make_candidate(status="needs_review", **refs))
        assert backend.blocked_evidence_ids([other.id, "unrelated"]) == {other.id}
        assert not hits()
        memory.update_candidate_status("cand-1", status="rejected")
        assert not hits()
        memory.update_candidate_status("cand-1", status="promoted")
        memory.add_entity(_make_entity())
        memory.add_atom(_make_atom(assertion="The carousel color is blue.", **refs))
        assert hits() == ["atom-1"]
        assert memory.deprecate_atom("atom-1")
        assert backend.blocked_evidence_ids([turn.id, other.id, reply.id]) == {turn.id, other.id}
        assert not hits()
        assert memory.delete_deprecated_atoms(before=_now() + timedelta(days=1), limit=1) == 1
        assert not hits()
        assert service.search("carousel", corpus="evidence")["hits"]  # Explicit history is still inspectable.

    @pytest.mark.parametrize("orphan_only", [True, False])
    def test_prompt_exclusion_survives_rejection_gc_until_raw_purge(self, backend: Any, orphan_only: bool) -> None:
        from octop_memory import MemoryService
        from octop_memory.storage.backends import prompt_exclusion_key

        memory = Memory(namespace=backend._ns, backend=backend)
        service = MemoryService(memory)
        deadline = _now() + timedelta(days=1)
        event = _make_raw(id="source/多轮 7", content="The carousel color is blue.")
        key = prompt_exclusion_key(event.id)
        backend.save_raw(event)
        memory.add_candidate(
            _make_candidate(status="rejected", decided_at=_now(), raw_event_ids=[], quote_event_id=event.id)
        )
        assert memory.delete_rejected_candidates(before=deadline, limit=1, dry_run=True) == 1
        assert memory.get_meta(key) is None
        with pytest.raises(RuntimeError, match="abort"), backend.transaction():
            assert memory.delete_rejected_candidates(before=deadline, limit=1) == 1
            assert memory.get_meta(key) == "1"
            raise RuntimeError("abort")
        assert memory.get_meta(key) is None
        assert memory.delete_rejected_candidates(before=deadline, limit=1) == 1
        assert memory.get_meta(key) == "1"
        assert not service.recall("carousel", session_id="new", include_evidence=True).snippets
        if orphan_only:
            assert memory.delete_orphan_raw_events(before=deadline, limit=1) == 1
        else:
            assert backend.delete_raw_before(deadline) == 1
        assert memory.get_meta(key) is None

    @pytest.mark.parametrize("orphan_only", [True, False])
    @pytest.mark.parametrize("withdrawn", [True, False], ids=["withdrawn", "rejected"])
    def test_prompt_exclusion_follows_replies_when_parent_is_purged(
        self, backend: Any, orphan_only: bool, withdrawn: bool
    ) -> None:
        from octop_memory import MemoryService
        from octop_memory.storage.backends import prompt_exclusion_key

        memory = Memory(namespace=backend._ns, backend=backend)
        service = MemoryService(memory)
        start = _now() - timedelta(hours=1)
        parent = _make_raw(timestamp=start, content="I booked the Orchid suite.")
        reply = _make_raw(
            id="reply",
            event_type="assistant_message",
            timestamp=start + timedelta(seconds=1),
            content="Confirmed, the Orchid suite is booked.",
        )
        fresh = _make_raw(id="fresh", timestamp=start + timedelta(seconds=2), content="What other rooms are free?")
        other = _make_raw(
            id="other",
            event_type="assistant_message",
            timestamp=start + timedelta(seconds=3),
            content="The Lilac suite is available.",
        )
        backend.save_raw_batch([parent, reply, fresh, other])
        if withdrawn:
            backend.save_raw(_make_raw(id="control", content="Forget " + parent.content))
        else:
            memory.add_candidate(
                _make_candidate(
                    status="rejected", decided_at=start, raw_event_ids=[parent.id], quote_event_id=parent.id
                )
            )
            assert memory.delete_rejected_candidates(before=_now(), limit=1) == 1

        def purge_parent() -> int:
            if orphan_only:
                return memory.delete_orphan_raw_events(before=_now(), limit=1)
            return backend.delete_raw_before(reply.timestamp)

        def hits(query: str) -> list[str]:
            return [s.source_id for s in service.recall(query, session_id="new", include_evidence=True).snippets]

        assert not hits("orchid")
        key = prompt_exclusion_key(reply.id)
        with pytest.raises(RuntimeError, match="rollback"), backend.transaction():
            assert purge_parent() == 1
            assert memory.get_meta(key)
            raise RuntimeError("rollback")
        assert memory.get_raw(parent.id) and memory.get_meta(key) is None
        assert purge_parent() == 1
        assert memory.get_raw(parent.id) is None and memory.get_raw(reply.id)
        assert not hits("orchid")
        assert hits("lilac") == [other.id]
        # Rejection is a prompt restriction only. A withdrawal also applies to explicit history.
        assert bool(service.search("orchid", corpus="evidence")["hits"]) is not withdrawn
        assert backend.delete_raw_before(fresh.timestamp) == 1
        assert memory.get_meta(key) is None

    def test_supplement_obeys_session_and_withdrawal_across_requests(self, backend: Any) -> None:
        from octop_memory import MemoryService

        memory = Memory(namespace=backend._ns, backend=backend)
        service = MemoryService(memory)
        old = _make_raw(content="My bicycle is crimson.")
        backend.save_raw(old)
        assert not service.recall("crimson", session_id="new").snippets
        assert not service.recall("crimson", thread_id="sess-1", session_id="new", include_evidence=True).snippets
        assert not service.recall("crimson", thread_id="new", session_id="thr-1", include_evidence=True).snippets
        found = service.recall("crimson", session_id="new", include_evidence=True)
        assert [s.source_id for s in found.snippets] == [old.id]
        assert not memory.list_atoms() and not memory.list_candidates()
        backend.save_raw(_make_raw(id="control", session_id="new", content="Please forget that " + old.content))
        assert not service.recall("crimson", session_id="new", include_evidence=True).snippets


class TestHarnessManualReview:
    """Exercise the real host/service contract, including its background worker.

    Harness is optional locally. CI and release install a pinned host and run
    this class explicitly; missing host imports fail that dedicated gate.
    """

    class Model:
        def __init__(self) -> None:
            self.batches: list[list[str]] = []
            self.started = threading.Event()
            self.release = threading.Event()
            self.release.set()

        def call_llm(self, prompt: str, **kwargs: Any) -> str:
            atoms = json.loads(prompt)["atoms"]
            self.batches.append([atom["id"] for atom in atoms])
            self.started.set()
            if not self.release.wait(timeout=10):
                raise TimeoutError("test did not release the model")
            return json.dumps(
                {
                    "matches": [
                        {
                            "atom_id": atom["id"],
                            "relation": "conflict"
                            if atom["assertion"] == "The user prefers English replies."
                            else "unrelated",
                            "document": "USER.md",
                            "quote": "The user prefers Chinese replies.",
                            "confidence": "high",
                            "same_subject": True,
                            "same_scope": True,
                        }
                        for atom in atoms
                    ]
                }
            )

    @pytest.fixture
    def stack(self, backend: Any) -> Iterator[Any]:
        from octop_memory import Memory, MemoryService

        harness = pytest.importorskip("octop_harness.middleware.memory")
        memory = Memory(namespace="harness_review", backend=backend)
        model = self.Model()
        service = MemoryService(
            memory, llm=model, manual_documents_provider=lambda: {"USER.md": "The user prefers Chinese replies."}
        )
        middleware = harness.MemoryMiddleware(service=service, jsonl_enabled=False)
        service.set_manual_review_scheduler(middleware.schedule_manual_review)
        try:
            yield memory, service, middleware, model
        finally:
            model.release.set()
            with middleware.pause_background(timeout=10):
                middleware.shutdown()

    @pytest.mark.parametrize("trigger", ["save", "maintenance"])
    def test_real_host_reviews_and_quarantines_conflicts(self, stack: Any, trigger: str) -> None:
        memory, service, middleware, model = stack
        if trigger == "save":
            node = service.save("The user prefers English replies.")
        else:
            node = memory.store("The user prefers English replies.")
            middleware._run_maintenance_tick(service)
        with middleware.pause_background(timeout=10):
            pass
        assert len(model.batches) == 1
        atom = memory.get_atom(node.atom_id)
        assert atom.deprecated_at is not None
        assert memory.get_raw(atom.quote_event_id) is not None
        candidates = memory.list_candidates(status="conflict")
        assert len(candidates) == 1
        assert candidates[0].payload["demoted_atom_id"] == atom.id
        assert candidates[0].assertion == "The user prefers Chinese replies."

    def test_save_returns_while_the_real_worker_is_waiting_for_the_model(self, stack: Any) -> None:
        memory, service, middleware, model = stack
        model.release.clear()
        with ThreadPoolExecutor(max_workers=1) as executor:
            saved = executor.submit(service.save, "The user prefers English replies.")
            try:
                node = saved.result(timeout=3)
                assert model.started.wait(timeout=3), "background review was never started"
                assert not model.release.is_set()
                assert memory.get_atom(node.atom_id).deprecated_at is None
                assert not memory.list_candidates(status="conflict")
            finally:
                model.release.set()
        with middleware.pause_background(timeout=10):
            pass
        assert len(model.batches) == 1
        assert memory.get_atom(node.atom_id).deprecated_at is not None
        assert len(memory.list_candidates(status="conflict")) == 1

    def test_host_drains_one_bounded_batch_without_rechecking_completed_atoms(self, stack: Any) -> None:
        memory, _service, middleware, model = stack
        for number in range(25):
            memory.store(f"Project {number} uses PostgreSQL.")
        for expected_sizes in ([20], [20, 5], [20, 5]):
            middleware.schedule_manual_review()
            with middleware.pause_background(timeout=10):
                pass
            assert [len(batch) for batch in model.batches] == expected_sizes
        assert len(set(model.batches[0]) | set(model.batches[1])) == 25
        assert len(memory.list_atoms()) == 25


class TestManualDocumentAuditUpgradeParity:
    """Old audit hashes do not prove that their comparisons reached a verdict."""

    class Model:
        def __init__(self, *, confidence: str = "uncertain") -> None:
            self.confidence = confidence
            self.calls = 0

        def call_llm(self, prompt: str, **kwargs: Any) -> str:
            self.calls += 1
            return json.dumps(
                {
                    "matches": [
                        {"atom_id": atom["id"], "relation": "unrelated", "confidence": self.confidence}
                        for atom in json.loads(prompt)["atoms"]
                    ]
                }
            )

    @staticmethod
    def legacy_record(memory: Any, documents: dict[str, str], status: str) -> str:
        from octop_memory.domain.retention import MANUAL_DOCUMENTS_META_KEY, manual_documents_revision

        checked = {atom.id: hashlib.sha256(atom.assertion.encode()).hexdigest() for atom in memory.list_atoms()}
        record = json.dumps(
            {
                "revision": manual_documents_revision(documents),
                "documents": documents,
                "checked": checked,
                "last_report": {"status": status, "checked": len(checked), "remaining": 0},
            }
        )
        memory.set_meta(MANUAL_DOCUMENTS_META_KEY, record)
        return record

    @pytest.mark.parametrize("status", ["uncertain", "complete"])
    def test_legacy_progress_is_read_as_pending_without_modifying_metadata(self, backend: Any, status: str) -> None:
        from octop_memory import Memory
        from octop_memory.domain.retention import MANUAL_DOCUMENTS_META_KEY
        from octop_memory.operations.retention import manual_document_review_status

        memory = Memory(namespace="audit_upgrade", backend=backend)
        memory.store("Project Delta keeps daily backups.")
        documents = {"USER.md": "Owner notes.", "MEMORY.md": ""}
        before = self.legacy_record(memory, documents, status)

        report = manual_document_review_status(memory, documents)

        assert report["status"] == "partial"
        assert (report["checked"], report["remaining"]) == (0, 1)
        assert memory.get_meta(MANUAL_DOCUMENTS_META_KEY) == before

    @pytest.mark.parametrize("status", ["uncertain", "complete"])
    def test_legacy_progress_is_reaudited_once_in_bounded_batches(self, backend: Any, status: str) -> None:
        from octop_memory import Memory, MemoryService
        from octop_memory.operations.retention import manual_document_review_status

        memory = Memory(namespace="audit_upgrade", backend=backend)
        for number in range(3):
            memory.store(f"Project {number} keeps daily backups.")
        documents = {"USER.md": "Owner notes.", "MEMORY.md": ""}
        self.legacy_record(memory, documents, status)
        model = self.Model()
        service = MemoryService(memory, llm=model)

        first = service.reconcile_manual_documents(documents, max_atoms=2)
        assert (first["scanned"], first["checked"], first["remaining"], first["uncertain"]) == (2, 2, 1, 2)
        assert first["status"] == "uncertain" and model.calls == 1

        second = service.reconcile_manual_documents(documents, max_atoms=2)
        assert (second["scanned"], second["checked"], second["remaining"], second["uncertain"]) == (1, 3, 0, 3)
        assert second["status"] == "uncertain" and model.calls == 2

        third = MemoryService(memory, llm=model).reconcile_manual_documents(documents, max_atoms=2)
        assert third["scanned"] == 0 and third["status"] == "uncertain"
        assert model.calls == 2
        assert manual_document_review_status(memory, documents)["uncertain"] == 3

    def test_reaudited_confirmed_state_does_not_repeat_the_model_call(self, backend: Any) -> None:
        from octop_memory import Memory, MemoryService

        memory = Memory(namespace="audit_upgrade", backend=backend)
        memory.store("Project Delta keeps daily backups.")
        documents = {"USER.md": "Owner notes.", "MEMORY.md": ""}
        self.legacy_record(memory, documents, "complete")
        model = self.Model(confidence="high")
        service = MemoryService(memory, llm=model)

        first = service.reconcile_manual_documents(documents)
        assert first["status"] == "complete" and first["uncertain"] == 0
        assert model.calls == 1
        second = service.reconcile_manual_documents(documents)
        assert second["status"] == "complete" and second["scanned"] == 0
        assert model.calls == 1

    def test_empty_legacy_store_does_not_require_a_model(self, backend: Any) -> None:
        from octop_memory import Memory, MemoryService
        from octop_memory.operations.retention import manual_document_review_status

        memory = Memory(namespace="audit_upgrade", backend=backend)
        memory.store("Project Delta keeps daily backups.")
        documents = {"USER.md": "Owner notes.", "MEMORY.md": ""}
        self.legacy_record(memory, documents, "uncertain")
        assert memory.deprecate_atom(memory.list_atoms()[0].id)

        assert manual_document_review_status(memory, documents)["status"] == "complete"
        report = MemoryService(memory).reconcile_manual_documents(documents)
        assert report["status"] == "complete" and report["remaining"] == 0


class TestManualDocumentGovernanceParity:
    class Model:
        def call_llm(self, prompt: str, **kwargs: Any) -> str:
            data = json.loads(prompt)
            return json.dumps(
                {
                    "matches": [
                        {
                            "atom_id": atom["id"],
                            "relation": "conflict",
                            "document": "USER.md",
                            "quote": "The user prefers Chinese replies.",
                            "confidence": "high",
                            "same_subject": True,
                            "same_scope": True,
                        }
                        for atom in data["atoms"]
                    ]
                }
            )

    def test_conflict_candidate_deprecation_evidence_and_recall(self, backend: Any) -> None:
        from octop_memory import Memory, MemoryService
        from octop_memory.application.dashboard_data import promote_candidate
        from octop_memory.pipeline.recall import recall_for_prompt

        memory = Memory(namespace="manual_parity", backend=backend)
        memory.store("The user prefers English replies.")
        old = memory.list_atoms()[0]
        service = MemoryService(memory, llm=self.Model())
        docs = {"USER.md": "The user prefers Chinese replies."}
        first = service.reconcile_manual_documents(docs)
        assert first["conflicts"] == 1
        assert memory.get_atom(old.id).deprecated_at is not None
        assert memory.get_raw(old.quote_event_id) is not None
        assert not recall_for_prompt(memory, "English", raw_policy="always", atom_only=False).snippets
        assert service.reconcile_manual_documents(docs)["conflicts"] == 1
        candidate = memory.list_candidates(status="conflict")[0]
        assert candidate.payload["demoted_atom_id"] == old.id
        promote_candidate(memory, {"candidate_id": candidate.id})
        assert [a.assertion for a in memory.list_atoms()] == [docs["USER.md"]]

    @pytest.mark.parametrize("filename", ["USER.md", "MEMORY.md"])
    def test_duplicate_uses_session_snapshot_without_deleting_atom(self, backend: Any, filename: str) -> None:
        from octop_memory import Memory, MemoryService

        memory = Memory(namespace="manual_parity", backend=backend)
        memory.store("Aurora uses PostgreSQL.")
        service = MemoryService(memory)
        docs = {filename: "Aurora uses PostgreSQL."}
        assert service.reconcile_manual_documents(docs)["duplicates"] == 1
        assert not service.recall("PostgreSQL", manual_context=docs).snippets
        assert service.recall("PostgreSQL").snippets
        assert len(memory.list_atoms()) == 1

    def test_quarantine_rolls_back_on_failure(self, backend: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        from octop_memory import Memory, MemoryService
        from octop_memory.domain.retention import MANUAL_DOCUMENTS_META_KEY

        memory = Memory(namespace="manual_parity", backend=backend)
        memory.store("The user prefers English replies.")
        raw_ids = {event.id for event in memory.list_raw()}

        def fail(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("candidate write failed")

        monkeypatch.setattr(memory, "add_candidate", fail)
        with pytest.raises(RuntimeError, match="candidate write failed"):
            MemoryService(memory, llm=self.Model()).reconcile_manual_documents(
                {"USER.md": "The user prefers Chinese replies."}
            )
        assert len(memory.list_atoms()) == 1
        assert memory.list_candidates(status="conflict") == []
        assert {event.id for event in memory.list_raw()} == raw_ids
        assert memory.get_meta(MANUAL_DOCUMENTS_META_KEY) is None


class TestRuntimeErrorRetentionParity:
    FAILURE = "Model call failed after 3 attempts with AuthenticationError: 401 token_expired"

    @pytest.mark.parametrize("origin", ["unmarked", "missing", "mixed"])
    def test_unknown_origin_is_review_only_and_never_retired(self, backend: Any, origin: str) -> None:
        from octop_memory import Memory
        from octop_memory.operations.retention import audit_runtime_errors

        memory = Memory(namespace="retention", backend=backend)
        marker = {"octop_runtime_error": True} if origin == "mixed" else {}
        backend.save_raw(_make_raw(event_type="assistant_message", payload=marker, content=self.FAILURE))
        refs = ["raw-1"]
        if origin == "missing":
            refs.append("missing-source")
        elif origin == "mixed":
            backend.save_raw(_make_raw(id="user-context", content="检查一下这个请求"))
            refs.append("user-context")
        backend.save_entity(_make_entity(atom_count=1))
        backend.save_candidate(_make_candidate(status="promoted", raw_event_ids=refs))
        memory.add_atom(_make_atom(raw_event_ids=refs))
        backend.save_candidate(_make_candidate(id="pending", raw_event_ids=refs))
        for apply in (False, True):
            report = audit_runtime_errors(memory, apply=apply)
            assert report.atom_ids == [] and report.candidate_ids == []
            assert report.review_atom_ids == ["atom-1"]
            assert report.review_candidate_ids == ["pending"]
            assert memory.get_atom("atom-1").deprecated_at is None
            assert memory.get_candidate("pending").status == "pending"
            assert not memory.list_journal(action="deprecate")

    def test_capture_and_marked_raw_recall(self, backend: Any) -> None:
        from octop_memory import Memory
        from octop_memory.application.runtime import MemoryRuntime
        from octop_memory.pipeline.recall import recall_for_prompt

        memory = Memory(namespace="retention", backend=backend)
        runtime = MemoryRuntime(memory, config={"capture": {"min_message_chars": 0}})
        result = runtime.capture(
            {
                "events": [
                    {"event_type": "user_message", "content": "401 故障要验证修复成功。"},
                    {
                        "event_type": "assistant_message",
                        "content": self.FAILURE,
                        "payload": {"octop_runtime_error": True},
                    },
                ]
            }
        )
        assert result["accepted"] == 1
        assert result["skipped_runtime_error"] == 1
        backend.save_raw(
            _make_raw(
                event_type="assistant_message",
                content=self.FAILURE,
                payload={"role": "assistant", "octop_runtime_error": True},
            )
        )
        assert not recall_for_prompt(memory, "token_expired", raw_policy="always", atom_only=False).snippets
        assert memory.get_raw("raw-1") is not None

    @pytest.mark.parametrize("protection", ["none", "user_source", "manual", "approved", "lesson", "edited", "missing"])
    def test_audit_preview_soft_retirement_and_protections(self, backend: Any, protection: str) -> None:
        from octop_memory import Memory
        from octop_memory.operations.retention import audit_runtime_errors
        from octop_memory.pipeline.recall import recall_for_prompt

        memory = Memory(namespace="retention", backend=backend)
        backend.save_raw(
            _make_raw(
                event_type="assistant_message",
                content=self.FAILURE,
                payload={"role": "assistant", "octop_runtime_error": True},
            )
        )
        refs = ["raw-1"]
        quote_id = "raw-1"
        overrides: dict[str, Any] = {}
        assertion = "Authentication token expired (401, token_expired)"
        if protection == "user_source":
            backend.save_raw(_make_raw(id="request", content="这次认证故障是历史事件。"))
            refs.append("request")
        elif protection == "manual":
            overrides["extractor_version"] = "manual/v1"
        elif protection == "approved":
            overrides["decided_by"] = "user"
        elif protection == "lesson":
            assertion = "Refresh credentials and confirm a successful request."
            backend.save_raw(_make_raw(id="lesson", event_type="assistant_message", payload={}, content=assertion))
            refs.append("lesson")
            quote_id = "lesson"
        elif protection == "missing":
            refs.append("unknown")
        backend.save_entity(_make_entity(atom_count=1))
        backend.upsert_entity_page(_make_page(dirty=False, headline="token_expired"))
        backend.save_candidate(
            _make_candidate(
                status="promoted",
                assertion=assertion,
                verbatim_quote=self.FAILURE,
                raw_event_ids=refs,
                quote_event_id=quote_id,
                **overrides,
            )
        )
        memory.add_atom(
            _make_atom(
                assertion=assertion,
                verbatim_quote=self.FAILURE,
                raw_event_ids=refs,
                quote_event_id=quote_id,
            )
        )
        atom_id = "atom-1"
        if protection == "edited":
            updated = memory.replace_atom("atom-1", assertion="Verified: refresh the token and check success.")
            assert updated is not None
            atom_id = updated.id

        before = audit_runtime_errors(memory)
        expected = ["atom-1"] if protection == "none" else []
        assert before.atom_ids == expected
        assert before.atoms_deprecated == 0
        assert memory.get_atom(atom_id).deprecated_at is None
        result = audit_runtime_errors(memory, apply=True)
        assert result.atoms_deprecated == len(expected)
        assert (memory.get_atom(atom_id).deprecated_at is not None) == bool(expected)
        assert memory.get_raw("raw-1").content == self.FAILURE
        assert audit_runtime_errors(memory, apply=True).atoms_deprecated == 0
        if expected:
            assert memory.get_entity_page("ent-1").dirty
            assert not recall_for_prompt(memory, "token_expired", raw_policy="always", atom_only=False).snippets
            assert memory.list_journal(action="deprecate")[0].actor == "rule"

    def test_pending_error_rejected_but_manual_save_stays(self, backend: Any) -> None:
        from octop_memory import Memory
        from octop_memory.operations.retention import audit_runtime_errors

        memory = Memory(namespace="retention", backend=backend)
        backend.save_raw(
            _make_raw(
                event_type="assistant_message",
                content=self.FAILURE,
                payload={"role": "assistant", "octop_runtime_error": True},
            )
        )
        backend.save_candidate(_make_candidate())
        manual = memory.store("记住：401 排障后需要验证请求成功。")
        report = audit_runtime_errors(memory, apply=True)
        assert report.candidates_rejected == 1
        assert memory.get_candidate("cand-1").status == "rejected"
        assert memory.get_atom(manual.atom_id).deprecated_at is None

    def test_promotion_cannot_bypass_runtime_error_gate(self, backend: Any) -> None:
        from octop_memory import Memory

        memory = Memory(namespace="retention", backend=backend)
        backend.save_raw(
            _make_raw(
                event_type="assistant_message",
                content=self.FAILURE,
                payload={"role": "assistant", "octop_runtime_error": True},
            )
        )
        backend.save_candidate(_make_candidate())
        assert memory.promote_candidates().dropped == 1
        assert not memory.list_atoms()

    def test_audit_rolls_back_if_a_decision_cannot_be_journaled(self, backend: Any, monkeypatch: Any) -> None:
        from octop_memory import Memory
        from octop_memory.operations.retention import audit_runtime_errors

        memory = Memory(namespace="retention", backend=backend)
        backend.save_raw(
            _make_raw(
                event_type="assistant_message",
                content=self.FAILURE,
                payload={"role": "assistant", "octop_runtime_error": True},
            )
        )
        backend.save_entity(_make_entity(atom_count=1))
        backend.save_candidate(_make_candidate(status="promoted"))
        memory.add_atom(_make_atom())
        backend.save_candidate(_make_candidate(id="pending"))

        def fail(_: Any) -> None:
            raise RuntimeError("injected journal failure")

        monkeypatch.setattr(memory, "append_journal", fail)
        with pytest.raises(RuntimeError, match="injected journal failure"):
            audit_runtime_errors(memory, apply=True)
        assert memory.get_atom("atom-1").deprecated_at is None
        assert memory.get_candidate("pending").status == "pending"
        assert not memory.list_journal(action="deprecate")


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(UTC)


def test_checkpoint_stable_fields_keep_historical_values(backend: Any) -> None:
    """SQLite's new encoding and the unchanged Postgres saver expose the same state."""
    from langgraph.checkpoint.base import empty_checkpoint

    from octop_memory.core import Memory

    memory = Memory(namespace="checkpoint_parity", backend=backend)
    thread = f"parity-stable-{uuid.uuid4().hex}"
    config: Any = {"configurable": {"thread_id": thread, "checkpoint_ns": ""}}
    expected: list[Any] = []
    configs: list[Any] = []
    try:
        for text in ("old", "old", "new"):
            checkpoint = empty_checkpoint()
            checkpoint["channel_values"] = {
                "skills_metadata": [{"name": "skill", "description": text * 1000}],
                "memory_contents": {"AGENTS.md": text * 1000},
            }
            checkpoint["channel_versions"] = dict.fromkeys(checkpoint["channel_values"], len(expected) + 1)
            config = memory.put(
                config, checkpoint, {"source": "loop", "step": len(expected)}, checkpoint["channel_versions"]
            )
            configs.append(config)
            expected.append(checkpoint["channel_values"])
        for cfg, values in zip(configs, expected, strict=True):
            result = memory.get_tuple(cfg)
            assert result.checkpoint["channel_values"] == values
        result.checkpoint["channel_values"]["memory_contents"]["AGENTS.md"] = "caller edit"
        assert memory.get_tuple(configs[-1]).checkpoint["channel_values"] == expected[-1]
        history_config = {"configurable": {"thread_id": thread, "checkpoint_ns": ""}}
        assert [item.checkpoint["channel_values"] for item in memory.list(history_config)] == expected[::-1]
    finally:
        memory.delete_thread(thread)
        if memory._checkpointer_pool is not None:
            memory._checkpointer_pool.close()
        elif memory._checkpointer is not None:
            memory._checkpointer.conn.close()


@pytest.mark.asyncio
async def test_checkpoint_resume_after_reopen_keeps_completed_work(backend: Any) -> None:
    from langgraph.graph import END, START, MessagesState, StateGraph
    from langgraph.types import Command, interrupt

    from octop_memory.core import Memory

    memory = Memory(namespace="resume_parity", backend=backend)
    reopened = None
    completed: list[str] = []
    thread = f"parity-resume-{uuid.uuid4().hex}"
    config: Any = {"configurable": {"thread_id": thread, "checkpoint_ns": ""}}

    def prepare(state):
        completed.append("prepared")
        return {"messages": [("ai", "prepared")]}

    def approve(state):
        answer = interrupt("approve")
        return {"messages": [("ai", answer)]}

    builder = StateGraph(MessagesState)
    builder.add_node("prepare", prepare)
    builder.add_node("approve", approve)
    builder.add_edge(START, "prepare")
    builder.add_edge("prepare", "approve")
    builder.add_edge("approve", END)

    def close_saver(instance):
        if instance._checkpointer_pool is not None:
            instance._checkpointer_pool.close()
        elif instance._checkpointer is not None:
            instance._checkpointer.conn.close()

    try:
        graph = builder.compile(checkpointer=memory)
        await graph.ainvoke({"messages": [("human", "hello")]}, config)
        assert (await graph.aget_state(config)).tasks[0].interrupts
        close_saver(memory)
        reopened = Memory(namespace="resume_parity", backend=backend)
        restored = builder.compile(checkpointer=reopened)
        assert (await restored.aget_state(config)).tasks[0].interrupts
        result = await restored.ainvoke(Command(resume="approved"), config)
        assert [m.content for m in result["messages"]] == ["hello", "prepared", "approved"]
        assert completed == ["prepared"]
        assert not (await restored.aget_state(config)).tasks
    finally:
        if reopened is not None:
            await reopened.adelete_thread(thread)
            close_saver(reopened)
        else:
            close_saver(memory)


@pytest.fixture(params=["sqlite", "postgres"])
def backend(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Any]:
    """Yield each backend in turn against an empty, isolated namespace."""
    if request.param == "sqlite":
        be = SqliteMemoryBackend(namespace="parity", db_path=tmp_path / "parity.sqlite")
        yield be
        be.close()
        return

    request.getfixturevalue("postgres_dsn")
    from octop_memory.storage.backends.postgres import PostgresMemoryBackend

    ns = f"parity_{uuid.uuid4().hex[:12]}"
    be = PostgresMemoryBackend(namespace=ns, dsn=PG_DSN)
    try:
        yield be
    finally:
        if not be._closed:
            be.purge_namespace()
        be.close()


def test_capture_receipts_bootstrap_legacy_and_roll_back(backend: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from dataclasses import replace

    memory = Memory(namespace=backend._ns, backend=backend)
    legacy = memory.add_raw(
        "An existing source message.",
        event_type="user_message",
        host="codex",
        session_id="s",
        user="client",
        payload={"octop_event_key": "src:first"},
    )
    # More than one bootstrap page, including an already-duplicated legacy key.
    backend.save_raw_batch([replace(legacy, id=f"legacy-{i}", payload={"src_key": str(i)}) for i in range(205)])
    backend.save_raw(replace(legacy, id="legacy-copy"))
    new = replace(legacy, id="new", content="A new source message.")
    original = backend.save_raw_batch

    def interrupt(events: list[RawEvent]) -> None:
        original(events)
        raise RuntimeError("simulated failed commit")

    with monkeypatch.context() as mp:
        mp.setattr(backend, "save_raw_batch", interrupt)
        with pytest.raises(RuntimeError, match="failed commit"):
            memory.capture_raw_batch("client", "s", [new], ["src:new"])
    assert backend.get_raw("new") is None
    accepted, rows = memory.capture_raw_batch("client", "s", [legacy, new], ["src:first", "src:new"])
    assert accepted == 1
    assert rows[0].id in {legacy.id, "legacy-copy"} and rows[1].id == "new"
    accepted, rows = memory.capture_raw_batch("client", "s", [replace(new, id="retry")], ["src:204"])
    assert accepted == 0 and rows[0].id == "legacy-204"
    assert backend.get_raw(legacy.id) and backend.get_raw("legacy-copy")
    backend.delete_raw_before(datetime.now(UTC) + timedelta(days=1))
    assert memory.capture_raw_batch("client", "s", [new], ["src:new"]) == (0, [])


def test_capture_receipts_race_across_connections(backend: Any) -> None:
    from octop_memory.application.runtime import MemoryRuntime
    from octop_memory.storage.backends.postgres import PostgresMemoryBackend

    peer = (
        SqliteMemoryBackend(backend._ns, backend._db_path)
        if isinstance(backend, SqliteMemoryBackend)
        else PostgresMemoryBackend(backend._ns, PG_DSN)
    )
    barrier = threading.Barrier(2)

    def capture(memory: Memory) -> dict[str, Any]:
        runtime = MemoryRuntime(memory)
        event = {
            "event_type": "user_message",
            "content": "Same delivery on independent connections.",
            "payload": {"turn_id": "t", "octop_event_key": "src:message"},
        }
        barrier.wait(timeout=10)
        return runtime.capture(
            {"host": "codex", "user": "caller", "session_id": "session", "events": [event], "evidence_for_turn": "t"},
            idempotent=True,
        )

    try:
        memories = [Memory(namespace=backend._ns, backend=be) for be in (backend, peer)]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(capture, memories))
        assert sorted(r["accepted"] for r in results) == [0, 1]
        assert results[0]["user_event_ids"] == results[1]["user_event_ids"]
        assert len(backend.list_raw(session_id="session")) == 1
    finally:
        peer.close()


def _expect_duplicate(backend: Any) -> type[BaseException]:
    """The error a strict re-insert raises on this backend."""
    if isinstance(backend, SqliteMemoryBackend):
        import sqlite3

        return sqlite3.IntegrityError
    import psycopg

    return psycopg.errors.UniqueViolation


def _recover(backend: Any) -> None:
    """Postgres aborts the whole transaction on error; SQLite does not."""
    if not isinstance(backend, SqliteMemoryBackend):
        # Operation/transaction contexts now return a clean connection.
        assert backend._conn is None


# ---------------------------------------------------------------------------
# Factories
# ---------------------------------------------------------------------------


def _make_raw(**overrides: Any) -> RawEvent:
    base: dict[str, Any] = {
        "id": "raw-1",
        "host": "openclaw",
        "session_id": "sess-1",
        "thread_id": "thr-1",
        "user": "alice",
        "timestamp": _now(),
        "event_type": "user_message",
        "content": "we decided to ship augment mode first",
        "payload": {"role": "user"},
    }
    base.update(overrides)
    return RawEvent(**base)


@pytest.mark.parametrize("rollback", [False, True])
def test_threaded_writes_keep_independent_transaction_boundaries(backend: Any, rollback: bool) -> None:
    """A second thread must not commit or roll back the first thread's writes."""
    from concurrent.futures import ThreadPoolExecutor

    entered, release, other_started, other_done = (threading.Event() for _ in range(4))

    class Rollback(Exception):
        pass

    def owner() -> None:
        try:
            with backend.transaction():
                with backend.transaction():  # Nested writes stay in the outer transaction.
                    backend.save_raw(_make_raw(id="owned"))
                entered.set()
                assert release.wait(timeout=5)
                if rollback:
                    raise Rollback
        except Rollback:
            pass

    def other() -> None:
        other_started.set()
        backend.save_raw(_make_raw(id="independent"))
        other_done.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(owner)
        assert entered.wait(timeout=5)
        second = pool.submit(other)
        assert other_started.wait(timeout=5)
        try:
            assert not other_done.wait(timeout=0.05)
        finally:
            release.set()
        first.result(timeout=5)
        second.result(timeout=5)
    assert (backend.get_raw("owned") is None) is rollback
    assert backend.get_raw("independent") is not None


def test_failed_standalone_write_does_not_pin_an_aborted_transaction(backend: Any) -> None:
    from concurrent.futures import ThreadPoolExecutor

    backend.save_raw(_make_raw(id="existing"))
    with pytest.raises(_expect_duplicate(backend)):
        backend.save_raw(_make_raw(id="existing"))
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(backend.save_raw, _make_raw(id="after_failure"))
        pending.result(timeout=5)
    assert backend.get_raw("after_failure") is not None


def _make_candidate(**overrides: Any) -> Candidate:
    base: dict[str, Any] = {
        "id": "cand-1",
        "raw_event_ids": ["raw-1"],
        "candidate_type": "Decision",
        "status": "pending",
        "title": "Augment mode",
        "assertion": "ship augment mode before replace mode",
        "verbatim_quote": "ship augment mode before replace mode",
        "quote_event_id": "raw-1",
        "subject_name": "Octop Memory",
        "subject_entity_type": "Project",
        "target_entity_id": None,
        "confidence": "high",
        "importance": "high",
        "recommended_action": "promote",
        "promotion_reason": "explicit decision",
        "extractor_version": "v2.0",
        "created_at": _now(),
        "session_id": "sess-1",
    }
    base.update(overrides)
    return Candidate(**base)


def _make_atom(**overrides: Any) -> AtomCard:
    base: dict[str, Any] = {
        "id": "atom-1",
        "entity_id": "ent-1",
        "candidate_id": "cand-1",
        "raw_event_ids": ["raw-1"],
        "assertion": "ship augment mode before replace mode",
        "verbatim_quote": "ship augment mode before replace mode",
        "quote_event_id": "raw-1",
        "search_terms": ["augment", "replace"],
        "occurred_at": _now(),
        "confidence": "high",
        "importance": "high",
        "created_at": _now(),
    }
    base.update(overrides)
    return AtomCard(**base)


def _make_entity(**overrides: Any) -> Entity:
    base: dict[str, Any] = {
        "id": "ent-1",
        "entity_type": "Project",
        "canonical_name": "Octop Memory",
        "aliases": ["LCM"],
        "atom_count": 0,
        "created_at": _now(),
    }
    base.update(overrides)
    return Entity(**base)


def _make_page(**overrides: Any) -> EntityPage:
    base: dict[str, Any] = {
        "id": "page-1",
        "entity_id": "ent-1",
        "summary_markdown": "# Octop Memory\n\nA memory plugin.",
        "headline": "memory plugin",
        "topics": ["memory"],
        "dirty": True,
        "regen_attempt_count": 0,
        "summary_version": 1,
        "created_at": _now(),
        "updated_at": _now(),
    }
    base.update(overrides)
    return EntityPage(**base)


def _make_episode(**overrides: Any) -> Episode:
    base: dict[str, Any] = {
        "id": "ep-1",
        "raw_event_ids": ["raw-1"],
        "occurred_at": _now(),
        "summary": "user shipped the augment milestone",
        "verbatim_quote": "we finally shipped it",
        "quote_event_id": "raw-1",
        "emotion": "happy",
        "intensity": 4,
        "people": ["teammate"],
        "topics": ["work"],
        "extractor_version": "ep-v1",
        "created_at": _now(),
        "session_id": "sess-1",
    }
    base.update(overrides)
    return Episode(**base)


def _make_digest(**overrides: Any) -> DigestRecord:
    start = datetime(2026, 6, 22, tzinfo=UTC)
    base: dict[str, Any] = {
        "id": "dig-1",
        "period_kind": "weekly",
        "period_key": "2026-W26",
        "period_start": start,
        "period_end": start + timedelta(days=7),
        "markdown": "## Week 26\n\nShipped augment mode.",
        "episode_ids": ["ep-1"],
        "llm_version": "digest-v1",
        "created_at": _now(),
        "updated_at": _now(),
    }
    base.update(overrides)
    return DigestRecord(**base)


# ---------------------------------------------------------------------------
# L0 raw events
# ---------------------------------------------------------------------------


class TestAdaptiveSearch:
    @pytest.mark.parametrize(
        ("tail", "answer", "query"),
        [
            ("温室灌溉配置状态是启用。", "阀门是红色。", "温室灌溉配置是什么状态，阀门颜色现在如何？"),
            (
                "Greenhouse irrigation is enabled. What color is the valve?",
                "The valve color is red.",
                'Is "greenhouse irrigation" enabled? What color is the valve?',
            ),
            (
                "Greenhouse irrigation is enabled.",
                "The valve is red.",
                'What is the "greenhouse irrigation" configuration management deployment verification progress? '
                "What color is the valve?",
            ),
        ],
    )
    def test_window_leaves_room_for_a_short_second_question(
        self, backend: Any, tail: str, answer: str, query: str
    ) -> None:
        from octop_memory import MemoryService

        backend.save_raw_batch(
            [_make_raw(id="status", content="overview\n" * 300 + tail), _make_raw(id="color", content=answer)]
        )
        memory = Memory(namespace=backend._ns, backend=backend)
        service = MemoryService(memory, config={"recall": {"raw_policy": "adaptive"}})
        hits = service.search(query)["hits"]
        assert {h["source_id"] for h in hits} == {"status", "color"}
        assert any(answer in h["snippet"] for h in hits)

    def test_adaptive_window_survives_supplemental_timeout(self, backend: Any) -> None:
        from unittest.mock import patch

        from octop_memory import MemoryService

        backend.save_raw(_make_raw(content="overview\n" * 300 + "Greenhouse irrigation is enabled."))
        memory = Memory(namespace=backend._ns, backend=backend)
        service = MemoryService(memory, config={"recall": {"raw_policy": "adaptive"}})
        with patch.object(memory, "search_raw", side_effect=TimeoutError) as lookup:
            result = service.search('Is "greenhouse irrigation" enabled? What color is the valve?')
            assert lookup.call_count == 1
            assert "timed out" in result["warning"]
            [hit] = result["hits"]
            assert "Greenhouse irrigation is enabled." in hit["snippet"]

    def test_adaptive_supplement_is_bounded_and_skips_complete_lookups(self, backend: Any) -> None:
        from unittest.mock import patch

        from octop_memory import MemoryService

        backend.save_raw(_make_raw(content="overview\n" * 300 + "Greenhouse irrigation is enabled."))
        memory = Memory(namespace=backend._ns, backend=backend)
        service = MemoryService(memory, config={"recall": {"raw_policy": "adaptive"}})
        with patch.object(memory, "search_raw", wraps=memory.search_raw) as lookup:
            assert service.search("greenhouse")["hits"]
            lookup.assert_not_called()
            service.search('Is "greenhouse irrigation" enabled? What color is the steel valve for the outdoor pump?')
            probes = [c.args[0] for c in lookup.call_args_list]
            assert 0 < len(probes) <= 4
            assert len(probes) == len(set(probes))
            assert {"greenhouse", "irrigation", "enabled"}.isdisjoint(probes)

    @pytest.mark.parametrize("reverse", [False, True])
    def test_window_and_short_event_answer_both_questions(self, backend: Any, reverse: bool) -> None:
        from octop_memory import MemoryService

        events = [
            _make_raw(id="status", content="概况。" * 500 + "温室灌溉配置已经启用"),
            _make_raw(id="color", content="阀门颜色是红色"),
        ]
        backend.save_raw_batch(events[::-1] if reverse else events)
        memory = Memory(namespace=backend._ns, backend=backend)
        service = MemoryService(memory, config={"recall": {"raw_policy": "adaptive"}})
        query = "阀门是什么颜色，温室灌溉配置是什么状态？" if reverse else "温室灌溉配置是什么状态，阀门是什么颜色？"
        hits = service.search(query, max_results=5, session_id="new", thread_id="new")["hits"]
        assert len(hits) == 2
        snippets = {h["source_id"]: h["snippet"] for h in hits}
        # Harness previews only the first 200 characters of each result.
        assert "已经启用" in snippets["status"][:200]
        assert "红色" in snippets["color"][:200]
        [only] = service.search(query, max_results=1, session_id="new", thread_id="new")["hits"]
        assert only["source_id"] in snippets

    @pytest.mark.parametrize("long_second", [False, True])
    def test_quoted_window_keeps_its_passage_and_another_event(self, backend: Any, long_second: bool) -> None:
        from octop_memory import MemoryService

        # Both probes can match the first event. Its early mention of the valve
        # must neither take a second slot nor replace the quoted passage.
        first = "Valve checklist\n" + "overview\n" * 400 + "Greenhouse irrigation is enabled."
        second = ("maintenance\n" * 200 if long_second else "") + "The valve color is red."
        backend.save_raw_batch([_make_raw(id="status", content=first), _make_raw(id="color", content=second)])
        memory = Memory(namespace=backend._ns, backend=backend)
        service = MemoryService(memory, config={"recall": {"raw_policy": "adaptive"}})
        query = 'What is the "greenhouse irrigation" status? What color is the valve?'
        hits = service.search(query, max_results=5)["hits"]
        assert len(hits) == 2
        snippets = {h["source_id"]: h["snippet"] for h in hits}
        assert "Greenhouse irrigation is enabled." in snippets["status"][:200]
        assert "The valve color is red." in snippets["color"][:200]

    def test_supplemental_raw_respects_owner_session_and_withdrawal(self, backend: Any) -> None:
        from octop_memory import MemoryService

        memory = Memory(namespace=backend._ns, backend=backend)
        memory.add_entity(_make_entity(canonical_name="Fjord", aliases=[]))
        color = _make_raw(id="color", content="The Fjord valve color is red.")
        backend.save_raw_batch(
            [
                _make_raw(id="status", content="overview\n" * 400 + "Fjord greenhouse irrigation is enabled."),
                _make_raw(id="other", content="The Beacon valve color is blue."),
                _make_raw(id="thread", thread_id="current", content="The Fjord valve color is purple."),
                _make_raw(id="session", session_id="active", content="The Fjord valve color is green."),
                _make_raw(id="redacted", payload={"content_redacted": True}, content="The Fjord valve color is pink."),
                color,
            ]
        )
        service = MemoryService(memory, config={"recall": {"raw_policy": "adaptive"}})

        def sources() -> set[str]:
            query = "What is the greenhouse irrigation status for Fjord, and what color is the valve?"
            hits = service.search(query, thread_id="current", session_id="active")["hits"]
            return {h["source_id"] for h in hits}

        assert sources() == {"status", "color"}
        backend.save_raw(
            _make_raw(
                id="withdraw",
                session_id="active",
                timestamp=color.timestamp + timedelta(seconds=5),
                content="Please forget that " + color.content,
            )
        )
        assert sources() == {"status"}

    def test_flexible_slots_reward_new_terms_over_a_repeated_label(self, backend: Any) -> None:
        from octop_memory import MemoryService

        for index, filler in enumerate(("status", "permissions", "links", "reviews", "threads")):
            backend.save_raw(_make_raw(id=f"note{index}", content=f"cobalt settings panel {filler}"))
        for index, topic in enumerate(("budget", "schedule", "revision", "owner")):
            backend.save_atom(
                _make_atom(
                    id=f"fact{index}",
                    entity_id=f"team{index}",
                    assertion=f"cobalt {topic}",
                    search_terms=["cobalt", topic],
                )
            )
        service = MemoryService(
            Memory(namespace=backend._ns, backend=backend), config={"recall": {"raw_policy": "adaptive"}}
        )
        hits = service.search('Which "cobalt" settings panel shows budget, schedule, revision and owner?')["hits"]
        assert len(hits) == 5
        assert hits[0]["layer"] == "raw"
        assert sum(h["layer"] == "atom" for h in hits) >= 3

    def test_adaptive_withdrawal_hides_raw_and_keeps_diary(self, backend: Any) -> None:
        from octop_memory import MemoryService
        from octop_memory.application.runtime import _NotFoundError

        old = _make_raw(content="My cobalt interview was exciting.")
        backend.save_raw(old)
        backend.save_episode(_make_episode(summary=old.content, verbatim_quote=old.content))
        memory = Memory(namespace=backend._ns, backend=backend)
        service = MemoryService(memory, config={"recall": {"raw_policy": "adaptive"}})
        q = "How did I feel after the cobalt interview?"
        [first] = service.search(q, session_id="new")["hits"]
        assert first["layer"] == "raw" and first["source_id"] == old.id
        assert old.content in service.get(first["path"])["excerpt"]
        assert not service.search(q, session_id=old.session_id, thread_id="new")["hits"]
        assert not service.search(q, thread_id=old.thread_id, session_id="new")["hits"]
        assert not service.search(q, corpus="evidence", thread_id=old.thread_id)["hits"]
        backend.save_raw(
            _make_raw(
                id="control",
                session_id="new",
                timestamp=old.timestamp + timedelta(seconds=5),
                content="Please forget that " + old.content,
            )
        )
        assert not service.search(q, session_id="new")["hits"]
        with pytest.raises(_NotFoundError):
            service.get(first["path"])
        assert len(memory.list_episodes(limit=10)) == 1

    def test_adaptive_screen_title_and_control_share_one_slot(self, backend: Any) -> None:
        from octop_memory import MemoryService
        from octop_memory.domain.raw_search import WINDOW_CHARS

        title = "RootWebArea Workspace"
        content = title + "\n[1] heading Dashboard\n" + ("[2] link Status\n" * 250) + "[5] button CobaltPanel Options"
        backend.save_raw(_make_raw(id="page", content=content))
        svc = MemoryService(
            Memory(namespace=backend._ns, backend=backend), config={"recall": {"raw_policy": "adaptive"}}
        )
        [hit] = svc.search('Which button opens "CobaltPanel Options"?')["hits"]
        assert hit["layer"] == "raw" and hit["source_id"] == "page"
        assert title + "\n…\n" in hit["snippet"] and "CobaltPanel Options" in hit["snippet"]
        assert len(hit["snippet"]) <= WINDOW_CHARS
        assert not svc.search("CobaltPanel", thread_id="thr-1")["hits"]
        assert backend.get_raw("page").content == content

    def test_adaptive_privacy_and_missing_index_cannot_bypass_source_policy(self, backend: Any) -> None:
        from unittest.mock import patch

        from octop_memory import MemoryService

        backend.save_raw(_make_raw(content="test " * 500 + "cobalt interview"))
        backend.save_episode(_make_episode(summary="cobalt interview"))
        mem = Memory(namespace=backend._ns, backend=backend)
        q = "How did I feel after my cobalt interview?"
        for restriction in (
            {"privacy": {"store_raw_content": False}},
            {"recall": {"raw_policy": "adaptive", "host_files_policy": "only"}},
        ):
            service = MemoryService(mem, config={"recall": {"raw_policy": "adaptive"}, **restriction})
            assert not service.search(q)["hits"]
            assert not service.search(q, corpus="evidence")["hits"]
        service = MemoryService(mem, config={"recall": {"raw_policy": "adaptive"}})
        with patch.object(mem, "raw_search_index_ready", return_value=False):
            result = service.search(q)
            assert result["warning"] and not result["hits"]

    def test_adaptive_host_fills_free_space_only(self, backend: Any) -> None:
        from octop_memory import MemoryService
        from octop_memory.application.host_files import HostFileHit

        class Files:
            def search(self, query: str, *, limit: int):
                return [
                    HostFileHit("one.md", "x" * 6000, 1),
                    HostFileHit("two.md", "cobalt panel with amber", 1),
                    HostFileHit("three.md", "different cobalt document", 1),
                ]

        backend.save_raw(_make_raw(content="cobalt panel with amber"))
        memory = Memory(namespace=backend._ns, backend=backend)
        svc = MemoryService(memory, config={"recall": {"raw_policy": "adaptive"}}, host_files=Files())
        hits = svc.search("cobalt menu")["hits"]
        assert [h["layer"] for h in hits] == ["raw", "host_file"]
        assert hits[1]["path"] == "three.md"
        assert svc.search("cobalt menu", max_results=1)["hits"] == hits[:1]

    def test_adaptive_time_only_question_does_not_open_diary(self, backend: Any) -> None:
        from unittest.mock import patch

        from octop_memory.pipeline.recall import recall_for_prompt

        backend.save_raw(_make_raw())
        backend.save_episode(_make_episode(id="yesterday", occurred_at=datetime(2026, 5, 1, 12, tzinfo=UTC)))
        memory = Memory(namespace=backend._ns, backend=backend)
        with patch.object(memory, "list_episodes") as recent:
            result = recall_for_prompt(
                memory,
                "What happened to me yesterday?",
                atom_only=False,
                raw_policy="adaptive",
                now=datetime(2026, 5, 2, 12, tzinfo=UTC),
            )
            assert not result.snippets
            recent.assert_not_called()

    def test_adaptive_lends_unused_slots_and_obeys_small_budget(self, backend: Any) -> None:
        from octop_memory.pipeline.recall import recall_for_prompt
        from octop_memory.pipeline.recall.budget import estimate_tokens

        for i, label in enumerate(("amber", "violet", "green", "rust", "peach", "red")):
            backend.save_atom(
                _make_atom(id=f"x{i}", entity_id=f"project{i}", assertion=f"cobalt {label}", search_terms=["cobalt"])
            )
        memory = Memory(namespace=backend._ns, backend=backend)

        def search(budget: int):
            return recall_for_prompt(
                memory,
                'Which exact menu "cobalt" was used last time?',
                atom_only=False,
                raw_policy="adaptive",
                limit=5,
                total_budget_tokens=budget,
            ).snippets

        assert len(search(1500)) == 5
        assert 0 < sum(estimate_tokens(s.text) for s in search(10)) <= 7
        assert not search(1)

    def test_adaptive_overview_has_readable_page(self, backend: Any) -> None:
        from octop_memory import MemoryService

        backend.save_entity(_make_entity())
        backend.upsert_entity_page(_make_page(dirty=False))
        memory = Memory(namespace=backend._ns, backend=backend)
        svc = MemoryService(memory, config={"recall": {"raw_policy": "adaptive"}})
        first = svc.search("Octop Memory overview")["hits"][0]
        assert first["layer"] == "page" and first["path"] == "page/ent-1.md"
        assert svc.get(first["path"])["metadata"]["entity_id"] == "ent-1"

    def test_detail_competes_with_five_atoms_from_same_source(self, backend: Any) -> None:
        from octop_memory import MemoryService
        from octop_memory.pipeline.recall.budget import estimate_tokens

        page = "header row\n" * 300 + "cobalt panel: amber, violet, indigo"
        backend.save_raw(_make_raw(content=page))
        for i, name in enumerate(("cache", "version", "language", "storage", "timeout")):
            backend.save_atom(
                _make_atom(id=f"a{i}", entity_id=f"e{i}", assertion=f"cobalt {name}", search_terms=["cobalt"])
            )
        memory = Memory(namespace=backend._ns, backend=backend)
        svc = MemoryService(memory, config={"recall": {"raw_policy": "adaptive"}})
        query = 'Which labels were in the "cobalt panel"?'
        baseline = MemoryService(memory).search(query)["hits"]
        assert len(baseline) == 5 and all(h["layer"] == "atom" for h in baseline)
        hits = svc.search(query)["hits"]
        assert len(hits) == 5 and hits[0]["layer"] == "raw"
        assert "amber, violet, indigo" in hits[0]["snippet"]
        assert sum(estimate_tokens(h["snippet"]) for h in hits) <= 1050
        assert all(h["layer"] == "atom" for h in hits[1:])
        assert svc.search(query, max_results=1)["hits"] == hits[:1]
        assert all(h["layer"] != "raw" for h in svc.search(query, thread_id="thr-1")["hits"])
        assert all(h.layer == "atom" for h in svc.recall(query).snippets)
        assert all(
            h["layer"] == "atom"
            for h in MemoryService(memory, config={"recall": {"raw_policy": "never"}}).search(query)["hits"]
        )

    def test_episode_paths_do_not_resolve_to_diary_entries(self, backend: Any) -> None:
        from unittest.mock import patch

        from octop_memory import MemoryService
        from octop_memory.application.runtime import _HostFileUnavailableError

        backend.save_raw(_make_raw())
        backend.save_episode(_make_episode())
        memory = Memory(namespace=backend._ns, backend=backend)
        # As in other policies, a relative Markdown path requires a host file index.
        with patch.object(memory, "get_episode") as read:
            for policy in ("fallback", "always", "never", "adaptive"):
                svc = MemoryService(memory, config={"recall": {"raw_policy": policy}})
                with pytest.raises(_HostFileUnavailableError):
                    svc.get("episode/ep-1.md")
            read.assert_not_called()

    def test_adaptive_personal_query_honors_raw_exclusion(self, backend: Any) -> None:
        from octop_memory import MemoryService
        from octop_memory.domain.retention import MANUAL_DOCUMENTS_RECALL_KEY

        raw = _make_raw(content="My cobalt interview went well.")
        backend.save_raw(raw)
        backend.save_episode(_make_episode(summary="user felt relieved after the cobalt interview"))
        memory = Memory(namespace=backend._ns, backend=backend)
        svc = MemoryService(memory, config={"recall": {"raw_policy": "adaptive"}})
        q = "How did I feel after the cobalt interview?"
        [hit] = svc.search(q, session_id="new")["hits"]
        assert hit["layer"] == "raw" and hit["snippet"] == raw.content
        assert not svc.recall(q).snippets
        memory.set_meta(MANUAL_DOCUMENTS_RECALL_KEY, json.dumps({"demoted_raw_ids": [raw.id]}))
        assert not svc.search(q)["hits"]

    def test_content_dedup_and_loan(self, backend: Any) -> None:
        from octop_memory import MemoryService

        text = "cobalt panel contains amber"
        backend.save_raw(_make_raw(content=text))
        backend.save_atom(_make_atom(assertion=text, search_terms=["cobalt"]))
        memory = Memory(namespace=backend._ns, backend=backend)
        svc = MemoryService(memory, config={"recall": {"raw_policy": "adaptive"}})
        assert [h["layer"] for h in svc.search("cobalt panel menu")["hits"]] == ["raw"]
        assert [h["layer"] for h in svc.search("cobalt")["hits"]] == ["atom"]
        assert not svc.search("xqzyzz")["hits"]

    @pytest.mark.parametrize(
        ("query", "counts"),
        [
            ("What is my preferred language?", (4, 1, 0)),
            ("我上次执行了什么命令？", (2, 3, 0)),
            ("How did we ship cobalt last time?", (2, 3, 0)),
            ("What happened yesterday?", (2, 3, 0)),
            ("旧项目之前的负责人是谁？", (2, 3, 0)),
            ("Summarize the project history", (2, 2, 1)),
        ],
    )
    def test_preferred_slots(self, query: str, counts: tuple[int, ...]) -> None:
        from octop_memory.pipeline.recall.adaptive import intent_for
        from octop_memory.pipeline.recall.parser import parse_query

        intent = intent_for(parse_query(query))
        assert tuple(intent.targets.count(k) for k in ("atom", "raw", "page_headline")) == counts
        assert len(intent.targets) == sum(counts)

    def test_search_never_reads_diary_or_changes_care_input(self, backend: Any) -> None:
        from unittest.mock import patch

        from octop_memory import MemoryService

        backend.save_raw(_make_raw(content="cobalt manual and deployment notes"))
        backend.save_episode(_make_episode(summary="cobalt interview and project history"))
        memory = Memory(namespace=backend._ns, backend=backend)
        svc = MemoryService(memory, config={"recall": {"raw_policy": "adaptive"}})
        since = _now() - timedelta(days=7)
        before = memory.list_episodes(after=since, limit=200)
        assert len(before) == 1
        with (
            patch.object(memory, "list_episodes") as recent,
            patch.object(memory, "search_episodes") as search,
            patch.object(memory, "get_episode") as read,
        ):
            for question in (
                "我最近几次面试情况怎么样？",
                "你还记得我和老板上次发生的矛盾吗？",
                "What happened to me yesterday?",
                "我上周为什么心情不好？",
                "帮我回忆一下我上次发版之后为什么焦虑？",
                "How did I feel after the deployment?",
                "How did I feel after the interview?",
                "I am building an interview practice app. What features should I add?",
                "What happened yesterday?",
                "How did we ship cobalt last time?",
                "上次蓝莓项目是怎么发布的",
                "我上次的面试记录保存在哪个路径？",
                "What was my cobalt interview command?",
                'Which cobalt menu is named "my mood"?',
                "Summarize my cobalt project history",
                "What are the steps for an interview?",
                "Show me the interview steps",
                "帮我总结一下旅行项目的进度",
                "我如何准备面试",
                "How did I deploy my interview app?",
                "Tell me about emotions",
                "告诉我面试的问题",
                "我老婆叫什么名字？",
            ):
                hits = svc.search(question)["hits"]
                assert all(h["layer"] != "episode" and not h["path"].startswith("episode/") for h in hits)
                assert not svc.recall(question).snippets
            recent.assert_not_called()
            search.assert_not_called()
            read.assert_not_called()
        assert memory.list_episodes(after=since, limit=200) == before
        assert memory.get_episode(before[0].id) == before[0]
        assert memory.search_episodes("interview") == before

    def test_diary_only_words_do_not_trigger_personal_or_technical_search(self, backend: Any) -> None:
        from octop_memory import MemoryService

        raw = _make_raw(content="蓝莓公司二轮技术考核时心跳特别快，答错了一题。")
        backend.save_raw(raw)
        backend.save_episode(_make_episode(summary="用户面试时很紧张", verbatim_quote=raw.content))
        memory = Memory(namespace=backend._ns, backend=backend)
        svc = MemoryService(memory, config={"recall": {"raw_policy": "adaptive"}})
        for query in ("我上次面试是什么感受？", "我打算做一个面试练习工具，推荐一些功能", "我在面试别人时要注意什么？"):
            for corpus in ("all", "memory", "evidence"):
                hits = svc.search(query, corpus=corpus, thread_id="new", session_id="new")["hits"]
                assert all(
                    h["layer"] == "raw" and h["source_id"] == raw.id and "面试" not in h["snippet"] for h in hits
                )
        assert [ep.id for ep in memory.search_episodes("面试")] == ["ep-1"]


class TestRawEventParity:
    def test_long_raw_window_search_keeps_source_and_policies(self, backend: Any) -> None:
        from octop_memory import MemoryService
        from octop_memory.pipeline.recall import recall_multi_source

        image = json.dumps({"type": "image", "base64": "hiddenasset " * 200})
        page = image + "\n" + "navigation row with common text\n" * 870 + "menu cobaltquartz finalvalue\n"
        backend.save_raw_batch(
            [
                _make_raw(id="page", content=page, event_type="tool_result", payload={"role": "tool"}),
                _make_raw(id="small", content="a short navigation row"),
            ]
        )
        backend.save_raw(_make_raw(id="other", content="word " * 500 + "更换生产部署方案结束"))
        windows = backend.search_raw_windows(["cobaltquartz"], limit=5)
        assert len(windows) == 1 and windows[0][0] == "page" and windows[0][1] > 20000
        assert backend.search_raw_windows(["small", "hiddenasset"], limit=5) == []
        assert backend.search_raw_windows(["部署方案"], limit=5)[0][0] == "other"
        memory = Memory(namespace=backend._ns, backend=backend)
        service = MemoryService(memory, config={"recall": {"raw_policy": "always"}})
        [hit] = service.search("navigation cobaltquartz finalvalue", max_results=1)["hits"]
        assert hit["source_id"] == "page" and "cobaltquartz finalvalue" in hit["snippet"]
        assert len(hit["snippet"]) <= 900
        assert "hiddenasset" not in hit["snippet"]
        assert memory.search_raw("cobaltquartz")[0].content == page
        assert memory.get_raw("page").content == page
        snippet = recall_multi_source(memory, "cobaltquartz", sources=("raw",)).snippets[0].text
        assert "cobaltquartz" in snippet and snippet.startswith("…") and len(snippet) <= 200
        assert not service.search("cobaltquartz", thread_id="thr-1")["hits"]
        assert not service.recall("cobaltquartz").snippets
        assert not MemoryService(memory, config={"recall": {"raw_policy": "never"}}).search("cobaltquartz")["hits"]

    def test_raw_window_phrase_overlap_and_unwindowed_competition(self, backend: Any) -> None:
        from octop_memory import MemoryService

        page = "z" * 890 + " copper widget active" + " x" * 100
        backend.save_raw(_make_raw(id="page", content=page))
        backend.save_raw(_make_raw(id="short", content="copper widget status"))
        service = MemoryService(Memory(namespace=backend._ns, backend=backend))
        hits = service.search("Which “copper widget” was active?")["hits"]
        assert hits[0]["source_id"] == "page"
        assert "copper widget active" in hits[0]["snippet"]
        assert {h["source_id"] for h in hits} == {"page", "short"}
        assert len(hits) == 2

    def test_raw_window_backfill_rollbacks_and_deletion(self, backend: Any) -> None:
        page = "abc " * 900 + "plumcheck"
        with pytest.raises(RuntimeError, match="rolled back"), backend.transaction():
            backend.save_raw(_make_raw(id="discard", content=page))
            assert backend.search_raw_windows(["plumcheck"], limit=5)
            raise RuntimeError("rolled back")
        assert not backend.search_raw_windows(["plumcheck"], limit=5)
        backend.save_raw(_make_raw(id="kept", content=page))
        before = backend.search_raw_windows(["plumcheck"], limit=5)
        assert before
        # Simulate an archive written by the previous release.
        if isinstance(backend, SqliteMemoryBackend):
            with backend._conn:
                backend._conn.execute(f"DELETE FROM {backend._ns}_raw_windows")
        else:
            with backend._cursor() as cur:
                cur.execute("DELETE FROM raw_windows WHERE namespace=%s", (backend._ns,))
        assert not backend.search_raw_windows(["plumcheck"], limit=5)
        assert backend.upgrade_search_index()
        assert not backend.upgrade_search_index()
        assert backend.search_raw_windows(["plumcheck"], limit=5) == before
        assert backend.delete_raw_before(_now() + timedelta(days=1)) == 1
        assert not backend.search_raw_windows(["plumcheck"], limit=5)
        backend.save_raw(_make_raw(id="kept", content="unrelated new content"))
        assert not backend.search_raw_windows(["plumcheck"], limit=5)

    def test_round_trip_preserves_every_field(self, backend: Any) -> None:
        event = _make_raw()
        backend.save_raw(event)

        loaded = backend.get_raw("raw-1")
        assert loaded is not None
        assert loaded.host == "openclaw"
        assert loaded.session_id == "sess-1"
        assert loaded.thread_id == "thr-1"
        assert loaded.user == "alice"
        assert loaded.event_type == "user_message"
        assert loaded.content == event.content
        assert loaded.payload == {"role": "user"}
        # Timestamps must come back timezone-aware on both backends.
        assert loaded.timestamp.tzinfo is not None

    def test_get_missing_returns_none(self, backend: Any) -> None:
        assert backend.get_raw("nope") is None

    def test_batch_insert(self, backend: Any) -> None:
        backend.save_raw_batch([_make_raw(id=f"raw-{i}") for i in range(5)])
        assert len(backend.list_raw(limit=100)) == 5

    def test_optional_columns_round_trip_as_none(self, backend: Any) -> None:
        backend.save_raw(_make_raw(session_id=None, thread_id=None, user=None, payload={}))
        loaded = backend.get_raw("raw-1")
        assert loaded is not None
        assert loaded.session_id is None
        assert loaded.thread_id is None
        assert loaded.user is None
        assert loaded.payload == {}

    @pytest.mark.parametrize(
        ("kwargs", "expected"),
        [
            ({"host": "hermes"}, {"raw-b"}),
            ({"session_id": "s-a"}, {"raw-a"}),
            ({"thread_id": "t-b"}, {"raw-b"}),
            ({"user": "bob"}, {"raw-b"}),
            ({"event_type": "assistant_message"}, {"raw-b"}),
        ],
    )
    def test_list_filters(self, backend: Any, kwargs: dict[str, Any], expected: set[str]) -> None:
        backend.save_raw(
            _make_raw(
                id="raw-a",
                host="openclaw",
                session_id="s-a",
                thread_id="t-a",
                user="alice",
                event_type="user_message",
            )
        )
        backend.save_raw(
            _make_raw(
                id="raw-b",
                host="hermes",
                session_id="s-b",
                thread_id="t-b",
                user="bob",
                event_type="assistant_message",
            )
        )
        assert {e.id for e in backend.list_raw(**kwargs)} == expected

    def test_list_time_window_and_ordering(self, backend: Any) -> None:
        old, new = _now() - timedelta(days=2), _now()
        backend.save_raw(_make_raw(id="old", timestamp=old))
        backend.save_raw(_make_raw(id="new", timestamp=new))

        # Ordered newest-first.
        assert [e.id for e in backend.list_raw()] == ["new", "old"]
        cutoff = _now() - timedelta(days=1)
        assert [e.id for e in backend.list_raw(after=cutoff)] == ["new"]
        assert [e.id for e in backend.list_raw(before=cutoff)] == ["old"]

    def test_search_matches_content(self, backend: Any) -> None:
        backend.save_raw(_make_raw(id="hit", content="kubernetes rollout notes"))
        backend.save_raw(_make_raw(id="miss", content="grocery shopping list"))
        assert {e.id for e in backend.search_raw("kubernetes")} == {"hit"}

    def test_raw_image_search_indexes_and_ranks_only_caption_text(self, backend: Any) -> None:
        from octop_memory import Memory, MemoryService

        image = json.dumps(
            {
                "type": "image_url",
                "workspace_path": "inbound/payloadonly.png",
                "image_url": {"url": "data:image/png;base64,encodedpayload"},
            }
        )
        pure_image = f"User sent an image.\n{image}\n[image]"
        caption = "rolloutmemo deployment checklist"
        mixed = f"{image}\nUser sent an image.\n{caption}"
        backend.save_raw(_make_raw(id="mixed", content=mixed))
        backend.save_raw_batch(
            [
                _make_raw(id="pure", content=pure_image),
                _make_raw(id="placeholder", content="用户发送了图片。"),
                _make_raw(id="other-caption", content='Different notes\n{"base64":"rolloutmemo","type":"image"}'),
                _make_raw(id="unrelated-json", content='{"type":"image","description":"jsonexample"}'),
            ]
        )

        assert backend.search_raw("workspace_path") == []
        assert backend.search_raw("encodedpayload") == []
        assert backend.search_raw("User sent an image") == []
        assert [event.id for event in backend.search_raw("jsonexample")] == ["unrelated-json"]
        assert [event.id for event in backend.search_raw("rolloutmemo", limit=1)] == ["mixed"]
        assert [event.id for event in backend.search_raw("rolloutmemo")] == ["mixed"]

        memory = Memory(namespace="raw_image", backend=backend)
        service = MemoryService(memory, config={"recall": {"raw_policy": "always"}})
        assert not service.search("encodedpayload")["hits"]
        [hit] = service.search("rolloutmemo", max_results=1)["hits"]
        assert hit["source_id"] == "mixed"
        assert hit["snippet"] == caption
        assert mixed in service.get(hit["path"])["excerpt"]
        assert memory.get_raw("pure").content == pure_image

    def test_delete_before_returns_count(self, backend: Any) -> None:
        backend.save_raw(_make_raw(id="old", timestamp=_now() - timedelta(days=5)))
        backend.save_raw(_make_raw(id="new", timestamp=_now()))

        deleted = backend.delete_raw_before(_now() - timedelta(days=1))
        assert deleted == 1
        assert {e.id for e in backend.list_raw()} == {"new"}

    def test_get_by_ids_skips_unknown(self, backend: Any) -> None:
        backend.save_raw(_make_raw(id="raw-a"))
        backend.save_raw(_make_raw(id="raw-b"))
        got = backend.get_raw_events_by_ids(["raw-a", "raw-b", "ghost"])
        assert {e.id for e in got} == {"raw-a", "raw-b"}

    def test_get_by_ids_empty_input(self, backend: Any) -> None:
        assert backend.get_raw_events_by_ids([]) == []


# ---------------------------------------------------------------------------
# L1 candidates
# ---------------------------------------------------------------------------


class TestPromotionMetering:
    def test_mixed_batch_counts_an_inconclusive_lookup_only_once(self, backend: Any) -> None:
        from octop_memory.pipeline.promotion.llm_hook import ModelEscalationHook
        from octop_memory.ports.llm import MockLLMClient

        memory = Memory(namespace="metering", backend=backend)
        batch = []
        # The new second owner and the possible contradiction each use
        # one call. The duplicate never calls the model. The reply has
        # no contradiction verdict, so the last claim stays in review.
        for i, (owner, fact) in enumerate(
            [
                ("Green", "Green uses SQLite."),
                ("Blue", "项目用 PostgreSQL"),
                ("Blue", "项目用 PostgreSQL"),
                ("Blue", "项目不用 PostgreSQL"),
            ]
        ):
            ev = memory.add_raw(fact, event_type="user_message", session_id="s")
            batch.append(
                _make_candidate(
                    id=f"claim-{i}",
                    subject_name=owner,
                    assertion=fact,
                    verbatim_quote=fact,
                    quote_event_id=ev.id,
                    raw_event_ids=[ev.id],
                    session_id="s",
                )
            )
        memory.add_candidates(batch)
        client = MockLLMClient(default_response='{"entity_id": null}')
        result = memory.promote_candidates(batch, llm_hook=ModelEscalationHook(client))
        assert (result.promoted, result.merged, result.conflicts) == (2, 1, 1)
        assert len(memory.list_atoms()) == 2
        assert result.llm_calls == len(client.calls) == 2
        assert [item.outcome.llm_calls for item in result.decisions] == [0, 1, 0, 1]


class TestCandidateParity:
    def test_round_trip(self, backend: Any) -> None:
        backend.save_candidate(_make_candidate())
        loaded = backend.get_candidate("cand-1")
        assert loaded is not None
        assert loaded.assertion == "ship augment mode before replace mode"
        assert loaded.raw_event_ids == ["raw-1"]
        assert loaded.session_id == "sess-1"
        assert loaded.status == "pending"
        assert loaded.decided_at is None
        assert loaded.payload == {}

    def test_duplicate_id_raises(self, backend: Any) -> None:
        backend.save_candidate(_make_candidate())
        with pytest.raises(_expect_duplicate(backend)):
            backend.save_candidate(_make_candidate())
        _recover(backend)

    def test_list_filters(self, backend: Any) -> None:
        backend.save_candidate(_make_candidate(id="c1", status="pending", session_id="s1"))
        backend.save_candidate(_make_candidate(id="c2", status="promoted", session_id="s2"))
        backend.save_candidate(_make_candidate(id="c3", status="pending", target_entity_id="ent-X"))

        assert {c.id for c in backend.list_candidates(status="pending")} == {"c1", "c3"}
        assert {c.id for c in backend.list_candidates(session_id="s2")} == {"c2"}
        assert {c.id for c in backend.list_candidates(target_entity_id="ent-X")} == {"c3"}

    def test_update_status_writes_decision_fields(self, backend: Any) -> None:
        backend.save_candidate(_make_candidate())
        when = _now()
        ok = backend.update_candidate_status(
            "cand-1",
            status="promoted",
            decided_by="user",
            decided_at=when,
            target_entity_id="ent-9",
            promotion_reason="reviewed",
        )
        assert ok is True

        loaded = backend.get_candidate("cand-1")
        assert loaded is not None
        assert loaded.status == "promoted"
        assert loaded.decided_by == "user"
        assert loaded.decided_at is not None
        assert loaded.target_entity_id == "ent-9"
        assert loaded.promotion_reason == "reviewed"

    def test_update_status_missing_returns_false(self, backend: Any) -> None:
        assert backend.update_candidate_status("ghost", status="promoted") is False

    def test_update_status_leaves_target_entity_untouched_when_unset(self, backend: Any) -> None:
        backend.save_candidate(_make_candidate(target_entity_id="ent-keep"))
        backend.update_candidate_status("cand-1", status="rejected")
        loaded = backend.get_candidate("cand-1")
        assert loaded is not None
        assert loaded.target_entity_id == "ent-keep"

    def test_search_matches_assertion(self, backend: Any) -> None:
        backend.save_candidate(_make_candidate(id="hit", assertion="migrate storage to postgres"))
        backend.save_candidate(_make_candidate(id="miss", assertion="buy more coffee"))
        assert {c.id for c in backend.search_candidates("postgres")} == {"hit"}

    def test_find_duplicate_only_matches_promoted(self, backend: Any) -> None:
        cand = _make_candidate(status="pending")
        backend.save_candidate(cand)
        # Identical `pending` content must not count, or a re-extract would
        # silently drop it.
        assert backend.find_duplicate_candidate(cand.assertion, ["raw-1"], cand.subject_name) is False

        backend.update_candidate_status("cand-1", status="promoted")
        assert backend.find_duplicate_candidate(cand.assertion, ["raw-1"], cand.subject_name) is True

    def test_find_duplicate_needs_the_same_raw_event_set(self, backend: Any) -> None:
        cand = _make_candidate(status="promoted", raw_event_ids=["raw-1", "raw-2"])
        backend.save_candidate(cand)

        assert backend.find_duplicate_candidate(cand.assertion, ["raw-1", "raw-2"], cand.subject_name) is True
        # A subset is a different provenance, so not a duplicate.
        assert backend.find_duplicate_candidate(cand.assertion, ["raw-1"], cand.subject_name) is False

    def test_find_duplicate_with_no_raw_ids_is_false(self, backend: Any) -> None:
        backend.save_candidate(_make_candidate(status="promoted"))
        assert backend.find_duplicate_candidate("ship augment mode before replace mode", [], "Octop Memory") is False


# ---------------------------------------------------------------------------
# L2 atoms
# ---------------------------------------------------------------------------


class TestAtomParity:
    def test_round_trip(self, backend: Any) -> None:
        backend.save_atom(_make_atom())
        loaded = backend.get_atom("atom-1")
        assert loaded is not None
        assert loaded.entity_id == "ent-1"
        assert loaded.search_terms == ["augment", "replace"]
        assert loaded.superseded_by is None
        assert loaded.deprecated_at is None
        assert loaded.occurred_at.tzinfo is not None

    def test_duplicate_id_raises(self, backend: Any) -> None:
        backend.save_atom(_make_atom())
        with pytest.raises(_expect_duplicate(backend)):
            backend.save_atom(_make_atom())
        _recover(backend)

    def test_list_filters_entity_and_importance(self, backend: Any) -> None:
        backend.save_atom(_make_atom(id="a1", entity_id="ent-1", importance="high"))
        backend.save_atom(_make_atom(id="a2", entity_id="ent-2", importance="low"))

        assert {a.id for a in backend.list_atoms(entity_id="ent-1")} == {"a1"}
        assert {a.id for a in backend.list_atoms(importance="low")} == {"a2"}

    def test_supersede_hides_atom_until_asked(self, backend: Any) -> None:
        backend.save_atom(_make_atom(id="old"))
        backend.save_atom(_make_atom(id="new"))
        assert backend.supersede_atom("old", new_atom_id="new", deprecated_at=_now()) is True

        assert {a.id for a in backend.list_atoms()} == {"new"}
        assert {a.id for a in backend.list_atoms(include_deprecated=True)} == {"old", "new"}

        old = backend.get_atom("old")
        assert old is not None
        assert old.superseded_by == "new"
        assert old.deprecated_at is not None

    def test_supersede_missing_returns_false(self, backend: Any) -> None:
        assert backend.supersede_atom("ghost", new_atom_id="x", deprecated_at=_now()) is False

    def test_deprecate_without_replacement(self, backend: Any) -> None:
        backend.save_atom(_make_atom())
        assert backend.deprecate_atom("atom-1", deprecated_at=_now()) is True

        loaded = backend.get_atom("atom-1")
        assert loaded is not None
        assert loaded.deprecated_at is not None
        assert loaded.superseded_by is None
        assert backend.list_atoms() == []

    def test_deprecate_missing_returns_false(self, backend: Any) -> None:
        assert backend.deprecate_atom("ghost", deprecated_at=_now()) is False

    def test_search_excludes_deprecated_by_default(self, backend: Any) -> None:
        backend.save_atom(_make_atom(id="a1", search_terms=["zzmarker"]))
        backend.save_atom(_make_atom(id="a2", search_terms=["zzmarker"]))
        backend.supersede_atom("a1", new_atom_id="a2", deprecated_at=_now())

        assert {a.id for a in backend.search_atoms("zzmarker")} == {"a2"}
        both = backend.search_atoms("zzmarker", include_deprecated=True)
        assert {a.id for a in both} == {"a1", "a2"}

    def test_find_by_signature(self, backend: Any) -> None:
        atom = _make_atom()
        backend.save_atom(atom)
        hit = backend.find_atom_by_signature(normalize_alias(atom.assertion))
        assert hit is not None
        assert hit.id == "atom-1"
        assert backend.find_atom_by_signature("no such signature") is None

    def test_time_range_search(self, backend: Any) -> None:
        old, new = _now() - timedelta(days=10), _now()
        backend.save_atom(_make_atom(id="old", occurred_at=old))
        backend.save_atom(_make_atom(id="new", occurred_at=new, assertion="a different fact"))

        window = backend.search_atoms_by_time_range(start=_now() - timedelta(days=1), end=_now() + timedelta(minutes=1))
        assert [a.id for a in window] == ["new"]

        scoped = backend.search_atoms_by_time_range(
            start=_now() - timedelta(days=30),
            end=_now() + timedelta(minutes=1),
            entity_id="ent-1",
        )
        # Ordered occurred_at DESC.
        assert [a.id for a in scoped] == ["new", "old"]

    def test_migrate_atoms_to_entity(self, backend: Any) -> None:
        backend.save_atom(_make_atom(id="a1", entity_id="src", assertion="fact one"))
        backend.save_atom(_make_atom(id="a2", entity_id="src", assertion="fact two"))

        moved = backend.migrate_atoms_to_entity("src", "dst")
        assert moved == 2
        assert {a.id for a in backend.list_atoms(entity_id="dst")} == {"a1", "a2"}
        assert backend.list_atoms(entity_id="src") == []

    def test_migrate_deduplicates_colliding_assertions(self, backend: Any) -> None:
        backend.save_atom(_make_atom(id="keeper", entity_id="dst", assertion="same fact"))
        backend.save_atom(_make_atom(id="dupe", entity_id="src", assertion="same fact"))

        backend.migrate_atoms_to_entity("src", "dst")
        dupe = backend.get_atom("dupe")
        assert dupe is not None
        assert dupe.deprecated_at is not None
        assert dupe.superseded_by == "keeper"


# ---------------------------------------------------------------------------
# L3 entities + aliases
# ---------------------------------------------------------------------------


class TestEntityParity:
    def test_round_trip(self, backend: Any) -> None:
        backend.save_entity(_make_entity())
        loaded = backend.get_entity("ent-1")
        assert loaded is not None
        assert loaded.canonical_name == "Octop Memory"
        assert loaded.aliases == ["LCM"]
        assert loaded.atom_count == 0
        assert loaded.last_promoted_at is None

    def test_find_by_name_is_case_insensitive(self, backend: Any) -> None:
        backend.save_entity(_make_entity())
        hit = backend.find_entity_by_name("octop memory")
        assert hit is not None
        assert hit.id == "ent-1"

    def test_find_by_name_honours_type_filter(self, backend: Any) -> None:
        backend.save_entity(_make_entity(id="proj", entity_type="Project", canonical_name="Foo"))
        backend.save_entity(_make_entity(id="task", entity_type="Task", canonical_name="Foo"))

        proj = backend.find_entity_by_name("Foo", entity_type="Project")
        assert proj is not None
        assert proj.id == "proj"

    def test_list_filters_by_type(self, backend: Any) -> None:
        backend.save_entity(_make_entity(id="proj", entity_type="Project", canonical_name="A"))
        backend.save_entity(_make_entity(id="task", entity_type="Task", canonical_name="B"))
        assert {e.id for e in backend.list_entities(entity_type="Task")} == {"task"}

    def test_bump_atom_count_up_and_down(self, backend: Any) -> None:
        backend.save_entity(_make_entity(atom_count=5))
        when = _now()
        assert backend.bump_entity_atom_count("ent-1", delta=2, last_promoted_at=when) is True
        loaded = backend.get_entity("ent-1")
        assert loaded is not None
        assert loaded.atom_count == 7
        assert loaded.last_promoted_at is not None

        backend.bump_entity_atom_count("ent-1", delta=-3)
        loaded = backend.get_entity("ent-1")
        assert loaded is not None
        assert loaded.atom_count == 4

    def test_bump_missing_returns_false(self, backend: Any) -> None:
        assert backend.bump_entity_atom_count("ghost", delta=1) is False

    def test_rename_canonical_name(self, backend: Any) -> None:
        backend.save_entity(_make_entity())
        assert backend.update_entity_canonical_name("ent-1", "Octop Memory Core") is True
        loaded = backend.get_entity("ent-1")
        assert loaded is not None
        assert loaded.canonical_name == "Octop Memory Core"
        assert backend.update_entity_canonical_name("ghost", "X") is False


class TestAliasParity:
    def test_save_and_resolve(self, backend: Any) -> None:
        backend.save_entity(_make_entity())
        backend.save_alias(
            Alias(alias="lcm", entity_id="ent-1", entity_type="Project", created_by="rule", created_at=_now())
        )
        hit = backend.find_entity_by_alias("lcm")
        assert hit is not None
        assert hit.id == "ent-1"

    def test_resolve_unknown(self, backend: Any) -> None:
        assert backend.find_entity_by_alias("nope") is None

    def test_duplicate_alias_is_a_no_op(self, backend: Any) -> None:
        backend.save_entity(_make_entity())
        alias = Alias(alias="lcm", entity_id="ent-1", entity_type="Project", created_by="rule", created_at=_now())
        backend.save_alias(alias)
        backend.save_alias(alias)
        assert len(backend.list_aliases(entity_id="ent-1")) == 1

    def test_created_by_is_preserved(self, backend: Any) -> None:
        backend.save_entity(_make_entity())
        backend.save_alias(
            Alias(alias="lcm", entity_id="ent-1", entity_type="Project", created_by="user", created_at=_now())
        )
        rows = backend.list_aliases(entity_id="ent-1")
        assert [r.created_by for r in rows] == ["user"]


# ---------------------------------------------------------------------------
# L3 entity pages
# ---------------------------------------------------------------------------


class TestPageRegenerationConcurrencyParity:
    def test_same_timestamp_invalidation_still_rejects_old_revision(self, backend: Any) -> None:
        page = _make_page(summary_markdown="keep", summary_version=3)
        backend.upsert_entity_page(page)
        before = backend.get_entity_page(page.entity_id)
        backend.mark_entity_page_dirty(page.entity_id, when=page.updated_at)
        backend.mark_entity_page_dirty(page.entity_id, when=page.updated_at)
        current = backend.get_entity_page(page.entity_id)
        assert current.mutation_version == before.mutation_version + 2
        assert current.summary_version == before.summary_version
        assert current.updated_at == before.updated_at
        assert not backend.apply_entity_page_regen(
            page.entity_id,
            summary_markdown="stale",
            headline="stale",
            topics=[],
            when=_now(),
            expected_mutation_version=before.mutation_version,
        )
        assert not backend.record_entity_page_regen_failure(
            page.entity_id, when=_now(), expected_mutation_version=before.mutation_version
        )
        assert backend.get_entity_page(page.entity_id) == current

    def test_only_one_connection_can_commit_the_same_revision(self, backend: Any) -> None:
        from concurrent.futures import ThreadPoolExecutor

        backend.upsert_entity_page(_make_page())
        before = backend.get_entity_page("ent-1")
        if isinstance(backend, SqliteMemoryBackend):
            peer = SqliteMemoryBackend(namespace=backend._ns, db_path=backend._db_path)
        else:
            from octop_memory.storage.backends.postgres import PostgresMemoryBackend

            peer = PostgresMemoryBackend(namespace=backend._ns, dsn=PG_DSN)
        barrier = threading.Barrier(2)

        def commit(connection: Any, body: str) -> bool:
            barrier.wait(timeout=10)
            return connection.apply_entity_page_regen(
                "ent-1",
                summary_markdown=body,
                headline=body,
                topics=[],
                when=_now(),
                expected_mutation_version=before.mutation_version,
            )

        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(commit, backend, "first")
                second = pool.submit(commit, peer, "second")
                results = [first.result(timeout=15), second.result(timeout=15)]
            assert sorted(results) == [False, True]
            page = backend.get_entity_page("ent-1")
            assert page.summary_markdown == ("first" if results[0] else "second")
            assert page.summary_version == before.summary_version + 1
            assert page.mutation_version == before.mutation_version + 1
        finally:
            peer.close()

    def test_existing_pages_migrate_without_losing_content(self, backend: Any) -> None:
        backend.upsert_entity_page(_make_page(summary_markdown="keep notes", summary_version=3))
        # Dedicated test stores only: recreate the pre-fix table shape,
        # then exercise the same migration used when opening an old store.
        if isinstance(backend, SqliteMemoryBackend):
            backend._conn.execute(f"ALTER TABLE {backend._ns}_entity_pages DROP COLUMN mutation_version")
            backend._conn.commit()
            backend._migrate_schema()
            backend._migrate_schema()
        else:
            with backend._cursor() as cur:
                cur.execute("ALTER TABLE entity_pages DROP COLUMN mutation_version")
            with backend._connection():
                backend._init_schema()
                backend._init_schema()
        page = backend.get_entity_page("ent-1")
        assert page.summary_markdown == "keep notes"
        assert page.summary_version == 3
        assert page.mutation_version == 0
        assert backend.apply_entity_page_regen(
            "ent-1",
            summary_markdown="new",
            headline="new",
            topics=[],
            when=_now(),
            expected_mutation_version=0,
        )

    @pytest.mark.parametrize("change", ["user_edit", "atom", "regeneration", "upsert"])
    def test_stale_output_cannot_replace_a_changed_page(self, backend: Any, change: str) -> None:
        from octop_memory import Memory
        from octop_memory.pipeline.page import regenerate_page
        from octop_memory.ports.llm.mock import MockLLMClient

        memory = Memory(namespace="page_race", backend=backend)
        _, entity, _ = memory.create_atom("Atlas uses SQLite", entity_name="Atlas", entity_type="Project")
        memory.apply_entity_page_user_edit(entity.id, summary_markdown="old body\n\n## My Notes\nOLD NOTE")
        response = json.dumps({"headline": "stale headline", "summary_markdown": "stale body", "topics": []})
        expected: list[EntityPage] = []
        success_journals: list[int] = []

        class InterleavingModel:
            def call_llm(self, prompt: str, **kwargs: Any) -> str:
                if change == "user_edit":
                    memory.apply_entity_page_user_edit(entity.id, summary_markdown="new body\n\n## My Notes\nNEW NOTE")
                elif change == "atom":
                    memory.create_atom("Atlas deploys on Monday", entity_id=entity.id)
                elif change == "regeneration":
                    newer = json.dumps({"headline": "newer", "summary_markdown": "newer body", "topics": []})
                    assert regenerate_page(memory, entity.id, llm=MockLLMClient(default_response=newer)).success
                else:
                    page = memory.get_entity_page(entity.id)
                    assert page is not None
                    page.summary_markdown = "upserted body\n\n## My Notes\nNEW NOTE"
                    memory.upsert_entity_page(page)
                page = memory.get_entity_page(entity.id)
                assert page is not None
                expected.append(page)
                success_journals.append(len(memory.list_journal(action="page_regen")))
                return response

        result = regenerate_page(memory, entity.id, llm=InterleavingModel())

        assert result.success is False
        assert result.reason == "stale_snapshot"
        assert memory.get_entity_page(entity.id) == expected[0]
        assert len(memory.list_journal(action="page_regen")) == success_journals[0]
        assert memory.list_journal(action="page_regen_failed")[0].note == "stale_snapshot"
        # Retry uses the latest notes and facts, instead of losing the newer write.
        retry = regenerate_page(memory, entity.id, llm=MockLLMClient(default_response=response))
        assert retry.success
        if change in {"user_edit", "upsert"}:
            assert "NEW NOTE" in retry.summary_markdown

    @pytest.mark.parametrize("failure_response", ["invalid json", None])
    def test_earlier_failure_does_not_invalidate_good_output(self, backend: Any, failure_response: str | None) -> None:
        from octop_memory import Memory
        from octop_memory.pipeline.page import regenerate_page
        from octop_memory.ports.llm.mock import MockLLMClient

        memory = Memory(namespace="page_race", backend=backend)
        _, entity, _ = memory.create_atom("Atlas uses SQLite", entity_name="Atlas", entity_type="Project")
        memory.apply_entity_page_user_edit(entity.id, summary_markdown="old body\n\n## My Notes\nKEEP ME")
        before = memory.get_entity_page(entity.id)
        failed_pages: list[EntityPage] = []
        good = json.dumps({"headline": "valid", "summary_markdown": "Atlas uses SQLite", "topics": []})

        class SlowerGoodModel:
            def call_llm(self, prompt: str, **kwargs: Any) -> str:
                failed = regenerate_page(
                    memory,
                    entity.id,
                    llm=MockLLMClient(default_response=failure_response, raise_on_call=failure_response is None),
                )
                assert not failed.success
                page = memory.get_entity_page(entity.id)
                assert page is not None
                failed_pages.append(page)
                return good

        result = regenerate_page(memory, entity.id, llm=SlowerGoodModel())

        assert result.success
        assert failed_pages[0].regen_attempt_count == 1
        assert failed_pages[0].mutation_version == before.mutation_version
        page = memory.get_entity_page(entity.id)
        assert page is not None
        assert not page.dirty and page.regen_attempt_count == 0
        assert "KEEP ME" in page.summary_markdown and "Atlas uses SQLite" in page.summary_markdown
        assert page.summary_version == before.summary_version + 1
        assert page.mutation_version == before.mutation_version + 1

    @pytest.mark.parametrize("response", ["invalid json", None])
    def test_late_failure_does_not_dirty_a_newer_success(self, backend: Any, response: str | None) -> None:
        from octop_memory import Memory
        from octop_memory.pipeline.page import regenerate_page
        from octop_memory.ports.llm._protocol import LLMClientError
        from octop_memory.ports.llm.mock import MockLLMClient

        memory = Memory(namespace="page_race", backend=backend)
        _, entity, _ = memory.create_atom("Atlas uses SQLite", entity_name="Atlas", entity_type="Project")
        good = json.dumps({"headline": "newer", "summary_markdown": "newer body", "topics": []})
        expected: list[EntityPage] = []

        class LateFailureModel:
            def call_llm(self, prompt: str, **kwargs: Any) -> str:
                assert regenerate_page(memory, entity.id, llm=MockLLMClient(default_response=good)).success
                page = memory.get_entity_page(entity.id)
                assert page is not None
                expected.append(page)
                if response is None:
                    raise LLMClientError("late model failure")
                return response

        result = regenerate_page(memory, entity.id, llm=LateFailureModel())
        assert not result.success
        assert memory.get_entity_page(entity.id) == expected[0]
        assert not expected[0].dirty


class TestEntityPageParity:
    def test_upsert_replaces_in_place(self, backend: Any) -> None:
        backend.upsert_entity_page(_make_page())
        backend.upsert_entity_page(_make_page(headline="updated headline", summary_version=2))

        page = backend.get_entity_page("ent-1")
        assert page is not None
        assert page.headline == "updated headline"
        assert page.summary_version == 2
        assert len(backend.list_dirty_entity_pages()) == 1

    def test_get_missing_returns_none(self, backend: Any) -> None:
        assert backend.get_entity_page("ghost") is None

    def test_mark_dirty_creates_stub_when_absent(self, backend: Any) -> None:
        backend.mark_entity_page_dirty("ent-new", when=_now())
        page = backend.get_entity_page("ent-new")
        assert page is not None
        assert page.dirty is True
        assert page.summary_markdown == ""

    def test_regen_clears_dirty_and_bumps_version(self, backend: Any) -> None:
        backend.upsert_entity_page(_make_page())
        ok = backend.apply_entity_page_regen(
            "ent-1",
            summary_markdown="# new body",
            headline="new headline",
            topics=["a", "b"],
            when=_now(),
        )
        assert ok is True

        page = backend.get_entity_page("ent-1")
        assert page is not None
        assert page.dirty is False
        assert page.summary_markdown == "# new body"
        assert page.topics == ["a", "b"]
        assert page.summary_version == 2
        assert page.regen_attempt_count == 0
        assert page.last_regen_at is not None
        assert backend.list_dirty_entity_pages() == []

    def test_regen_failure_keeps_old_body_and_stays_dirty(self, backend: Any) -> None:
        backend.upsert_entity_page(_make_page())
        assert backend.record_entity_page_regen_failure("ent-1", when=_now()) is True

        page = backend.get_entity_page("ent-1")
        assert page is not None
        assert page.dirty is True
        assert page.regen_attempt_count == 1
        assert page.summary_markdown.startswith("# Octop Memory")
        assert page.summary_version == 1

    def test_user_edit_bumps_version_without_dirtying(self, backend: Any) -> None:
        backend.upsert_entity_page(_make_page(dirty=False))
        assert backend.apply_entity_page_user_edit("ent-1", summary_markdown="# mine", when=_now()) is True

        page = backend.get_entity_page("ent-1")
        assert page is not None
        assert page.summary_markdown == "# mine"
        assert page.dirty is False
        assert page.summary_version == 2
        assert page.last_user_edit_at is not None

    def test_page_mutations_on_missing_row_return_false(self, backend: Any) -> None:
        assert (
            backend.apply_entity_page_regen("ghost", summary_markdown="x", headline="y", topics=[], when=_now())
            is False
        )
        assert backend.record_entity_page_regen_failure("ghost", when=_now()) is False
        assert backend.apply_entity_page_user_edit("ghost", summary_markdown="x", when=_now()) is False


# ---------------------------------------------------------------------------
# M4 thread active-entity stack
# ---------------------------------------------------------------------------


class TestActiveEntityParity:
    def test_upsert_refreshes_rather_than_duplicates(self, backend: Any) -> None:
        first, second = _now() - timedelta(minutes=5), _now()
        backend.upsert_active_entity(ActiveEntity(thread_id="t1", entity_id="e1", last_seen_at=first))
        backend.upsert_active_entity(ActiveEntity(thread_id="t1", entity_id="e1", last_seen_at=second))

        rows = backend.list_active_entities("t1")
        assert len(rows) == 1
        assert rows[0].last_seen_at >= first

    def test_list_is_newest_first_and_thread_scoped(self, backend: Any) -> None:
        base = _now()
        backend.upsert_active_entity(
            ActiveEntity(thread_id="t1", entity_id="old", last_seen_at=base - timedelta(minutes=2))
        )
        backend.upsert_active_entity(ActiveEntity(thread_id="t1", entity_id="new", last_seen_at=base))
        backend.upsert_active_entity(ActiveEntity(thread_id="t2", entity_id="other", last_seen_at=base))

        assert [r.entity_id for r in backend.list_active_entities("t1")] == ["new", "old"]
        assert [r.entity_id for r in backend.list_active_entities("t2")] == ["other"]

    def test_evict_trims_to_keep(self, backend: Any) -> None:
        base = _now()
        for i in range(5):
            backend.upsert_active_entity(
                ActiveEntity(thread_id="t1", entity_id=f"e{i}", last_seen_at=base + timedelta(seconds=i))
            )
        removed = backend.evict_active_entities("t1", keep=2)
        assert removed == 3
        assert [r.entity_id for r in backend.list_active_entities("t1")] == ["e4", "e3"]

    def test_source_round_trips(self, backend: Any) -> None:
        backend.upsert_active_entity(
            ActiveEntity(thread_id="t1", entity_id="e1", last_seen_at=_now(), source="query_mention")
        )
        assert backend.list_active_entities("t1")[0].source == "query_mention"


# ---------------------------------------------------------------------------
# L4 journal + meta
# ---------------------------------------------------------------------------


def _make_journal(**overrides: Any) -> JournalEntry:
    base: dict[str, Any] = {
        "id": "j1",
        "timestamp": _now(),
        "action": "promote",
        "actor": "auto",
        "target_atom_id": "atom-1",
        "target_candidate_id": "cand-1",
        "after": {"id": "atom-1"},
        "note": "auto promotion",
    }
    base.update(overrides)
    return JournalEntry(**base)


class TestJournalParity:
    def test_append_and_round_trip_json_columns(self, backend: Any) -> None:
        backend.append_journal(_make_journal(before={"status": "pending"}))
        rows = backend.list_journal()
        assert len(rows) == 1
        assert rows[0].before == {"status": "pending"}
        assert rows[0].after == {"id": "atom-1"}
        assert rows[0].note == "auto promotion"

    def test_null_json_columns_stay_none(self, backend: Any) -> None:
        backend.append_journal(_make_journal(before=None, after=None))
        rows = backend.list_journal()
        assert rows[0].before is None
        assert rows[0].after is None

    def test_list_filters(self, backend: Any) -> None:
        backend.append_journal(_make_journal(id="j1", action="promote", target_entity_id="ent-1"))
        backend.append_journal(_make_journal(id="j2", action="reject", target_entity_id="ent-2"))

        assert {r.id for r in backend.list_journal(action="promote")} == {"j1"}
        assert {r.id for r in backend.list_journal(target_entity_id="ent-2")} == {"j2"}

    def test_delete_respects_actions_and_cutoff(self, backend: Any) -> None:
        old, new = _now() - timedelta(days=30), _now()
        backend.append_journal(_make_journal(id="stale", action="gc_raw", timestamp=old))
        backend.append_journal(_make_journal(id="fresh", action="gc_raw", timestamp=new))
        backend.append_journal(_make_journal(id="decision", action="promote", timestamp=old))

        cutoff = _now() - timedelta(days=14)
        dry = backend.delete_journal(actions=["gc_raw"], before=cutoff, limit=100, dry_run=True)
        assert dry == 1
        assert len(backend.list_journal()) == 3

        deleted = backend.delete_journal(actions=["gc_raw"], before=cutoff, limit=100)
        assert deleted == 1
        assert {r.id for r in backend.list_journal()} == {"fresh", "decision"}


class TestMetaParity:
    def test_missing_key_is_none(self, backend: Any) -> None:
        assert backend.get_meta("nope") is None

    def test_set_then_overwrite(self, backend: Any) -> None:
        backend.set_meta("k", "v1")
        assert backend.get_meta("k") == "v1"
        backend.set_meta("k", "v2")
        assert backend.get_meta("k") == "v2"


# ---------------------------------------------------------------------------
# M5 episodes + digests
# ---------------------------------------------------------------------------


class TestEpisodeParity:
    def test_han_terms_in_a_diary_entry(self, backend: Any) -> None:
        backend.save_episode(_make_episode(id="hit", summary="用户在蓝莓公司面试后感到开心"))
        backend.save_episode(_make_episode(id="miss", summary="用户和朋友吃了晚饭"))
        assert [ep.id for ep in backend.search_episodes("蓝莓公司")] == ["hit"]

    def test_round_trip(self, backend: Any) -> None:
        backend.save_episode(_make_episode())
        loaded = backend.get_episode("ep-1")
        assert loaded is not None
        assert loaded.emotion == "happy"
        assert loaded.intensity == 4
        assert loaded.people == ["teammate"]
        assert loaded.topics == ["work"]
        assert loaded.raw_event_ids == ["raw-1"]
        assert loaded.digest_ids == []
        assert loaded.session_id == "sess-1"

    def test_naive_timestamps_are_normalized_to_utc(self, backend: Any) -> None:
        backend.save_episode(
            _make_episode(
                occurred_at=datetime(2026, 6, 20, 22, 0),
                created_at=datetime(2026, 6, 20, 22, 1),
            )
        )

        loaded = backend.get_episode("ep-1")

        assert loaded is not None
        assert loaded.occurred_at == datetime(2026, 6, 20, 22, 0, tzinfo=UTC)
        assert loaded.created_at == datetime(2026, 6, 20, 22, 1, tzinfo=UTC)

    def test_duplicate_id_raises(self, backend: Any) -> None:
        backend.save_episode(_make_episode())
        with pytest.raises(_expect_duplicate(backend)):
            backend.save_episode(_make_episode())
        _recover(backend)

    def test_list_filters(self, backend: Any) -> None:
        backend.save_episode(_make_episode(id="e1", emotion="happy", session_id="s1"))
        backend.save_episode(_make_episode(id="e2", emotion="sad", session_id="s2"))

        assert {e.id for e in backend.list_episodes(emotion="sad")} == {"e2"}
        assert {e.id for e in backend.list_episodes(session_id="s1")} == {"e1"}

    def test_search_matches_summary(self, backend: Any) -> None:
        backend.save_episode(_make_episode(id="hit", summary="user celebrated the kubernetes launch"))
        backend.save_episode(_make_episode(id="miss", summary="user bought groceries"))
        assert {e.id for e in backend.search_episodes("kubernetes")} == {"hit"}

    def test_range_is_half_open_and_ascending(self, backend: Any) -> None:
        start = datetime(2026, 6, 1, tzinfo=UTC)
        backend.save_episode(_make_episode(id="inside-1", occurred_at=start + timedelta(days=1)))
        backend.save_episode(_make_episode(id="inside-2", occurred_at=start + timedelta(days=2)))
        backend.save_episode(_make_episode(id="on-end", occurred_at=start + timedelta(days=3)))

        got = backend.list_episodes_in_range(start=start, end=start + timedelta(days=3))
        assert [e.id for e in got] == ["inside-1", "inside-2"]


class TestDigestParity:
    def test_upsert_is_keyed_on_period(self, backend: Any) -> None:
        backend.upsert_digest(_make_digest())
        backend.upsert_digest(_make_digest(id="dig-2", markdown="rewritten"))

        got = backend.get_digest("weekly", "2026-W26")
        assert got is not None
        assert got.markdown == "rewritten"
        assert len(backend.list_digests()) == 1

    def test_get_missing_returns_none(self, backend: Any) -> None:
        assert backend.get_digest("weekly", "1999-W01") is None

    def test_list_filters_by_kind(self, backend: Any) -> None:
        backend.upsert_digest(_make_digest(id="w", period_kind="weekly", period_key="2026-W26"))
        backend.upsert_digest(_make_digest(id="m", period_kind="monthly", period_key="2026-06"))

        assert [d.period_key for d in backend.list_digests(period_kind="monthly")] == ["2026-06"]

    def test_episode_ids_round_trip(self, backend: Any) -> None:
        backend.upsert_digest(_make_digest(episode_ids=["ep-1", "ep-2"]))
        got = backend.get_digest("weekly", "2026-W26")
        assert got is not None
        assert got.episode_ids == ["ep-1", "ep-2"]


# ---------------------------------------------------------------------------
# Cross-cutting
# ---------------------------------------------------------------------------


class TestProtocolConformance:
    def test_backend_implements_every_protocol_method(self, backend: Any) -> None:
        """Neither backend inherits from ``MemoryBackend``, so nothing else
        checks that both actually implement it — a method added to one
        backend and forgotten on the other would otherwise only surface at
        runtime, on whichever install used the other backend.
        """
        from octop_memory.storage.backends import MemoryBackend

        assert isinstance(backend, MemoryBackend)

        declared = sorted(
            name for name, value in vars(MemoryBackend).items() if not name.startswith("_") and callable(value)
        )
        assert declared, "protocol introspection found no methods — the check would pass vacuously"
        assert [name for name in declared if not callable(getattr(backend, name, None))] == []


class TestCountStatsParity:
    def test_counts_reflect_rows(self, backend: Any) -> None:
        assert backend.count_stats()["raw_events"] == 0

        backend.save_raw(_make_raw())
        backend.save_atom(_make_atom())
        backend.save_entity(_make_entity())
        backend.mark_entity_page_dirty("ent-1", when=_now())

        stats = backend.count_stats()
        assert stats["raw_events"] == 1
        assert stats["atoms"] == 1
        assert stats["entities"] == 1
        assert stats["dirty_pages"] == 1


class TestTransactionParity:
    def test_commits_on_success(self, backend: Any) -> None:
        with backend.transaction():
            backend.save_raw(_make_raw(id="r1"))
            backend.save_raw(_make_raw(id="r2"))
        assert len(backend.list_raw()) == 2

    def test_rolls_back_on_exception(self, backend: Any) -> None:
        with pytest.raises(RuntimeError), backend.transaction():
            backend.save_raw(_make_raw(id="r1"))
            raise RuntimeError("boom")
        assert backend.list_raw() == []

    def test_is_reentrant(self, backend: Any) -> None:
        with backend.transaction(), backend.transaction():
            backend.save_raw(_make_raw(id="r1"))
        assert len(backend.list_raw()) == 1


class TestMemoryNodeParity:
    def test_leaf_projects_atom_assertion_into_content(self, backend: Any) -> None:
        atom = _make_atom()
        backend.save_atom(atom)
        backend.save_node(
            MemoryNode(
                id="node-leaf",
                parent_id=None,
                level="leaf",
                content="",
                topic=None,
                conversation_id=None,
                created_at=_now(),
                updated_at=_now(),
                atom_id="atom-1",
            )
        )
        node = backend.get_node("node-leaf")
        assert node is not None
        assert node.content == atom.assertion

    def test_lookup_by_atom_id(self, backend: Any) -> None:
        backend.save_atom(_make_atom())
        backend.save_node(
            MemoryNode(
                id="node-leaf",
                parent_id=None,
                level="leaf",
                content="",
                topic=None,
                conversation_id=None,
                created_at=_now(),
                updated_at=_now(),
                atom_id="atom-1",
            )
        )
        found = backend.get_node_by_atom_id("atom-1")
        assert found is not None
        assert found.id == "node-leaf"

    def test_delete_cascade_removes_children(self, backend: Any) -> None:
        backend.save_node(
            MemoryNode(
                id="root",
                parent_id=None,
                level="root",
                content="Global",
                topic=None,
                conversation_id=None,
                created_at=_now(),
                updated_at=_now(),
            )
        )
        backend.save_node(
            MemoryNode(
                id="branch",
                parent_id="root",
                level="branch",
                content="Work",
                topic=None,
                conversation_id=None,
                created_at=_now(),
                updated_at=_now(),
            )
        )
        assert backend.delete_node("root", cascade=True) is True
        assert backend.get_node("branch") is None


class TestEntityIdentityAndRecall:
    @pytest.mark.parametrize("case", ["wrong_id", "wrong_name", "wrong_quote", "blank_person"])
    def test_account_evidence_requires_consistent_speaker(self, backend: Any, case: str) -> None:
        from octop_memory.pipeline.promotion import PromotionWorker

        memory = Memory(namespace=backend._ns, backend=backend)
        speaker = {"name": "Casey" if case == "wrong_name" else "Robin", "entity_type": "User"}
        if case == "blank_person":
            speaker = {"name": "", "entity_type": "Person"}
        memory.add_raw_batch(
            [
                _make_raw(content="Robin plays piano.", payload={"speaker": speaker}),
                _make_raw(id="other", content="Another message", event_type="assistant_message"),
            ]
        )
        candidate = _make_candidate(
            subject_name="Robin",
            subject_entity_type="User",
            quote_event_id="other" if case == "wrong_id" else "raw-1",
            verbatim_quote="Robin plays piano." if case != "wrong_quote" else "Robin runs.",
        )
        memory.add_candidate(candidate)
        assert PromotionWorker(memory).promote([candidate]).needs_review == 1
        assert not memory.list_entities()

    def test_manual_account_alias_requires_disambiguation(self, backend: Any) -> None:
        memory = Memory(namespace=backend._ns, backend=backend)
        _, owner, _ = memory.create_atom("I like dogs", entity_name="Casey", entity_type="User")
        with pytest.raises(ValueError, match="unverified account alias"):
            memory.create_atom("I like cats", entity_name="Robin", entity_type="User")
        _, same, _ = memory.create_atom("I like cats", entity_name="User", entity_type="User")
        assert same.id == owner.id

    def test_multiple_accounts_require_an_id_even_at_expiry(self, backend: Any) -> None:
        from octop_memory.pipeline.promotion import PromotionWorker
        from octop_memory.pipeline.promotion.fallback import run_fallback_pass

        memory = Memory(namespace=backend._ns, backend=backend)
        for key in ("Alice", "Bob"):
            memory.add_entity(_make_entity(id=key, canonical_name=key, entity_type="User", aliases=[]))
        text = "I am a photographer."
        first, _, _ = memory.create_atom(text, entity_id="Alice")
        with pytest.raises(ValueError, match="multiple User"):
            memory.create_atom("I take photos.", entity_type="User", entity_name="Bob")
        assert len(memory.list_atoms()) == 1

        memory.add_raw_batch([_make_raw(content=text)])
        candidate = _make_candidate(subject_entity_type="User", subject_name="Bob", assertion=text, verbatim_quote=text)
        memory.add_candidate(candidate)
        worker = PromotionWorker(memory)
        assert worker.promote([candidate]).needs_review == 1
        # Imported rows may predate the ownership checks. Re-evaluate without relying on a reason string.
        memory.update_candidate_status(
            candidate.id, status="needs_review", decided_at=_now() - timedelta(days=10), promotion_reason="legacy"
        )
        assert run_fallback_pass(memory).stale_promoted == []
        pending = memory.get_candidate(candidate.id)
        assert pending and worker.approve(pending).outcome.kind == "needs_review"
        approved = worker.approve(memory.get_candidate(candidate.id), entity_id="Bob")
        assert approved.atom and approved.atom.entity_id == "Bob"
        assert memory.get_atom(first.id).entity_id == "Alice"
        assert len(memory.list_atoms()) == 2

    @pytest.mark.parametrize(("name", "quote"), [("User", "I play piano."), ("Riley", "I play violin.")])
    def test_person_speaker_cannot_rename_or_feed_the_account(self, backend: Any, name: str, quote: str) -> None:
        from octop_memory.pipeline.promotion import PromotionWorker
        from octop_memory.pipeline.promotion.fallback import run_fallback_pass

        memory = Memory(namespace=backend._ns, backend=backend)
        memory.add_entity(_make_entity(id="account", canonical_name="User", entity_type="User", aliases=[]))
        memory.add_raw_batch(
            [_make_raw(content="I play piano.", payload={"speaker": {"entity_type": "Person", "name": "Riley"}})]
        )
        candidate = _make_candidate(
            subject_entity_type="User", subject_name=name, assertion=quote, verbatim_quote=quote
        )
        memory.add_candidate(candidate)
        worker = PromotionWorker(memory)
        assert worker.promote([candidate]).needs_review == 1
        assert not memory.list_atoms()
        memory.update_candidate_status(
            candidate.id, status="needs_review", decided_at=_now() - timedelta(days=10), promotion_reason=""
        )
        assert not run_fallback_pass(memory).stale_promoted
        assert worker.approve(memory.get_candidate(candidate.id)).outcome.kind == "needs_review"
        assert memory.get_entity("account").canonical_name == "User"
        assert not memory.list_aliases(entity_id="account")
        assert not memory.list_atoms()

    @pytest.mark.parametrize("existing_person", [True, False])
    def test_unverified_account_alias_cannot_capture_another_person(self, backend: Any, existing_person: bool) -> None:
        from octop_memory.pipeline.promotion import PromotionWorker

        memory = Memory(namespace=backend._ns, backend=backend)
        owner = "User" if existing_person else "Casey"
        memory.add_entity(_make_entity(id="account", canonical_name=owner, entity_type="User", aliases=[]))
        if existing_person:
            memory.add_entity(_make_entity(id="other", canonical_name="Robin", entity_type="Person", aliases=[]))
        memory.add_raw_batch([_make_raw()])
        candidate = _make_candidate(subject_name="Robin", subject_entity_type="User")
        memory.add_candidate(candidate)
        worker = PromotionWorker(memory)
        assert worker.promote([candidate]).needs_review == 1
        assert not memory.list_atoms()
        approved = worker.approve(memory.get_candidate(candidate.id), entity_id="account")
        assert approved.atom and approved.atom.entity_id == "account"
        assert memory.get_entity("account").canonical_name == owner
        assert "robin" not in {a.alias for a in memory.list_aliases(entity_id="account")}

    def test_generic_account_can_still_learn_its_own_name(self, backend: Any) -> None:
        from octop_memory.pipeline.promotion import PromotionWorker

        memory = Memory(namespace=backend._ns, backend=backend)
        memory.add_entity(_make_entity(id="account", canonical_name="User", entity_type="User", aliases=[]))
        memory.add_raw_batch([_make_raw(content="I'm Casey.")])
        candidate = _make_candidate(
            subject_name="Casey", subject_entity_type="User", assertion="I'm Casey.", verbatim_quote="I'm Casey."
        )
        memory.add_candidate(candidate)
        assert PromotionWorker(memory).promote([candidate]).promoted == 1
        assert memory.get_entity("account").canonical_name == "Casey"
        assert memory.list_atoms()[0].entity_id == "account"

    def test_typed_writes_and_ambiguous_legacy_owners(self, backend: Any) -> None:
        from dataclasses import replace

        from octop_memory import Memory
        from octop_memory.pipeline.promotion import PromotionWorker
        from octop_memory.pipeline.promotion.checks import check_entity
        from octop_memory.pipeline.promotion.fallback import run_fallback_pass

        memory = Memory(namespace="entities", backend=backend)
        project_atom, project, _ = memory.create_atom("发布在下周", entity_name="青禾", entity_type="Project")
        _, person, _ = memory.create_atom("下周入职", entity_name="青禾", entity_type="Person")
        assert project.id != person.id and memory.find_entity_by_alias("青禾") is None
        candidate = memory.get_candidate(project_atom.candidate_id)
        assert candidate is not None
        assert check_entity(candidate, resolver=memory).entity_id == project.id
        assert check_entity(replace(candidate, subject_entity_type="Person"), resolver=memory).entity_id == person.id
        assert memory.find_entity_by_name("青禾") is None
        assert memory.find_entity_by_name("青禾", entity_type="Person").id == person.id
        twin = replace(project, id="other-project")
        memory.add_entity(twin)
        assert memory.find_entity_by_name("青禾", entity_type="Project") is None
        with pytest.raises(ValueError, match="ambiguous"):
            memory.create_atom("增加一个副本", entity_name="青禾", entity_type="Project")
        pending = replace(candidate, id="pending", status="pending", assertion="增加一个副本", target_entity_id=None)
        memory.add_candidate(pending)
        decision = PromotionWorker(memory).promote([pending])
        assert decision.needs_review == 1
        pending = memory.get_candidate("pending")
        assert pending is not None
        stale = datetime.now(UTC) - timedelta(days=10)
        memory.update_candidate_status(pending.id, status="needs_review", decided_at=stale)
        run_fallback_pass(memory)
        assert memory.get_candidate("pending").status == "needs_review"
        with pytest.raises(ValueError, match="candidate type"):
            PromotionWorker(memory).approve(pending, entity_id=person.id)
        approved = PromotionWorker(memory).approve(pending, entity_id=twin.id)
        assert approved.atom is not None and approved.atom.entity_id == twin.id
        assert memory.get_atom(project_atom.id).entity_id == project.id

    def test_longest_known_name_and_cross_entity_evidence(self, backend: Any) -> None:
        import gc

        from octop_memory import Memory
        from octop_memory.pipeline.recall import recall_for_prompt

        memory = Memory(namespace="entities", backend=backend)
        base, _, _ = memory.create_atom("采购预算为三万元", entity_name="星河", entity_type="Project")
        plus, project, _ = memory.create_atom("采购预算为五万元", entity_name="星河二期", entity_type="Project")
        memory.add_alias(Alias("云帆", project.id, "Project", "user", datetime.now(UTC)))
        other, _, _ = memory.create_atom("星河二期的交接材料归档在蓝柜", entity_name="小林", entity_type="Person")
        for i in range(21):
            memory.create_atom(f"巡检批次 {i} 已归档", entity_id=project.id)

        # Collect cycles from earlier fixtures before the timed lookups. Under
        # coverage a full collection can exceed the 50 ms atom search deadline.
        gc.collect()

        def ids(q: str) -> list[str]:
            return [s.source_id for s in recall_for_prompt(memory, q).snippets]

        assert ids("星河二期的采购预算是多少") == [plus.id]
        assert ids("星河的采购预算是多少") == [base.id]
        assert plus.id in ids("云帆采购预算")
        assert other.id in ids("星河二期交接材料在哪")
        assert other.id not in ids("星河的交接材料在哪")
        assert other.id in ids("交接材料")
        classic, _, _ = memory.create_atom("维护窗口在周一", entity_name="Hermes", entity_type="Project")
        lite, _, _ = memory.create_atom("维护窗口在周二", entity_name="Hermes Lite", entity_type="Project")
        v2, _, _ = memory.create_atom("维护窗口在周三", entity_name="Hermes2", entity_type="Project")
        assert ids("Hermes 的维护窗口") == [classic.id]
        assert ids("Hermes Lite的维护窗口") == [lite.id]
        assert ids("Hermes2的维护窗口") == [v2.id]

    def test_similar_name_candidates_match_a_literal_prefix(self, backend: Any) -> None:
        subject = _make_entity(id="subject", canonical_name="_Hermes")
        backend.save_entity(subject)
        for name in ("_Hermes2", "_\U0010ffff", "Other"):
            backend.save_entity(_make_entity(id=name, canonical_name=name))

        candidates = backend.similar_name_candidates(subject, "_", limit=32)
        assert {entity.canonical_name for entity in candidates} == {"_Hermes2", "_\U0010ffff"}

    def test_background_entity_review_has_durable_evidence(self, backend: Any) -> None:
        from dataclasses import replace

        from octop_memory import Memory, MemoryService
        from octop_memory.pipeline.lifecycle.dreaming import run_entity_dreaming

        memory = Memory(namespace="entities", backend=backend)
        atom, project, _ = memory.create_atom("我们内部把Hermes叫信使。", entity_name="Hermes", entity_type="Project")
        memory.create_atom("测试发布", entity_name="Hermes2", entity_type="Project")
        _, person, _ = memory.create_atom("明天入职", entity_name="青禾", entity_type="Person")
        memory.add_atom(replace(atom, id="legacy-wrong", entity_id=person.id))
        MemoryService(memory).review_new_memory()
        findings = memory.list_journal(action="entity_review")
        assert {"alias_declaration", "similar_name", "assignment_mismatch"} <= {r.note for r in findings}
        suggestion = next(r for r in findings if r.note == "alias_declaration")
        assert suggestion.target_entity_id == project.id and suggestion.target_atom_id == atom.id
        assert suggestion.after["alias"] == "信使" and suggestion.after["quote_event_id"] == atom.quote_event_id
        for _ in range(6):
            run_entity_dreaming(memory, limit=1)
        assert {r.id for r in memory.list_journal(action="entity_review")} == {r.id for r in findings}
        assert memory.get_atom("legacy-wrong").entity_id == person.id
        assert memory.find_entity_by_alias("信使") is None


@pytest.fixture
def deterministic_recall(monkeypatch: pytest.MonkeyPatch) -> None:
    # These are storage/lexical assertions. Exercise the real database reads
    # even if a scheduled worker or database takes longer than an interactive turn.
    from octop_memory.pipeline.recall import multi_source
    from octop_memory.pipeline.recall.timeout import Stopwatch

    monkeypatch.setattr(Stopwatch, "elapsed_ms", property(lambda _: 0))
    monkeypatch.setattr(multi_source, "with_deadline", lambda search, **_: search())


@pytest.mark.usefixtures("deterministic_recall")
class TestRecallAdmission:
    @pytest.fixture
    def memory(self, backend: Any) -> Memory:
        return Memory(namespace="admission", backend=backend)

    def test_rejected_atoms_do_not_take_entity_slots(self, memory: Memory) -> None:
        from octop_memory.pipeline.recall import recall_for_prompt

        good, owner, _ = memory.create_atom("Amber zinnia signoff.", entity_name="Atlas", importance="low")
        for text in ("Amber paperwork.", "Amber weekly check.", "Amber status."):
            memory.create_atom(text, entity_id=owner.id, importance="high")
        result = recall_for_prompt(memory, "amber zinnia", min_token_coverage=1, weights=(0, 1, 0, 0, 0))
        assert [s.source_id for s in result.snippets] == [good.id]

    def test_rejected_near_duplicate_does_not_suppress_eligible_atom(self, memory: Memory) -> None:
        from octop_memory.pipeline.recall import recall_for_prompt

        text = "Amber launch requires signoff by every owner before official release"
        _, owner, _ = memory.create_atom(text, entity_name="Atlas", importance="high")
        good, _, _ = memory.create_atom(text + " zinnia", entity_id=owner.id, importance="low")
        result = recall_for_prompt(memory, "amber zinnia", min_token_coverage=1, weights=(0, 1, 0, 0, 0))
        assert [s.source_id for s in result.snippets] == [good.id]

    @pytest.mark.parametrize("quoted", [False, True])
    def test_only_eligible_atoms_block_raw_fallback(self, memory: Memory, quoted: bool) -> None:
        from octop_memory.pipeline.recall import recall_for_prompt

        raw = memory.add_raw("Amber zinnia signoff is Friday.", session_id="history", event_type="user_message")
        if quoted:
            memory.add_entity(_make_entity())
            atom = _make_atom(
                assertion="Amber ledger.", raw_event_ids=[raw.id], quote_event_id=raw.id, verbatim_quote=raw.content
            )
            memory.add_atom(atom)
        else:
            atom, _, _ = memory.create_atom("Amber ledger.", entity_name="Ledger")
        args = {"min_token_coverage": 1.0, "atom_only": False}
        assert [s.source_id for s in recall_for_prompt(memory, "amber zinnia", **args).snippets] == [raw.id]
        assert not recall_for_prompt(memory, "amber zinnia", session_id="history", **args).snippets
        assert not recall_for_prompt(memory, "amber zinnia", min_token_coverage=1).snippets
        assert [s.source_id for s in recall_for_prompt(memory, "amber", **args).snippets] == [atom.id]

    def test_resolved_project_name_and_alias_supply_scope(self, memory: Memory) -> None:
        from octop_memory import MemoryService

        atom, owner, _ = memory.create_atom("Invoices require approval.", entity_name="Fjord", entity_type="Project")
        memory.add_alias(Alias("fjord-team", owner.id, "Project", "user", owner.created_at))
        memory.create_atom("Invoices require a receipt.", entity_name="Beacon", entity_type="Project")
        service = MemoryService(memory)
        for query in ("Fjord", "fjord-team", "Fjord invoices"):
            assert [s.source_id for s in service.recall(query, min_token_coverage=1).snippets] == [atom.id]
        assert not service.recall("Fjord invoices cobalt", min_token_coverage=1).snippets

    @pytest.mark.parametrize("query", ["port 8088", "端口8088", "8088"])
    def test_exact_coverage_counts_numeric_ports(self, memory: Memory, query: str) -> None:
        from octop_memory import MemoryService

        good, _, _ = memory.create_atom("Service port 8088 / 端口8088.", entity_name="Web")
        memory.create_atom("Service port 5432 / 端口5432.", entity_name="Storage")
        hits = MemoryService(memory).recall(query, min_token_coverage=1).snippets
        assert [s.source_id for s in hits] == [good.id]

    @pytest.mark.parametrize(("first", "second"), [(1, 5), (5, 1)])
    def test_cached_limit_agrees_with_fresh_recall(self, memory: Memory, first: int, second: int) -> None:
        from octop_memory.pipeline.recall import recall_for_prompt
        from octop_memory.pipeline.recall.cache import RecallCache

        memory.create_atom("Amber invoice approval.", entity_name="Finance")
        memory.create_atom("Amber deploy freeze.", entity_name="Engineering")
        cache = RecallCache()
        initial = recall_for_prompt(memory, "amber", thread_id="t", limit=first, cache=cache)
        reused = recall_for_prompt(memory, "amber", thread_id="t", limit=second, cache=cache)
        fresh = recall_for_prompt(memory, "amber", thread_id="t", limit=second, cache=RecallCache())
        assert len(initial.snippets) == min(first, 2)
        assert len(fresh.snippets) == min(second, 2)
        assert reused == fresh


@pytest.mark.usefixtures("deterministic_recall")
class TestLexicalFieldRecall:
    def test_only_returns_numbers_for_the_queried_project_and_role(self, backend: Any) -> None:
        from dataclasses import replace

        from octop_memory import Memory, MemoryService

        memory = Memory(namespace="contacts", backend=backend)
        service = MemoryService(memory)
        signer, alder, _ = memory.create_atom(
            "签字人是小周，电话是 010-55501234。", entity_name="青杉", entity_type="Project"
        )
        memory.create_atom("负责人电话暂缺，工单号为 12345678。", entity_id=alder.id)
        owner, _, _ = memory.create_atom("牵头人的手机号为 13800001234。", entity_name="白桦", entity_type="Project")
        memory.add_atom(replace(signer, id="tag-no-value", assertion="小周负责验收。", search_terms=["负责人电话"]))
        cross, _, _ = memory.create_atom(
            "青杉完成验收。白桦项目负责人的座机是 010-55504321。", entity_name="联络员", entity_type="Person"
        )

        def hits(question: str) -> set[str]:
            return {s.source_id for s in service.recall(question).snippets}

        assert hits("青杉的负责人电话是多少") == set()
        assert hits("青杉的签字人电话是多少") == {signer.id}
        assert hits("白桦的负责人电话是多少") == {owner.id, cross.id}
        assert not hits("白桦的法务部电话是多少")

        actual, _, _ = memory.create_atom("项目经理是小郑，联系电话是 +86 10 5550 6789。", entity_id=alder.id)
        assert hits("青杉的责任人手机号是多少") == {actual.id}
        assert hits("联系青杉的责任人要拨哪个号码") == {actual.id}
        mail, _, _ = memory.create_atom("客服邮箱是 help@example.test。", entity_id=alder.id)
        assert hits("青杉的服务台邮箱是什么") == {mail.id}
        assert not hits("青杉的负责人邮箱是什么")

    def test_paraphrases_retain_subject_units_and_document_type(self, backend: Any) -> None:
        from octop_memory import Memory, MemoryService

        memory = Memory(namespace="fields", backend=backend)
        service = MemoryService(memory)
        size, project, _ = memory.create_atom("单个附件不得超过 48 MiB。", entity_name="雨燕", entity_type="Project")
        count, _, _ = memory.create_atom("一次最多上传三个文件。", entity_id=project.id)
        backup, _, _ = memory.create_atom("备份将在七天后删除。", entity_id=project.id)
        memory.create_atom("运行记录每七天巡检一次。", entity_id=project.id)
        monthly, _, _ = memory.create_atom("月报统一使用 CSV。", entity_id=project.id)
        memory.create_atom("周报由行政组归档。", entity_id=project.id)
        memory.create_atom("附件上限是 200 MB。", entity_name="苍鹭", entity_type="Project")

        def hits(question: str) -> set[str]:
            return {s.source_id for s in service.recall(question).snippets}

        assert hits("雨燕上传的文件可以多大") == {size.id}
        assert hits("雨燕的备份保存多长时间") == {backup.id}
        assert hits("雨燕的日志会保留几周") == set()
        assert hits("雨燕每月工作汇总是什么格式") == {monthly.id}
        assert hits("雨燕每周小结应该用什么格式") == set()
        assert count.id in hits("雨燕一次最多上传几个文件")

    def test_log_compound_survives_more_than_one_candidate_pool(self, backend: Any) -> None:
        from octop_memory import Memory, MemoryService

        memory = Memory(namespace="retention", backend=backend)
        fact, project, _ = memory.create_atom("服务日志保留四十天。", entity_name="银杏", entity_type="Project")
        for i in range(45):
            memory.create_atom(f"日志巡检的第{i}批记录已核对。", entity_id=project.id)
        result = MemoryService(memory).recall("银杏的运行记录留存多少天")
        assert [s.source_id for s in result.snippets] == [fact.id]

    def test_extracted_paraphrase_is_an_index_key_only(self, backend: Any) -> None:
        from octop_memory import Memory, MemoryService
        from octop_memory.pipeline.extractor import CandidateExtractor
        from octop_memory.pipeline.promotion import PromotionWorker
        from octop_memory.ports.llm.mock import MockLLMClient

        memory = Memory(namespace="phrases", backend=backend)
        service = MemoryService(memory)
        raw = memory.add_raw("红色标签的工单先处理。", event_type="user_message")
        item = {
            "title": "工单优先级",
            "candidate_type": "Decision",
            "assertion": raw.content,
            "verbatim_quote": raw.content,
            "quote_event_id": raw.id,
            "source_refs": [raw.id],
            "subject": {"name": "榆树", "entity_type": "Project"},
            "confidence": "high",
            "importance": "high",
            "recommended_action": "promote",
            "search_phrases": ["榆树", "故障分诊", "故障分诊", "55512345", "队列顺序", "紧急分流", "第四条忽略"],
        }
        model = MockLLMClient(default_response=json.dumps({"candidates": [item]}, ensure_ascii=False))
        result = CandidateExtractor(llm=model).extract([raw])
        assert result.llm_calls == 1
        memory.add_candidate(result.candidates[0])
        decision = PromotionWorker(memory).promote_pending().decisions[0]
        atom = decision.atom
        assert atom is not None and atom.search_terms == ["榆树", "故障分诊", "队列顺序", "紧急分流"]
        hits = service.recall("故障分诊").snippets
        assert [(s.source_id, s.text) for s in hits] == [(atom.id, raw.content)]
        assert memory.find_entity_by_alias("故障分诊") is None
        corrected = memory.replace_atom(atom.id, assertion="表单现已统一归档。")
        assert corrected is not None and corrected.search_terms == ["榆树"]
        assert service.recall("故障分诊").snippets == []
        assert len(model.calls) == 1


def test_codex_reconciles_only_durable_evidence(backend: Any) -> None:
    from dataclasses import replace

    from octop_memory import Memory
    from octop_memory.pipeline.promotion import PromotionWorker
    from octop_memory.types import CodexFact

    memory = Memory(namespace="review", backend=backend)

    def fact(text: str, assertion: str, *, quote: str | None = None, **kwargs: Any) -> CodexFact:
        event = memory.add_raw(
            text,
            event_type="user_message",
            host="codex",
            user="writer",
            session_id="codex:one",
            payload={"turn_id": text, "codex_review": True},
        )
        return CodexFact(
            event.id, "Preference", assertion, quote or text, scope="user", aspect="report language", **kwargs
        )

    def submit(item: CodexFact) -> list[Any]:
        return memory.propose_codex_facts([item], caller="writer")

    a = fact("我平时看中文周报。", "用户习惯阅读中文版周报。", value="中文")
    [draft] = submit(a)
    b = fact("周报我一直看中文的。", "用户习惯于阅读中文周报。", value="中文", relation="repeat", target_id=draft.id)
    assert submit(b)[0].id == submit(b)[0].id == draft.id
    assert memory.get_candidate(draft.id).raw_event_ids == [a.event_id, b.event_id]
    assert memory.related_codex_facts("someone_else", [a.quote]) == []
    decided = PromotionWorker(memory).approve(memory.get_candidate(draft.id))
    atom = decided.atom
    assert atom is not None and len(atom.raw_event_ids) == 2
    c = fact("我仍然要中文周报。", "用户持续选择中文版周报。", value="中文", relation="repeat", target_id=atom.id)
    assert submit(c)[0].id == draft.id
    assert memory.get_atom(atom.id).raw_event_ids == [a.event_id, b.event_id, c.event_id]
    for temporary in ("这次周报改用英文，下次照旧。", "以后周报能不能用英文？"):
        assert submit(fact(temporary, "用户要求英文周报。", quote="英文", relation="change", target_id=atom.id)) == []
    assert (
        submit(
            fact(
                "这次用日语，以后我的周报默认用中文。",
                "用户长期选择中文周报。",
                quote="以后我的周报默认用中文",
                value="中文",
                relation="repeat",
                target_id=atom.id,
            )
        )[0].id
        == draft.id
    )
    delayed = fact(
        "以后我的周报改用法语。", "用户之后选择法语周报。", value="法语", relation="change", target_id=atom.id
    )
    uncertain = fact(
        "我可能更喜欢英文周报。", "用户可能偏好阅读英文周报。", value="英文", relation="change", target_id=atom.id
    )
    assert submit(uncertain)[0].status == "conflict" and memory.get_atom(atom.id).deprecated_at is None
    change = fact(
        "以后我的周报改用英文。",
        "用户今后的周报采用英语。",
        value="英文",
        relation="change",
        target_id=atom.id,
    )
    [changed] = submit(change)
    assert changed.status == "conflict" and changed.payload["codex_target"] == atom.id
    assert memory.list_atoms()[0].id == atom.id
    assert PromotionWorker(memory).approve(changed).atom is not None
    [live] = memory.list_atoms()
    assert live.assertion == changed.assertion and live.quote_event_id == change.event_id
    assert memory.get_atom(atom.id).superseded_by == live.id
    assert submit(change)[0].id == changed.id
    assert submit(b)[0].id == draft.id  # replay cannot resurrect a superseded value
    wrong_scope = replace(
        fact("以后甲组周报改用法语。", "甲组将改发法语周报。", value="法语", relation="change", target_id=live.id),
        scope="甲组",
    )
    assert submit(wrong_scope)[0].status == "conflict"
    assert [x.id for x in memory.list_atoms()] == [live.id]
    stale = memory.get_candidate(submit(uncertain)[0].id)
    with pytest.raises(ValueError, match="since changed"):
        PromotionWorker(memory).approve(stale)
    assert "codex_target" not in submit(wrong_scope)[0].payload
    assert submit(delayed)[0].status == "conflict" and memory.get_atom(live.id).deprecated_at is None
    manual = memory.store("用户偏好纯文字的周报版式。", metadata={"caller": "writer"})
    owned = memory.related_codex_facts("writer", ["周报版式"])
    assert manual.atom_id in {row["target_id"] for row in owned}
    assert not memory.related_codex_facts("someone_else", ["周报版式"])
    edited = memory.replace_atom(live.id, assertion="用户的周报改用双语。")
    assert edited is not None
    [matching] = [r for r in memory.related_codex_facts("writer", ["双语周报"]) if r["target_id"] == edited.id]
    assert matching["value"] is None and matching["assertion"] == edited.assertion
    independent = PromotionWorker(memory).approve(submit(wrong_scope)[0]).atom
    assert independent is not None and memory.get_atom(edited.id).deprecated_at is None


class TestLifecycleGcParity:
    """Lifecycle GC runs identically on SQLite and PostgreSQL."""

    def test_episode_evidence_survives_orphan_gc(self, backend: Any) -> None:
        from octop_memory.pipeline.lifecycle import run_gc

        memory = Memory(namespace=backend._ns, backend=backend)
        old = _now() - timedelta(days=200)
        ids = ("quote-only", "list-only", "also-listed", "orphan")
        memory.add_raw_batch([_make_raw(id=key, timestamp=old, content=key) for key in ids])
        memory.add_episodes([_make_episode(quote_event_id=ids[0], raw_event_ids=list(ids[1:3]))])

        assert run_gc(memory, dry_run=True).orphan_raw_events_deleted == 1
        assert memory.get_raw("orphan") is not None
        assert run_gc(memory).orphan_raw_events_deleted == 1
        assert memory.get_raw("orphan") is None
        for key in ids[:3]:
            assert memory.get_raw(key).content == key
        assert run_gc(memory).total_deleted == 0

    def test_deprecate_unlinks_leaf_in_same_transaction(self, backend: Any) -> None:
        memory = Memory(namespace=backend._ns, backend=backend)
        leaf = memory.store("retired fact", topic="architecture")
        live = memory.store("live fact", topic="architecture")
        with pytest.raises(RuntimeError, match="rollback"), backend.transaction():
            assert memory.deprecate_atom(leaf.atom_id)
            assert memory.get(leaf.id) is None
            raise RuntimeError("rollback")
        assert memory.get(leaf.id).content == "retired fact"
        assert memory.get_atom(leaf.atom_id).deprecated_at is None
        assert memory.deprecate_atom(leaf.atom_id)
        assert not memory.deprecate_atom(leaf.atom_id)
        assert memory.get_atom(leaf.atom_id).deprecated_at is not None
        assert memory.get(leaf.id) is None
        assert backend.get_node_by_atom_id(leaf.atom_id) is None
        assert leaf.id not in {n.id for n in backend.get_children(leaf.parent_id)}
        assert {n.id for n in memory.get_tree() if n.level == "leaf"} == {live.id}

    def test_gc_repairs_legacy_leaves_in_batches(self, backend: Any) -> None:
        from dataclasses import replace

        from octop_memory.pipeline.lifecycle import run_gc

        memory = Memory(namespace=backend._ns, backend=backend)
        live = memory.store("still active")
        old = _now() - timedelta(days=200)
        memory.add_atom(_make_atom(id="archived", deprecated_at=old))
        # Recreate a pre-fix store, including leaves whose atoms were already purged.
        for atom_id in ("archived", "missing-1", "missing-2"):
            if backend.get_node_by_atom_id(atom_id) is None:
                backend.save_node(replace(live, id=atom_id, atom_id=atom_id))

        before = {n.id for n in memory.get_tree()}
        preview = run_gc(memory, dry_run=True, max_rows_per_pass=1)
        assert preview.stale_leaves_deleted == 1
        assert before == {n.id for n in memory.get_tree()}
        with pytest.raises(RuntimeError, match="rollback"), backend.transaction():
            run_gc(memory, max_rows_per_pass=1)
            raise RuntimeError("rollback")
        assert before == {n.id for n in memory.get_tree()}
        assert memory.get_atom("archived") is not None
        first = run_gc(memory, max_rows_per_pass=1)
        assert first.deprecated_atoms_deleted == 1
        assert backend.get_node_by_atom_id("archived") is None
        for _ in range(3):
            run_gc(memory, max_rows_per_pass=1)
        assert {n.id for n in memory.get_tree() if n.level == "leaf"} == {live.id}
        assert run_gc(memory).total_deleted == 0

    def test_gc_deletes_expired_and_keeps_recent_and_referenced(self, backend: Any) -> None:
        from octop_memory.pipeline.lifecycle import run_gc

        memory = Memory(namespace=backend._ns, backend=backend)
        now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        old_cand = now - timedelta(days=60)
        old_atom = now - timedelta(days=120)
        old_raw = now - timedelta(days=200)
        old_journal = now - timedelta(days=30)
        recent = now - timedelta(days=1)

        memory.add_raw_batch(
            [
                _make_raw(id="r-orphan-old", timestamp=old_raw, content="orphan-gc-marker-xyz"),
                _make_raw(id="r-orphan-recent", timestamp=recent, content="recent-raw-keep"),
                _make_raw(id="r-atom-quote", timestamp=old_raw, content="atom-quote-keep"),
                _make_raw(id="r-atom-extra", timestamp=old_raw, content="atom-extra-keep"),
                _make_raw(id="r-cand-quote", timestamp=old_raw, content="cand-quote-keep"),
                _make_raw(id="r-cand-extra", timestamp=old_raw, content="cand-extra-keep"),
            ]
        )
        memory.add_candidate(
            _make_candidate(
                id="c-rejected-old",
                status="rejected",
                raw_event_ids=["r-orphan-old"],
                quote_event_id="r-orphan-old",
                assertion="expired-rejected-marker-xyz",
                created_at=old_cand,
                decided_at=old_cand,
            )
        )
        memory.add_candidate(
            _make_candidate(
                id="c-rejected-recent",
                status="rejected",
                raw_event_ids=["r-cand-extra"],
                quote_event_id="r-cand-quote",
                assertion="recent-rejected-keep",
                created_at=recent,
                decided_at=recent,
            )
        )
        memory.add_candidate(
            _make_candidate(
                id="c-pending-old",
                status="pending",
                raw_event_ids=[],
                quote_event_id="r-cand-quote",
                assertion="old-pending-keep",
                created_at=old_cand,
                decided_at=None,
            )
        )
        memory.add_atom(
            _make_atom(
                id="a-deprecated-old",
                raw_event_ids=["r-orphan-old"],
                quote_event_id="r-orphan-old",
                assertion="expired-atom-marker-xyz",
                occurred_at=old_atom,
                created_at=old_atom,
                superseded_by="a-active-old",
                deprecated_at=old_atom,
            )
        )
        memory.add_atom(
            _make_atom(
                id="a-deprecated-recent",
                raw_event_ids=["r-atom-extra"],
                quote_event_id="r-atom-quote",
                assertion="recent-deprecated-keep",
                occurred_at=recent,
                created_at=recent,
                superseded_by="a-active-old",
                deprecated_at=recent,
            )
        )
        memory.add_atom(
            _make_atom(
                id="a-active-old",
                raw_event_ids=["r-atom-extra"],
                quote_event_id="r-atom-quote",
                assertion="active-atom-keep",
                occurred_at=old_atom,
                created_at=old_atom,
                deprecated_at=None,
            )
        )
        memory.append_journal(
            JournalEntry(id="j-pipe-old-1", timestamp=old_journal, action="extract_run", actor="auto", note="old-1")
        )
        memory.append_journal(
            JournalEntry(id="j-pipe-old-2", timestamp=old_journal, action="page_regen", actor="auto", note="old-2")
        )
        memory.append_journal(
            JournalEntry(id="j-pipe-recent", timestamp=recent, action="extract_run", actor="auto", note="fresh")
        )
        memory.append_journal(
            JournalEntry(id="j-decision-old", timestamp=old_journal, action="promote", actor="user", note="keep")
        )

        # Dry run counts what would be deleted without modifying any table.
        # Note: r-orphan-old is still cited by c-rejected-old and a-deprecated-old during dry_run,
        # so dry_run reports 0 orphan raws until those referencing rows are actually removed.
        preview = run_gc(memory, dry_run=True, now=now)
        assert preview.dry_run is True
        assert preview.rejected_candidates_deleted == 1
        assert preview.deprecated_atoms_deleted == 1
        assert preview.orphan_raw_events_deleted == 0
        assert preview.journal_rows_deleted == 2
        assert memory.get_candidate("c-rejected-old") is not None
        assert memory.get_atom("a-deprecated-old") is not None
        assert memory.get_raw("r-orphan-old") is not None
        assert len(memory.list_journal(limit=20)) == 4

        # Actual run deletes expired candidate & atom first, making r-orphan-old unreferenced
        # for sub-pass 3 in the same GC pass.
        stats = run_gc(memory, dry_run=False, now=now)
        assert stats.dry_run is False
        assert stats.rejected_candidates_deleted == 1
        assert stats.deprecated_atoms_deleted == 1
        assert stats.orphan_raw_events_deleted == 1
        assert stats.journal_rows_deleted == 2

        # Verify deleted rows and FTS cleanup.
        assert memory.get_candidate("c-rejected-old") is None
        assert memory.get_atom("a-deprecated-old") is None
        assert memory.get_raw("r-orphan-old") is None
        assert memory.search_candidates("expired-rejected-marker-xyz") == []
        assert memory.search_atoms("expired-atom-marker-xyz") == []
        assert memory.search_raw("orphan-gc-marker-xyz") == []

        # Verify surviving rows.
        assert memory.get_candidate("c-rejected-recent") is not None
        assert memory.get_candidate("c-pending-old") is not None
        assert memory.get_atom("a-deprecated-recent") is not None
        assert memory.get_atom("a-active-old") is not None
        for keep_raw in ("r-orphan-recent", "r-atom-quote", "r-atom-extra", "r-cand-quote", "r-cand-extra"):
            assert memory.get_raw(keep_raw) is not None, f"expected {keep_raw} to survive GC"
        assert {j.id for j in memory.list_journal(limit=20)} == {"j-pipe-recent", "j-decision-old"}

        # Idempotent second pass deletes nothing.
        second = run_gc(memory, dry_run=False, now=now)
        assert second.total_deleted == 0

    def test_gc_does_not_starve_old_rows_behind_newer_entries(self, backend: Any) -> None:
        from octop_memory.pipeline.lifecycle import run_gc

        memory = Memory(namespace=backend._ns, backend=backend)
        now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        old_cand = now - timedelta(days=60)
        old_atom = now - timedelta(days=120)
        recent = now - timedelta(days=1)

        # Insert old expired rows first, then more newer/active rows than max_rows_per_pass.
        for i in range(2):
            memory.add_candidate(
                _make_candidate(
                    id=f"c-old-{i}",
                    status="rejected",
                    created_at=old_cand + timedelta(seconds=i),
                    decided_at=old_cand + timedelta(seconds=i),
                )
            )
            memory.add_atom(
                _make_atom(
                    id=f"a-old-{i}",
                    occurred_at=old_atom + timedelta(seconds=i),
                    created_at=old_atom + timedelta(seconds=i),
                    deprecated_at=old_atom + timedelta(seconds=i),
                )
            )
        for i in range(6):
            memory.add_candidate(
                _make_candidate(
                    id=f"c-new-{i}",
                    status="rejected",
                    created_at=recent + timedelta(seconds=i),
                    decided_at=recent + timedelta(seconds=i),
                )
            )
            memory.add_atom(
                _make_atom(
                    id=f"a-live-{i}",
                    occurred_at=recent + timedelta(seconds=i),
                    created_at=recent + timedelta(seconds=i),
                    deprecated_at=None,
                )
            )

        stats = run_gc(memory, max_rows_per_pass=3, now=now)
        assert stats.rejected_candidates_deleted == 2
        assert stats.deprecated_atoms_deleted == 2
        for i in range(2):
            assert memory.get_candidate(f"c-old-{i}") is None
            assert memory.get_atom(f"a-old-{i}") is None
        for i in range(6):
            assert memory.get_candidate(f"c-new-{i}") is not None
            assert memory.get_atom(f"a-live-{i}") is not None

    def test_gc_respects_max_rows_cap_and_include_orphan_raw_flag(self, backend: Any) -> None:
        from octop_memory.pipeline.lifecycle import run_gc

        memory = Memory(namespace=backend._ns, backend=backend)
        now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        old = now - timedelta(days=200)

        for i in range(5):
            ts = old + timedelta(seconds=i)
            memory.add_raw_batch([_make_raw(id=f"r-{i}", timestamp=ts, content=f"raw-{i}")])
            memory.add_candidate(
                _make_candidate(
                    id=f"c-{i}",
                    status="rejected",
                    raw_event_ids=[],
                    quote_event_id="",
                    created_at=ts,
                    decided_at=ts,
                )
            )
            memory.add_atom(
                _make_atom(
                    id=f"a-{i}",
                    raw_event_ids=[],
                    quote_event_id="",
                    occurred_at=ts,
                    created_at=ts,
                    deprecated_at=ts,
                )
            )
            memory.append_journal(
                JournalEntry(id=f"j-{i}", timestamp=ts, action="extract_run", actor="auto", note=f"n-{i}")
            )

        first = run_gc(memory, max_rows_per_pass=2, include_orphan_raw=False, now=now)
        assert first.rejected_candidates_deleted == 2
        assert first.deprecated_atoms_deleted == 2
        assert first.orphan_raw_events_deleted == 0
        assert first.journal_rows_deleted == 2

        second = run_gc(memory, max_rows_per_pass=2, include_orphan_raw=True, now=now)
        assert second.rejected_candidates_deleted == 2
        assert second.deprecated_atoms_deleted == 2
        assert second.orphan_raw_events_deleted == 2
        assert second.journal_rows_deleted == 2

    def test_gc_orphan_raw_short_circuits_when_no_expired_rows(self, backend: Any) -> None:
        from octop_memory.pipeline.lifecycle import run_gc

        memory = Memory(namespace=backend._ns, backend=backend)
        now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        recent = now - timedelta(days=1)
        memory.add_raw_batch([_make_raw(id="r-recent-only", timestamp=recent, content="fresh")])
        memory.add_atom(
            _make_atom(
                id="a-recent-only",
                raw_event_ids=["r-recent-only"],
                quote_event_id="r-recent-only",
                occurred_at=recent,
                created_at=recent,
            )
        )

        assert run_gc(memory, orphan_raw_days=180, dry_run=True, now=now).orphan_raw_events_deleted == 0
        assert run_gc(memory, orphan_raw_days=180, dry_run=False, now=now).orphan_raw_events_deleted == 0
        assert memory.get_raw("r-recent-only") is not None

    def test_gc_orphan_raw_does_not_hydrate_rows(self, backend: Any, monkeypatch: pytest.MonkeyPatch) -> None:
        from octop_memory.pipeline.lifecycle import run_gc

        memory = Memory(namespace=backend._ns, backend=backend)
        now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        old = now - timedelta(days=200)
        memory.add_raw_batch([_make_raw(id="r-blob", timestamp=old, content="x" * 2000, payload={"blob": "y" * 2000})])

        def boom(*_args: object, **_kwargs: object) -> list[object]:
            raise AssertionError("orphan GC must not hydrate full raw rows")

        monkeypatch.setattr(memory, "list_raw", boom)
        stats = run_gc(memory, orphan_raw_days=180, now=now)
        assert stats.orphan_raw_events_deleted == 1
        assert memory.get_raw("r-blob") is None

    def test_gc_rolls_back_inside_explicit_transaction(self, backend: Any) -> None:
        from octop_memory.pipeline.lifecycle import run_gc

        memory = Memory(namespace=backend._ns, backend=backend)
        now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        old = now - timedelta(days=200)
        memory.add_raw_batch([_make_raw(id="r-tx", timestamp=old, content="tx-raw")])
        memory.add_candidate(
            _make_candidate(
                id="c-tx",
                status="rejected",
                raw_event_ids=[],
                quote_event_id="",
                created_at=old,
                decided_at=old,
            )
        )

        with pytest.raises(RuntimeError, match="abort-gc-tx"), backend.transaction():
            stats = run_gc(memory, now=now)
            assert stats.rejected_candidates_deleted == 1
            assert stats.orphan_raw_events_deleted == 1
            raise RuntimeError("abort-gc-tx")

        # Rollback restores deleted rows and leaves connection healthy for further writes.
        assert memory.get_raw("r-tx") is not None
        assert memory.get_candidate("c-tx") is not None
        follow_up = memory.add_raw("after rollback write", event_type="manual")
        assert memory.get_raw(follow_up.id) is not None

    def test_idle_maintenance_runs_gc_on_backend(self, backend: Any) -> None:
        from octop_memory.pipeline.lifecycle.maintenance import run_idle_maintenance

        memory = Memory(namespace=backend._ns, backend=backend)
        old = datetime(2020, 1, 1, tzinfo=UTC)
        memory.add_candidate(
            _make_candidate(
                id="c-idle-old",
                status="rejected",
                raw_event_ids=[],
                quote_event_id="",
                created_at=old,
                decided_at=old,
            )
        )
        memory.append_journal(
            JournalEntry(id="j-idle-old", timestamp=old, action="extract_run", actor="auto", note="stale")
        )

        stats = run_idle_maintenance(memory)
        assert stats.gc_error is None
        assert stats.gc is not None
        assert stats.gc.rejected_candidates_deleted == 1
        assert stats.gc.journal_rows_deleted == 1
        assert memory.get_candidate("c-idle-old") is None


def test_postgres_gc_isolates_namespaces(postgres_dsn: str) -> None:
    """GC in one PostgreSQL namespace never deletes or reads references from another."""
    from octop_memory.pipeline.lifecycle import run_gc
    from octop_memory.storage.backends.postgres import PostgresMemoryBackend

    ns_a = f"gc_iso_a_{uuid.uuid4().hex[:10]}"
    ns_b = f"gc_iso_b_{uuid.uuid4().hex[:10]}"
    be_a = PostgresMemoryBackend(namespace=ns_a, dsn=postgres_dsn)
    be_b = PostgresMemoryBackend(namespace=ns_b, dsn=postgres_dsn)
    try:
        mem_a = Memory(namespace=ns_a, backend=be_a)
        mem_b = Memory(namespace=ns_b, backend=be_b)
        now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
        old = now - timedelta(days=200)

        # Identical IDs in both namespaces; only ns_b references the shared raw ID.
        for mem in (mem_a, mem_b):
            mem.add_raw_batch([_make_raw(id="shared-raw", timestamp=old, content="same-id-raw")])
            mem.add_candidate(
                _make_candidate(
                    id="shared-cand",
                    status="rejected",
                    raw_event_ids=[],
                    quote_event_id="",
                    created_at=old,
                    decided_at=old,
                )
            )
            mem.add_atom(
                _make_atom(
                    id="shared-dep-atom",
                    raw_event_ids=[],
                    quote_event_id="",
                    occurred_at=old,
                    created_at=old,
                    deprecated_at=old,
                )
            )
            mem.append_journal(
                JournalEntry(id="shared-journal", timestamp=old, action="extract_run", actor="auto", note="old")
            )

        # An Episode in B must not protect either raw row in A. A stale leaf in A
        # must not unlink a same-ID leaf in B.
        for mem in (mem_a, mem_b):
            mem.add_raw_batch([_make_raw(id=k, timestamp=old) for k in ("ep-quote", "ep-list")])
            mem.backend.save_node(
                MemoryNode(
                    id="legacy",
                    level="leaf",
                    atom_id="historical",
                    parent_id=None,
                    content="",
                    topic=None,
                    conversation_id=None,
                    created_at=old,
                    updated_at=old,
                )
            )
        mem_b.add_episodes([_make_episode(quote_event_id="ep-quote", raw_event_ids=["ep-list"])])
        mem_b.add_atom(
            _make_atom(
                id="b-live-atom",
                raw_event_ids=["shared-raw"],
                quote_event_id="shared-raw",
                occurred_at=old,
                created_at=old,
                deprecated_at=None,
            )
        )

        stats_a = run_gc(mem_a, now=now)
        assert stats_a.rejected_candidates_deleted == 1
        assert stats_a.deprecated_atoms_deleted == 1
        assert stats_a.orphan_raw_events_deleted == 3
        assert mem_a.get("legacy") is None
        assert mem_b.get("legacy") is not None
        assert stats_a.journal_rows_deleted == 1

        # ns_b must remain completely untouched.
        assert mem_b.get_raw("shared-raw") is not None
        assert mem_b.get_candidate("shared-cand") is not None
        assert mem_b.get_atom("shared-dep-atom") is not None
        assert mem_b.get_atom("b-live-atom") is not None
        assert len(mem_b.list_journal(limit=10)) == 1

        # Running GC in ns_b keeps shared-raw because b-live-atom references it.
        stats_b = run_gc(mem_b, now=now)
        assert stats_b.rejected_candidates_deleted == 1
        assert stats_b.deprecated_atoms_deleted == 1
        assert stats_b.orphan_raw_events_deleted == 0
        assert mem_b.get_raw("ep-quote") and mem_b.get_raw("ep-list")
        assert stats_b.journal_rows_deleted == 1
        assert mem_b.get_raw("shared-raw") is not None
    finally:
        be_a.purge_namespace()
        be_b.purge_namespace()
        be_a.close()
        be_b.close()


@pytest.mark.usefixtures("deterministic_recall")
class TestWorkRecall:
    @pytest.fixture
    def service(self, backend: Any):
        from octop_memory import MemoryService

        return MemoryService(Memory(namespace="work", backend=backend))

    def test_ticket_scope_and_overflow(self, service) -> None:
        wanted = service.save("Publish from the staging branch for PR #731.", topic="Atlas")
        for i in range(30):
            service.save(f"Atlas PR #{800 + i} publish.", topic="Atlas")
        service.save("Boreal PR #731 publish.", topic="Boreal")
        service.save("Boreal PR #999 publish.", topic="Boreal")
        for query in ("Atlas PR #731", "Atlas #731合入了吗？", "Atlas PR 731", "Atlas\uff03\uff17\uff13\uff11"):
            assert [s.source_id for s in service.recall(query).snippets] == [wanted.atom_id]
            assert [h["source_id"] for h in service.search(query)["hits"]] == [wanted.atom_id]
        for query in ("Atlas PR #999", "Atlas #73", "Atlas Issue 999"):
            assert not service.recall(query).snippets
            assert not service.search(query)["hits"]

    def test_release_lookup(self, service) -> None:
        good = service.save("Deploy 2.3.4 to staging", topic="Orion")
        service.save("Deploy 2.3.41 to production", topic="Orion")
        service.save("Deploy 2.3.4-rc1 to canary", topic="Orion")
        service.save("Bind 10.2.3.4", topic="Orion")
        assert [s.source_id for s in service.recall("Orion v2.3.4 发布").snippets] == [good.atom_id]
        assert not service.recall("Orion 2.3.5").snippets

    def test_same_thread_rechecks_writes(self, service) -> None:
        old = service.save("Use blue for rollout", topic="Atlas")

        def hits():
            return [h["source_id"] for h in service.search("Atlas rollout", thread_id="same")["hits"]]

        assert hits() == [old.atom_id]
        new = service.memory.replace_atom(old.atom_id, assertion="Use green for rollout")
        assert hits() == [new.id]
        next_step = service.save("After rollout check health", topic="Atlas")
        assert set(hits()) == {new.id, next_step.atom_id}

    def test_page_path_round_trip(self, service) -> None:
        _, owner, _ = service.memory.create_atom("Ledger.", entity_name="Atlas")
        service.memory.upsert_entity_page(
            EntityPage(
                id="distinct-row",
                entity_id=owner.id,
                summary_markdown="The signoff requires two people.",
                headline="Atlas signoff",
                topics=[],
                dirty=False,
                regen_attempt_count=0,
                summary_version=1,
                created_at=_now(),
                updated_at=_now(),
            )
        )
        assert not service.recall("Atlas signoff").snippets
        (hit,) = service.search("Atlas signoff")["hits"]
        assert hit["layer"] == "page"
        assert hit["path"] == f"page/{owner.id}.md"
        assert "two people" in service.get(hit["path"])["excerpt"]

    def test_cross_session_evidence(self, service) -> None:
        memory = service.memory
        for i in range(20):
            memory.add_raw(f"What is the default shipping schedule for order {i}?", event_type="user_message")
        good = memory.add_raw("The release needs a zinnia approval.", session_id="a", event_type="user_message")
        memory.add_raw("The release needs a zinnia approval today.", session_id="b", event_type="user_message")
        query = "What is the approval for the zinnia release?"
        assert not service.recall(query).snippets
        hits = service.search(query, thread_id="b")["hits"]
        assert [h["source_id"] for h in hits] == [good.id]
        assert good.content in service.get(hits[0]["path"])["excerpt"]

    def test_weekend_resume_is_not_limited_to_one_day(self, service) -> None:
        from octop_memory.pipeline.recall import recall_for_prompt

        atom, _, _ = service.memory.create_atom("联调分支用 staging", entity_name="Atlas")
        later = atom.occurred_at + timedelta(days=4)
        result = recall_for_prompt(service.memory, "上次 Atlas 的联调分支是哪个？", now=later)
        assert [s.source_id for s in result.snippets] == [atom.id]
        assert not recall_for_prompt(service.memory, "昨天 Atlas 的联调分支是哪个？", now=later).snippets

    def test_ticket_raw_requires_matching_project(self, service) -> None:
        service.save("Atlas kickoff", topic="Atlas")
        service.memory.add_raw("Boreal PR #781 fixed login", event_type="user_message")
        good = service.memory.add_raw("Atlas PR #781 fixed storage", event_type="user_message")
        assert [h["source_id"] for h in service.search("Atlas #781")["hits"]] == [good.id]

    def test_unrelated_overview_does_not_hide_evidence(self, service) -> None:
        _, owner, _ = service.memory.create_atom("Project kickoff", entity_name="Atlas")
        service.memory.upsert_entity_page(_make_page(entity_id=owner.id, headline="Atlas kickoff", dirty=False))
        service.memory.add_raw("Beacon deployment uses canary", event_type="user_message")
        good = service.memory.add_raw("Atlas deployment uses blue-green", event_type="user_message")
        assert [h["source_id"] for h in service.search("Atlas deployment")["hits"]] == [good.id]
        assert not service.search("Atlas budget")["hits"]

    def test_sparse_raw_word_forms(self, service) -> None:
        good = service.memory.add_raw("Published the archive.", event_type="user_message")
        assert [h["source_id"] for h in service.search("When did we publish?")["hits"]] == [good.id]

    def test_chinese_raw_phrases_and_late_subject(self, service) -> None:
        image = json.dumps({"type": "image", "workspace_path": "灰度清单.png"}, ensure_ascii=False)
        service.memory.add_raw(image, event_type="user_message")
        target = service.memory.add_raw("部署前必须更新灰度清单和负责人", event_type="user_message")
        assert [row.id for row in service.memory.search_raw("灰度清单")] == [target.id]
        query = "接着讨论几个大家之前提过但还没确定能不能做的事情，灰度清单呢？"
        assert [hit["source_id"] for hit in service.search(query)["hits"]] == [target.id]

    def test_scoped_follow_up_and_switch(self, service) -> None:
        a = service.save("服务端口是 3913。", topic="Aurora")
        b = service.save("The service port is 7482.", topic="Lyra")
        service.save("服务版本发布完毕。", topic="Lyra")
        service.save("部署镜像标签用 cloud-12。", topic="Aurora")
        service.save("发布负责人是小邓。", topic="Aurora")
        service.save("部署说明见文档。", topic="Lyra")

        def ids(q, thread="left"):
            return [s.source_id for s in service.recall(q, thread_id=thread).snippets]

        ids("Aurora 进度")
        ids("Lyra 进度", "right")
        assert ids("它的部署端口呢？") == [a.atom_id]
        assert ids("What is its service port?", "right") == [b.atom_id]
        assert not ids("那发布负责人呢？", "right")
        assert not ids("它的服务端口是多少？", "new")
        assert ids("切换到 Lyra，它的端口是多少？") == [b.atom_id]
        assert ids("它的服务端口是多少？") == [b.atom_id]
        assert not ids("它的部署镜像标签是什么？")
        assert not ids("Lyra 的发布预算是多少？")
        assert ids("Aurora 的负责人是谁？")

    def test_no_owner_guess_for_unfamiliar_project(self, service) -> None:
        service.save("联调分支为 dev-one。", topic="Aurora")
        service.save("PR #941 tracks deployment.", topic="Aurora")
        service.save("The build runner is copper-7.", topic="Aurora")
        for q in ("Solstice 的联调分支呢？", "Solstice PR #941", "Which build runner for Solstice?"):
            assert not service.recall(q).snippets
            assert not service.search(q)["hits"]
        named = service.save("Solstice PR #941 postponed.", topic="Journal")
        assert [s.source_id for s in service.recall("Solstice PR #941").snippets] == [named.atom_id]
        assert service.recall("PR #941").snippets
        assert service.recall("Review PR #941").snippets

    def test_incomplete_subject_and_explicit_local_instruction(self, service) -> None:
        service.save("评审说明的语言为中文。", topic="Aurora")
        service.save("PR #90 有三位评审。", topic="Aurora")
        good = service.save("PR 标题使用英文。", topic="Lyra")
        assert not service.recall("Aurora 的 PR 标题语言是什么？").snippets
        assert [s.source_id for s in service.recall("Lyra 的 PR 标题用什么语言？").snippets] == [good.atom_id]
        assert not service.recall("仅根据当前消息回答，Lyra 的 PR 标题语言是法语吗？").snippets
        assert service.search("Lyra PR 标题")["hits"]

    def test_follow_up_with_tied_entities_and_cache(self, service) -> None:
        from octop_memory.pipeline.recall import recall_for_prompt
        from octop_memory.pipeline.recall.cache import RecallCache

        left = service.save("端口 2048", topic="North")
        right = service.save("端口 4096", topic="South")
        cache = RecallCache()

        def hits(query):
            return [s.source_id for s in recall_for_prompt(service.memory, query, thread_id="t", cache=cache).snippets]

        hits("North")
        assert hits("它的端口呢？") == [left.atom_id]
        hits("South")
        assert hits("它的端口呢？") == [right.atom_id]
        assert set(hits("North 和 South 的端口分别是多少？")) == {left.atom_id, right.atom_id}
        assert not hits("它的端口呢？")

    def test_follow_up_explicit_search_also_scopes_raw(self, service) -> None:
        service.save("初始化完成", topic="Aurora")
        service.memory.add_raw("Aurora 回滚方式是手动切流", event_type="user_message")
        service.memory.add_raw("Lyra 回滚方式是恢复备份", event_type="user_message")
        service.recall("Aurora", thread_id="same")
        hits = service.search("它的回滚方式呢？", thread_id="same")["hits"]
        assert [h["snippet"] for h in hits] == ["Aurora 回滚方式是手动切流"]

    def test_several_properties_and_unrelated_numbers(self, service) -> None:
        port = service.save("接口端口是 7012。", topic="Shore")
        owner = service.save("负责人是小安。", topic="Shore")
        service.save("2026 年启动端口升级。", topic="Shore")
        query = "Shore 的端口和负责人分别是什么？"
        actual = service.recall(query).snippets
        assert {hit.source_id for hit in actual} == {port.atom_id, owner.atom_id}
        branch = service.save("联调分支用 willow。", topic="Shore")
        mixed = service.recall("Shore 的分支名和端口是什么？").snippets
        assert {hit.source_id for hit in mixed} == {port.atom_id, branch.atom_id}

    def test_switch_to_unknown_project_invalidates_only_this_subject(self, service) -> None:
        old = service.save("服务端口为 4069。", topic="Aurora")
        service.save("Solstice PR #941 postponed.", topic="Journal")
        service.save("端口为 4753。", topic="Journal")
        for thread in ("left", "right"):
            service.recall("Aurora", thread_id=thread)
        assert not service.recall("Cedar 的联调分支？", thread_id="left").snippets
        assert not service.recall("它的端口呢？", thread_id="left").snippets
        assert [h.source_id for h in service.recall("它的端口呢？", thread_id="right").snippets] == [old.atom_id]
        assert service.recall("Solstice PR #941", thread_id="right").snippets
        assert not service.recall("它的端口呢？", thread_id="right").snippets
        assert not service.recall("它的端口呢？").snippets
        assert service.recall("Aurora 的端口呢？", thread_id="left").snippets

    def test_named_comparison_preserves_ownership_and_unchanged_text(self, service) -> None:
        north = service.save("端口号是 7402。", topic="North")
        south = service.save("端口号是 5130。", topic="South")
        query = "先说 South 再说 North，它们的端口号分别是多少？"
        result = service.recall(query, thread_id="projects")
        assert {r.source_id: r.text for r in result.snippets} == {
            north.atom_id: "端口号是 7402。",
            south.atom_id: "端口号是 5130。",
        }
        assert '[topic="south"] 端口号是 5130。' in result.rendered
        assert '[topic="north"] 端口号是 7402。' in result.rendered
        assert not service.recall("它的端口是多少？", thread_id="projects").snippets
        from octop_memory.pipeline.recall import recall_for_prompt

        assert not recall_for_prompt(service.memory, query, total_budget_tokens=10).snippets
        assert "[topic=" not in service.search(query)["hits"][0]["snippet"]

    def test_multi_project_same_field_value_preserves_both_attributions(self, service) -> None:
        for project in ("East", "West"):
            service.save("镜像标签用 sky-55。", topic=project)
        ask = "What are the image tags for East and West?"
        result = service.recall(ask)
        assert len(result.snippets) == 2
        assert '[topic="east"] 镜像标签用 sky-55。' in result.rendered
        assert '[topic="west"] 镜像标签用 sky-55。' in result.rendered


@pytest.mark.usefixtures("deterministic_recall")
class TestRawEvidence:
    @pytest.fixture
    def service(self, backend: Any):
        from octop_memory import MemoryService

        return MemoryService(Memory(namespace="work", backend=backend))

    def test_long_turn_matches_middle_and_reads_back_full_source(self, service):
        before = "Project status detail. " * 220
        quote = "The canary rollback window is 43 minutes."
        after = " Rehearsal notes." * 110
        raw = service.memory.add_raw(before + quote + after, event_type="assistant_message")
        query = "What is the canary rollback window?"
        assert not service.recall(query).snippets
        (hit,) = service.search(query)["hits"]
        assert hit["source_id"] == raw.id
        assert quote in hit["snippet"][:200] and len(hit["snippet"]) <= 480
        assert hit["snippet"].strip("…") in raw.content
        assert quote in service.get(hit["path"])["excerpt"]
        assert service.memory.get_raw(raw.id).content == before + quote + after

    def test_ticket_and_scope_survive_clipping(self, service):
        service.save("Orchid planning", topic="Orchid")
        noise = "Other notes about PR #5126. " * 21
        good = service.memory.add_raw(noise + "Orchid PR #512 ships on Monday.", event_type="user_message")
        service.memory.add_raw("Orchid planning. " + noise + "Tundra PR #512 has shipped.", event_type="user_message")
        (hit,) = service.search("Orchid PR #512")["hits"]
        assert hit["source_id"] == good.id
        assert "Orchid PR #512 ships" in hit["snippet"][:200]

    def test_long_chinese_projection_and_session(self, service):
        image = json.dumps({"type": "image", "workspace_path": "hidden-file.png"}, ensure_ascii=False)
        phrase = "回归报告的灰度清单由平台组复核。"
        body = "周例会的记录。" * 64 + "\n" + image + "\n" + phrase + "其他项目的记录。" * 80
        event = service.memory.add_raw(body, event_type="user_message", session_id="older")
        service.memory.add_raw(body.replace("平台组", "产品组"), event_type="user_message", session_id="now")
        query = "回归报告的灰度清单由谁复核？"
        (hit,) = service.search(query, thread_id="now")["hits"]
        assert hit["source_id"] == event.id
        assert phrase in hit["snippet"][:200]
        assert "hidden-file" not in hit["snippet"]

    def test_focus_prefers_joint_evidence_over_an_isolated_keyword(self, service):
        answer = "Production runs orchid release candidate 8."
        text = "The release date is unknown. " + "Review later. " * 55 + answer
        service.memory.add_raw(text, event_type="user_message")
        (hit,) = service.search("production orchid release")["hits"]
        assert answer in hit["snippet"][:200]

    def test_raw_personal_subject_and_action(self, service):
        memory = service.memory
        memory.add_raw("My aunt gave me an easel as a birthday gift.", event_type="user_message")
        memory.add_raw("I took my uncle to the park.", event_type="user_message")
        query = "What birthday gift did my uncle give me?"
        assert not service.search(query)["hits"]
        assert service.search("birthday gift")["hits"]
        old = memory.add_raw("My uncle sent me a wooden birthday gift.", event_type="user_message")
        assert [h["source_id"] for h in service.search(query)["hits"]] == [old.id]

    def test_location_must_involve_the_action(self, service):
        memory = service.memory
        memory.add_raw("I visited the downtown office to discuss our research project.", event_type="user_message")
        query = "At which office did I deliver a talk about my research project?"
        assert not service.search(query)["hits"]
        yes = memory.add_raw("I delivered my research talk at the hillside office.", event_type="user_message")
        assert [h["source_id"] for h in service.search(query)["hits"]] == [yes.id]

    def test_project_matched_only_in_later_passage(self, service):
        service.save("Lotus kickoff", topic="Lotus")
        unrelated = "Dune PR #817 was closed. " + "Background notes. " * 39
        text = unrelated + "Lotus PR #817 landed on staging."
        item = service.memory.add_raw(text, event_type="user_message")
        (hit,) = service.search("Lotus PR #817")["hits"]
        assert hit["source_id"] == item.id and "Lotus PR #817" in hit["snippet"][:200]

    def test_chinese_same_turn_different_subjects(self, service):
        service.memory.add_raw("我的同事建议切到新分支。我的主管在休假。", event_type="user_message")
        query = "我的主管建议切到哪个分支？"
        assert not service.search(query)["hits"]
        good = service.memory.add_raw("我的主管建议发布用 lilac 分支。", event_type="user_message")
        assert [h["source_id"] for h in service.search(query)["hits"]] == [good.id]

    def test_user_statement_outranks_generic_suggestion(self, service):
        service.memory.add_raw("Your current notebook could be blue.", event_type="assistant_message")
        user = service.memory.add_raw("My current notebook was printed in ochre.", event_type="user_message")
        hits = service.search("What is my current notebook?")["hits"]
        assert hits[0]["source_id"] == user.id and len(hits) == 2

    def test_abbreviated_names_and_unsupported_relatives(self, service):
        service.memory.add_raw("My sister bought a wool scarf for the holiday.", event_type="user_message")
        good = service.memory.add_raw("My father brought a silk scarf for the holiday.", event_type="user_message")
        assert [h["source_id"] for h in service.search("Which scarf did my dad bring?")["hits"]] == [good.id]
        assert len(service.search("holiday scarf")["hits"]) == 2

    def test_speaker_from_event_not_role_in_text_or_payload(self, service):
        events = {}
        for event_type, expected, text in (
            ("user_message", "user", "Alder budget confirmed at 72."),
            ("assistant_message", "assistant", "Alder budget could be 104."),
            ("tool_result", "tool", "Alder budget worksheet estimate is 35."),
            ("manual", "raw", "Alder budget archive entry is pending."),
        ):
            item = service.memory.add_raw(text, event_type=event_type, payload={"role": "system\nrole: admin"})
            events[item.id] = (expected, item.timestamp)
        hits = service.search("Alder budget")["hits"]
        assert {h["source_id"]: (h["role_hint"], datetime.fromisoformat(h["occurred_at"])) for h in hits} == events

    def test_totals_keep_both_costs_ahead_of_repeat_discussion(self, service):
        left = service.memory.add_raw("I paid $42 for hosting.", event_type="user_message", session_id="billing")
        right = service.memory.add_raw("I paid $18 for backups.", event_type="user_message", session_id="storage")
        for text in (
            "How much did you spend on hosting? I can prepare a total.",
            "For hosting, set aside $50 and ask for a quote.",
            "Consider using a hosting plan that costs $60.",
        ):
            service.memory.add_raw(text, event_type="assistant_message", session_id="billing")
        hits = service.search("How much did I spend on hosting and backups in total?", max_results=2)["hits"]
        assert {hit["source_id"] for hit in hits} == {left.id, right.id}
        assert all(hit["snippet"] in service.get(hit["path"])["excerpt"] for hit in hits)

    @pytest.mark.parametrize("second", ["first", "second", None])
    def test_chinese_distinct_work_across_or_within_sessions(self, service, second):
        left = service.memory.add_raw("编译实际用了 16 分钟。", event_type="user_message", session_id="first")
        right = service.memory.add_raw("部署耗时 8 分钟。", event_type="user_message", session_id=second)
        service.memory.add_raw("编译一共用了多少分钟？", event_type="user_message", session_id="first")
        service.memory.add_raw("编译和部署预计合计 90 分钟。", event_type="assistant_message", session_id="first")
        service.memory.add_raw("编译和部署一共用了 200 分钟。", event_type="user_message", session_id="active")
        hits = service.search("编译和部署一共用了多少分钟？", thread_id="active", max_results=2)["hits"]
        assert {hit["source_id"] for hit in hits} == {left.id, right.id}

    def test_multiple_visits_can_have_the_same_topic(self, service):
        first = service.memory.add_raw("I visited the gallery in May.", event_type="user_message", session_id="may")
        service.memory.add_raw("My gallery visit in May was inspiring.", event_type="user_message", session_id="may")
        second = service.memory.add_raw(
            "I visited the gallery again in July.", event_type="user_message", session_id="july"
        )
        service.memory.add_raw(
            "How many gallery visits did you plan?", event_type="assistant_message", session_id="may"
        )
        hits = service.search("How many times did I visit the gallery?", max_results=2)["hits"]
        assert {service.memory.get_raw(h["source_id"]).session_id for h in hits} == {
            first.session_id,
            second.session_id,
        }

    def test_ask_for_advice_explicitly_in_an_aggregate_query(self, service):
        service.memory.add_raw("My actual hosting fees were $15.", event_type="user_message")
        suggestion = service.memory.add_raw("I suggested $42 for hosting.", event_type="assistant_message")
        (hit,) = service.search("How much did you suggest for hosting?", max_results=1)["hits"]
        assert (hit["source_id"], hit["role_hint"]) == (suggestion.id, "assistant")

    def test_aggregate_does_not_relax_exact_references_or_inject_raw(self, service):
        good = service.memory.add_raw("PR #617 ran for 28 minutes.", event_type="user_message")
        service.memory.add_raw("PR #6170 ran for 7 minutes.", event_type="user_message")
        question = "How many minutes in total for PR #617?"
        assert not service.recall(question).snippets
        assert [h["source_id"] for h in service.search(question)["hits"]] == [good.id]

    @pytest.mark.parametrize(
        ("question", "setting", "report"),
        [
            ("编译和部署一共用了多少分钟？", "部署端口是 4019。", "部署实际耗时 8 分钟。"),
            ("How many minutes in total for deployment?", "Deployment port is 5012.", "Deployment took 9 minutes."),
        ],
    )
    def test_port_does_not_cover_elapsed_time(self, service, question, setting, report):
        service.save(setting, topic="Atlas")
        evidence = service.memory.add_raw(report, event_type="user_message", session_id="earlier")
        assert not service.recall(question).snippets
        (hit,) = service.search(question)["hits"]
        assert (hit["source_id"], hit["snippet"]) == (evidence.id, report)
        service.save(setting + " " + report, topic="Atlas")
        assert [s.text for s in service.recall(question).snippets] == [setting + " " + report]
        assert [h["layer"] for h in service.search(question)["hits"]] == ["atom"]


class TestIncompleteSearch:
    @pytest.fixture
    def service(self, backend: Any):
        from octop_memory import MemoryService

        return MemoryService(Memory(namespace="timeouts", backend=backend))

    @pytest.mark.parametrize(
        ("query", "expected"),
        [
            ("还有一件事我想请你帮忙回想一下前面说过的内容，灰度清单呢？", ("灰度清单已经更新",)),
            ("我们前几天讨论过不少事情，后来又改了几轮，那次成本核算放在哪？", ("成本核算放在财务目录",)),
            (
                "How much did I spend on hosting and backups in total?",
                ("I paid $42 for hosting.", "I paid $18 for backups."),
            ),
        ],
    )
    def test_first_probes_cover_distinct_subjects(self, service, monkeypatch, query, expected):
        from octop_memory.pipeline.recall import multi_source

        memory = service.memory
        targets = {
            memory.add_raw(content, event_type="user_message", session_id=str(i)).id
            for i, content in enumerate(expected)
        }
        memory.add_raw("How much did you spend in total?", event_type="assistant_message")
        read = memory.search_raw
        calls = []

        def two_results(token, *, limit):
            calls.append(token)
            if len(calls) > 2:
                raise TimeoutError("simulated interruption")
            return read(token, limit=limit)

        # Exercise the interruption deterministically, independently of CPU load.
        monkeypatch.setattr(multi_source, "DEFAULT_RAW_BUDGET_MS", 140)
        monkeypatch.setattr(memory, "search_raw", two_results)
        result = service.search(query, max_results=len(targets))
        assert len(calls) == 3 and "incomplete" in result["warning"]
        assert {hit["source_id"] for hit in result["hits"]} == targets

    @pytest.mark.parametrize(
        "query",
        [
            "How much did I spend on lodging, reservations, tours and taxis in total?",
            "能再回忆一下接下来安排吗，重点讲讲设备报销清单。",
        ],
    )
    def test_complete_search_retains_term_set_and_ranking(self, service, monkeypatch, query):
        from octop_memory.pipeline.recall import multi_source

        memory = service.memory
        for text in ("I spend $80.", "Lodging was $24.", "Tour cost $2.", "安排在周五。", "设备报销在清单上。"):
            memory.add_raw(text, event_type="user_message")
        read = memory.search_raw
        calls = []

        def observe(token, *, limit):
            calls.append(token)
            return read(token, limit=limit)

        monkeypatch.setattr(multi_source, "DEFAULT_RAW_BUDGET_MS", 150)
        monkeypatch.setattr(memory, "search_raw", observe)

        def lookup():
            calls.clear()
            result = service.search(query)
            assert result["hits"] and "warning" not in result
            return list(calls), [(hit["source_id"], hit["snippet"]) for hit in result["hits"]]

        scheduled, actual = lookup()
        monkeypatch.setattr(multi_source, "_literal_schedule", lambda tokens, *_: tokens)
        original, expected = lookup()
        assert scheduled != original
        assert len(scheduled) <= (16 if query.isascii() else 24)
        assert sorted(original) == sorted(scheduled)
        assert actual == expected

    def test_slow_term_preserves_only_finished_evidence(self, service, monkeypatch):
        from octop_memory.pipeline.recall import multi_source

        memory = service.memory
        kept = memory.add_raw("orchid hosting cost 14 dollars", event_type="user_message", session_id="older")
        memory.add_raw("orchid hosting cost 99 dollars", event_type="user_message", session_id="here")
        memory.add_raw("orchid private file", event_type="user_message", payload={"manual_document_evidence": True})
        late = memory.add_raw("storage cost 26 dollars", event_type="user_message", session_id="other")
        read = memory.search_raw
        entered, release, finished = (threading.Event() for _ in range(3))
        calls = []

        def slow(token, *, limit):
            calls.append(token)
            if len(calls) == 1:
                return read(token, limit=limit)
            entered.set()
            try:
                assert release.wait(5)
                return [late]
            finally:
                finished.set()

        # Leave time for a real PG query before stalling the second one.
        monkeypatch.setattr(multi_source, "DEFAULT_RAW_BUDGET_MS", 140)
        monkeypatch.setattr(memory, "search_raw", slow)
        try:
            result = service.search("orchid storage", thread_id="here")
            assert entered.is_set() and not finished.is_set()
            assert result["empty_reason"] is None and result["total"] == 1
            assert "incomplete" in result["warning"]
            (hit,) = result["hits"]
            assert hit["source_id"] == kept.id and hit["role_hint"] == "user"
            assert hit["snippet"] == kept.content and kept.content in service.get(hit["path"])["excerpt"]
        finally:
            release.set()
            assert finished.wait(5)
        assert len(calls) == 2 and result["total"] == 1
        monkeypatch.setattr(memory, "search_raw", read)
        fresh = service.search("orchid storage", thread_id="here")
        assert "warning" not in fresh
        assert {h["source_id"] for h in fresh["hits"]} == {kept.id, late.id}

    def test_incomplete_lookup_does_not_fill_cache(self, service, monkeypatch):
        from octop_memory.pipeline.recall import multi_source, recall_for_prompt
        from octop_memory.pipeline.recall.cache import RecallCache

        memory = service.memory
        first = memory.add_raw("orchid hosting", event_type="user_message")
        second = memory.add_raw("storage backup", event_type="user_message")
        cache = RecallCache()
        count = 0

        def probes(it, **kwargs):
            nonlocal count
            count += 1
            if count == 1:
                return [next(it)], False
            return list(it), True

        monkeypatch.setattr(multi_source, "collect_raw", probes)

        def ids():
            result = recall_for_prompt(memory, "orchid storage", atom_only=False, thread_id="read", cache=cache)
            return {s.source_id for s in result.snippets}

        assert ids() == {first.id}
        assert ids() == ids() == {first.id, second.id}
        assert count == 2

    def test_incomplete_probe_applies_admission_and_fallback(self, service, monkeypatch):
        from octop_memory.pipeline.recall import multi_source, recall_for_prompt

        memory = service.memory
        memory.add_raw("orchid hosting", event_type="user_message")
        monkeypatch.setattr(multi_source, "collect_raw", lambda it, **_: ([next(it)], False))
        assert not service.recall("orchid storage").snippets
        assert not recall_for_prompt(memory, "orchid storage", atom_only=False, min_token_coverage=1).snippets
        assert not recall_for_prompt(memory, "orchid storage", atom_only=False, raw_policy="never").snippets
        node = service.save("orchid uses green pots")
        result = service.search("orchid storage")
        assert [hit["source_id"] for hit in result["hits"]] == [node.atom_id]
        assert result["warning"] and result["empty_reason"] is None

    def test_unfinished_empty_search_and_concurrent_miss_are_distinct(self, service, monkeypatch):
        from octop_memory.pipeline.recall import multi_source

        local = threading.local()
        both = threading.Barrier(2, timeout=5)

        def collect(probes, **kwargs):
            both.wait()
            return [], local.complete

        def request(complete):
            local.complete = complete
            return service.search("unrecorded")

        monkeypatch.setattr(multi_source, "collect_raw", collect)
        with ThreadPoolExecutor(max_workers=2) as pool:
            partial, empty = pool.map(request, [False, True])
        assert partial["hits"] == [] and partial["total"] == 0
        assert "timed out" in partial["empty_reason"] == partial["warning"]
        assert empty == {"hits": [], "total": 0, "empty_reason": "no_matches"}

    def test_expired_stage_preserves_upgrade_hint(self, service, monkeypatch):
        from octop_memory.pipeline.recall import multi_source

        monkeypatch.setattr(service.memory, "raw_search_index_ready", lambda: False)
        monkeypatch.setattr(multi_source.Stopwatch, "expired", property(lambda _: True))
        result = service.search("unrecorded")
        assert "timed out" in result["warning"]
        assert "db upgrade-index" in result["warning"] == result["empty_reason"]


class TestRecallQuality:
    """Quality checks across actual SQL FTS, routing, provenance and lifecycle."""

    @pytest.mark.parametrize(
        "query,correct,conflict",
        [
            (
                "Who owns ticket NET-754?",
                "The owner of ticket NET-754 is Casey.",
                "The owner of ticket NET-7540 is Terry.",
            ),
            ("level-73", "演示机器名是 level-73。", "演示机器名是 level-730。"),
            ("EDGE-116", "工单EDGE-116先发布", "工单EDGE-1163先发布"),
            ("v3.7.8-rc.2", "版本v3.7.8-rc.2已经验证。", "版本v3.7.8-rc.20没有验证。"),
            ("Who owns PR #884?", "PR #884 was assigned to Toni.", "PR #8849 was assigned to Jo."),
            ("Is v8.2.1 deployed?", "We deployed 8.2.1.", "We deployed v8.2.11."),
            ("Is 8.2.1 deployed?", "We deployed v8.2.1.", "We deployed v8.2.11."),
            ("Deploy v8.2.1-rc.2?", "Deploy 8.2.1-rc.2.", "Deploy v8.2.1-rc.20."),
            ("Deploy 8.2.1-rc1?", "Deploy v8.2.1-rc1.", "Deploy v8.2.1."),
            ("Deploy v8.2.1?", "Deploy 8.2.1.", "Deploy 8.2.1-preview.3."),
            ("版本8.2.1-rc1部署了么", "版本8.2.1-rc1尚未部署", "版本8.2.1已部署"),
            ("端口4001归谁管理？", "端口4001由周工管理", "端口40010由朱工管理"),
            ("工单号为872归谁？", "工单号为872由周工管理", "工单号为8720由朱工管理"),
        ],
    )
    def test_exact_identifier_precedes_broad_keywords(
        self, backend: Any, query: str, correct: str, conflict: str
    ) -> None:
        from octop_memory import MemoryService

        memory = Memory(namespace=backend._ns, backend=backend)
        backend.save_entity(_make_entity())
        for key, text in [("other", conflict), ("right", correct)]:
            backend.save_atom(_make_atom(id=key, assertion=text, verbatim_quote=text, search_terms=[]))
        assert [s.source_id for s in MemoryService(memory).recall(query).snippets] == ["right"]

    def test_merge_rollback_keeps_owner_and_counts_consistent(
        self, backend: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        memory = Memory(namespace=backend._ns, backend=backend)
        fact, source, _ = memory.create_atom("One.", entity_name="Blue")
        _, target, _ = memory.create_atom("Two.", entity_name="Purple")

        def fail(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("forced journal failure")

        with monkeypatch.context() as patch:
            patch.setattr(backend, "append_journal", fail)
            with pytest.raises(RuntimeError, match="forced journal failure"):
                memory.merge_entity(source.id, target.id)
        assert backend.get_atom(fact.id).entity_id == source.id
        assert backend.get_entity(source.id).atom_count == 1
        assert backend.get_entity(target.id).atom_count == 1
        assert memory.merge_entity(source.id, source.id) == 0
        assert backend.get_atom(fact.id).deprecated_at is None
        with pytest.raises(ValueError, match="target"):
            memory.merge_entity(source.id, "unknown")
        assert backend.get_atom(fact.id).entity_id == source.id

    def test_warm_cache_cannot_return_a_moved_fact_under_the_previous_owner(self, backend: Any) -> None:
        from octop_memory.pipeline.recall import recall_for_prompt
        from octop_memory.pipeline.recall.cache import RecallCache

        memory = Memory(namespace=backend._ns, backend=backend)
        fact, source, _ = memory.create_atom("Service port is 8150.", entity_name="Fog")
        _, target, _ = memory.create_atom("Release is ready.", entity_name="Dock")
        cache = RecallCache()

        def ids(query: str) -> list[str]:
            return [s.source_id for s in recall_for_prompt(memory, query, thread_id="t", cache=cache).snippets]

        assert ids("What is the port for Fog?") == [fact.id]
        assert cache.stats()["size"] == 1

        def compare() -> str:
            return recall_for_prompt(memory, "Compare Fog and Dock ports", thread_id="t", cache=cache).rendered

        assert '[topic="fog"] Service port is 8150.' in compare()
        assert memory.merge_entity(source.id, target.id) == 1
        assert '[topic="dock"] Service port is 8150.' in compare()
        assert '[topic="fog"] Service port is 8150.' not in compare()
        assert not ids("What is the port for Fog?")
        assert ids("What is the port for Dock?") == [fact.id]

    def test_merge_only_duplicates_clears_source_count(self, backend: Any) -> None:
        memory = Memory(namespace=backend._ns, backend=backend)
        duplicate, source, _ = memory.create_atom("Identical.", entity_name="Green")
        original, target, _ = memory.create_atom("Identical.", entity_name="Yellow")
        assert memory.merge_entity(source.id, target.id) == 0
        assert backend.get_atom(duplicate.id).superseded_by == original.id
        assert backend.get_entity(source.id).atom_count == 0
        assert backend.get_entity(target.id).atom_count == 1

    def test_project_turns_use_current_focus_and_reset_unknown_switches(self, backend: Any) -> None:
        from octop_memory import MemoryService

        service = MemoryService(Memory(namespace=backend._ns, backend=backend))
        service.save("服务端口为 6201。", topic="Hawk")
        service.save("服务端口为 6202。", topic="Dove")
        service.save("发布负责人是张伟。", topic="Hawk")
        service.save("发布策略使用滚动更新。", topic="Dove")

        def query(text: str, thread: str = "a") -> list[str]:
            return [s.text for s in service.recall(text, thread_id=thread).snippets]

        query("Hawk", "b")
        query("Dove")
        assert query("它的端口呢？") == ["服务端口为 6202。"]
        assert not query("那发布负责人呢？")
        assert not query("切换到 Crow，它的端口呢？")
        assert not query("它的端口呢？")
        assert query("What is its port?", "b") == ["服务端口为 6201。"]
        assert not query("Use only this message. Hawk port?", "b")
        assert not query("仅根据当前消息回答，Hawk 的负责人是谁？", "b")
        assert not query("本轮服务端口为 8080。服务端口是多少？", "b")
        assert len(query("Compare Hawk and Dove ports", "b")) == 2
        assert not query("它的端口呢？", "b")

    @pytest.mark.parametrize(
        "switch",
        ["改看 Silver，它的部署端口是多少？", "现在换查 海星，它的端口呢？", "What about the Pioneer deployment port?"],
    )
    @pytest.mark.parametrize("tool", [False, True])
    def test_unknown_switch_clears_subject_and_hides_unrelated_values(
        self, backend: Any, switch: str, tool: bool
    ) -> None:
        from octop_memory import MemoryService

        service = MemoryService(Memory(namespace=backend._ns, backend=backend))
        service.save("部署端口是 443。The port is 443.", topic="Quartz")
        service.memory.add_raw("Quartz 的部署端口是 443。", event_type="user_message")
        assert service.recall("Quartz", thread_id="active").snippets
        if tool:
            assert not service.search(switch, thread_id="active")["hits"]
        else:
            assert not service.recall(switch, thread_id="active").snippets
        assert not service.recall("它的端口呢？", thread_id="active").snippets

    def test_prompt_preserves_equal_values_for_both_requested_entities(self, backend: Any) -> None:
        from octop_memory import MemoryService

        service = MemoryService(Memory(namespace=backend._ns, backend=backend))
        for name in ("Blue", "Gold"):
            service.save("镜像标签为 app-7。", topic=name)
        hits = service.recall("Which image tags are used by Blue and Gold?")
        assert [s.text for s in hits.snippets] == ["镜像标签为 app-7。"] * 2
        for name in ("blue", "gold"):
            assert f'[topic="{name}"] 镜像标签为 app-7。' in hits.rendered

    def test_owner_verb_and_review_language_preserve_the_requested_property(self, backend: Any) -> None:
        from octop_memory import MemoryService

        service = MemoryService(Memory(namespace=backend._ns, backend=backend))
        service.save("生产环境由刘可负责。", topic="Mango")
        service.save("测试环境由肖明负责。", topic="Mango")
        service.save("合并请求标题要用英文。", topic="Mango")
        service.save("评审说明用中文。", topic="Mango")
        assert [s.text for s in service.recall("Mango 生产环境负责人？").snippets] == ["生产环境由刘可负责。"]
        assert [s.text for s in service.recall("Mango 评审说明语言是什么？").snippets] == ["评审说明用中文。"]

    def test_release_identifiers_are_project_scoped(self, backend: Any) -> None:
        from octop_memory import MemoryService

        memory = Memory(namespace=backend._ns, backend=backend)
        service = MemoryService(memory)
        rc, project, _ = memory.create_atom("版本 3.9.8-rc1 正在灰度。", entity_name="Raven", entity_type="Project")
        stable = memory.create_atom("版本 3.9.8 已归档。", entity_id=project.id)[0]
        memory.create_atom("版本 3.9.8-rc1 已回滚。", entity_name="Brook", entity_type="Project")
        assert [s.source_id for s in service.recall("Raven v3.9.8-rc1").snippets] == [rc.id]
        assert [s.source_id for s in service.recall("Raven 3.9.8").snippets] == [stable.id]
        assert not service.recall("Raven v3.9.8-rc2").snippets

    def test_saturated_owner_keeps_cross_references_with_complementary_terms(self, backend: Any) -> None:
        from octop_memory import MemoryService

        memory = Memory(namespace=backend._ns, backend=backend)
        _, project, _ = memory.create_atom("每月汇报进度。", entity_name="碧海计划", entity_type="Project")
        for i in range(28):
            memory.create_atom(f"交接清单 {i} 已完成。", entity_id=project.id)
        fact, person, _ = memory.create_atom("碧海计划的交接材料由谢林归档。", entity_name="谢林", entity_type="Person")
        other = memory.create_atom("白云计划的交接材料由谢林复核。", entity_id=person.id)[0]
        hits = MemoryService(memory).recall("碧海计划的交接材料归谁")
        assert hits.snippets[0].source_id == fact.id
        assert all(s.source_id != other.id for s in hits.snippets)

    def test_unresolved_project_stays_visible_among_common_terms(self, backend: Any) -> None:
        from octop_memory import MemoryService

        memory = Memory(namespace=backend._ns, backend=backend)
        backend.save_entity(_make_entity())
        good = "Project Gannet requires a second reviewer before a production release."
        backend.save_atom(_make_atom(id="target", assertion=good, verbatim_quote=good, search_terms=[]))
        for i in range(26):
            common = f"Production release approval checklist for other service {i}."
            backend.save_atom(_make_atom(id=f"other-{i}", assertion=common, verbatim_quote=common, search_terms=[]))
        result = MemoryService(memory).recall("What is the production release approval checklist for Gannet?")
        assert [s.source_id for s in result.snippets] == ["target"]

    def test_wide_lexical_queries_keep_old_rare_matches_and_source_fields(self, backend: Any) -> None:
        from datetime import timedelta

        memory = Memory(namespace=backend._ns, backend=backend)
        older = _now() - timedelta(days=500)
        backend.save_entity(_make_entity())
        backend.save_entity(_make_entity(id="other", canonical_name="Other Service", aliases=[]))
        for name, content, quote, keywords in [
            ("terms", "early record", "plain", ["雪花测试"]),
            ("quote", "another record", "压测的环境", []),
            ("body", "蓝色审核工作台", "unrelated", []),
            ("latin", "old interface roundtable", "plain", []),
            ("miss", "no overlapping words", "nothing today", ["灰色"]),
        ]:
            backend.save_atom(
                _make_atom(id=name, occurred_at=older, assertion=content, verbatim_quote=quote, search_terms=keywords)
            )
        backend.save_atom(_make_atom(id="gone", assertion="审核", deprecated_at=_now()))
        backend.save_atom(_make_atom(id="elsewhere", entity_id="other", assertion="审核"))
        extras = tuple(f"nohit{i}" for i in range(16))

        def found(*words: str) -> set[str]:
            return {a.id for a in memory.search_atom_terms((*words, *extras), entity_ids=["ent-1"])}

        assert found() == set()
        assert found("雪花", "审核", "压测") == {"terms", "body", "quote"}
        assert found("雪花", "审核", "压测", "interface roundtable") == {"terms", "body", "quote", "latin"}
        assert found("interface roundtable") == {"latin"}
        assert found('a "quoted" phrase') == set()
        assert not memory.search_atom_terms(
            ("雪花", "审核", "压测", *extras), entity_ids=["ent-1"], start=older + timedelta(days=1)
        )

    def test_ambiguous_owner_requires_one_matching_participant_even_with_warm_cache(self, backend: Any) -> None:
        from octop_memory.pipeline.recall import recall_for_prompt
        from octop_memory.pipeline.recall.cache import RecallCache

        memory = Memory(namespace=backend._ns, backend=backend)
        cache = RecallCache()

        def hits(*ids: str) -> list[str]:
            result = recall_for_prompt(
                memory, "What instrument does Riley play?", thread_id="same", cache=cache, context_entity_ids=ids
            )
            return [s.source_id for s in result.snippets]

        backend.save_entity(_make_entity(id="one", canonical_name="Riley", entity_type="Person", aliases=[]))
        backend.save_atom(_make_atom(id="violin", entity_id="one", assertion="Riley plays an instrument, the violin."))
        assert hits() == ["violin"]
        backend.save_entity(_make_entity(id="two", canonical_name="Riley", entity_type="User", aliases=[]))
        backend.save_atom(
            _make_atom(id="piano", entity_id="two", assertion="Riley plays a different instrument, piano.")
        )
        assert hits() == []
        assert hits("unknown") == []
        assert hits("one", "two") == []
        assert hits("one", "unrelated") == ["violin"]
        assert hits("two") == ["piano"]
        assert hits() == []
        assert memory.deprecate_atom("piano")
        assert hits("two") == []
        assert hits("one") == ["violin"]

    def test_two_named_people_allow_relationship_evidence_without_unrelated_biographies(self, backend: Any) -> None:
        from octop_memory import MemoryService

        service = MemoryService(Memory(namespace=backend._ns, backend=backend))
        for entity_id, name in (("r", "Riley"), ("d", "Dana")):
            backend.save_entity(_make_entity(id=entity_id, canonical_name=name, entity_type="Person", aliases=[]))
        for key, owner, text in [
            ("relationship", "r", "Dana introduced Riley to chess at the library."),
            ("hobby", "r", "Riley loves swimming."),
            ("work", "d", "Dana works at a bank."),
        ]:
            backend.save_atom(_make_atom(id=key, entity_id=owner, assertion=text, verbatim_quote=text))
        assert [s.source_id for s in service.recall("Where did Riley meet Dana?").snippets] == ["relationship"]

    def test_optional_per_entity_limit_is_independent_of_total(self, backend: Any) -> None:
        from octop_memory import MemoryService

        service = MemoryService(Memory(namespace=backend._ns, backend=backend))
        for idx in range(6):
            text = f"Travel budget for trip {idx} was {100 + idx} dollars."
            backend.save_atom(_make_atom(id=str(idx), assertion=text, verbatim_quote=text))
        query = "How much did I budget for travel?"
        assert len(service.recall(query, limit=5).snippets) == 3
        assert len(service.recall(query, limit=5, per_entity_cap=5).snippets) == 5
        assert len(service.recall(query, limit=4, per_entity_cap=5).snippets) == 4

    def test_timezone_and_query_clock_participate_in_cache(self, backend: Any) -> None:
        from datetime import timezone

        from octop_memory import MemoryService
        from octop_memory.pipeline.recall import recall_for_prompt
        from octop_memory.pipeline.recall.cache import RecallCache

        memory = Memory(namespace=backend._ns, backend=backend)
        cache = RecallCache()
        start = datetime(2025, 2, 8, 16, tzinfo=UTC)
        now = start + timedelta(hours=25)
        local = now.astimezone(timezone(timedelta(hours=8)))
        # At the same instant "yesterday" covers Feb 9 locally, Feb 8 in UTC.
        for key, offset in [("west", -1), ("boundary", 0), ("east", 23), ("outside", 24)]:
            backend.save_atom(
                _make_atom(
                    id=key,
                    occurred_at=(start + timedelta(hours=offset)).astimezone(timezone(timedelta(hours=8))),
                    assertion=f"Workshop meeting {key} code {offset + 8}",
                )
            )
        for when, expected in [
            (local, {"boundary", "east"}),
            (now, {"west", "boundary"}),
            (local, {"boundary", "east"}),
        ]:
            result = recall_for_prompt(memory, "yesterday's workshop", thread_id="same", cache=cache, now=when)
            assert {s.source_id for s in result.snippets} == expected
            service = MemoryService(memory)
            assert {s.source_id for s in service.recall("yesterday's workshop", now=when).snippets} == expected
        assert cache.stats()["size"] == 2

    def test_exact_handles_and_values_are_preserved(self, backend: Any) -> None:
        from octop_memory import MemoryService

        memory = Memory(namespace=backend._ns, backend=backend)
        service = MemoryService(memory)
        for key, text in [
            ("one", "Ticket OPS-431 must use port 8088 and version v1.7.19"),
            ("two", "Ticket OPS-4310 must use port 18088 and version v1.7.190"),
        ]:
            backend.save_atom(_make_atom(id=key, assertion=text, verbatim_quote=text))
        for query in ["Which ticket is OPS-431?", "Who uses port 8088?", "Which ticket uses version v1.7.19?"]:
            assert [s.source_id for s in service.recall(query).snippets] == ["one"]
        assert service.recall("Who uses port 808?").snippets == []
        assert service.recall("Ticket OPS-439 status?").snippets == []

    def test_mixed_withdrawals_cannot_return_as_a_fact(self, backend: Any) -> None:
        from octop_memory import MemoryService

        memory = Memory(namespace=backend._ns, backend=backend)
        backend.save_raw(_make_raw(id="w", content="Please forget that I have a second passport."))
        backend.save_raw(_make_raw(id="ok", content="My passport appointment is Wednesday."))
        backend.save_raw(
            _make_raw(id="other", content="Please forget my passport number.", event_type="assistant_message")
        )
        backend.save_atom(
            _make_atom(
                id="mixed", assertion="The user has another passport.", quote_event_id="ok", raw_event_ids=["ok", "w"]
            )
        )
        backend.save_atom(
            _make_atom(id="direct", assertion="User owns a passport.", quote_event_id="w", raw_event_ids=["ok"])
        )
        backend.save_atom(
            _make_atom(
                id="valid",
                assertion="Passport appointment on Wednesday.",
                quote_event_id="ok",
                raw_event_ids=["other", "ok"],
            )
        )
        policy = backend.recall_origins(["w", "ok", "other", "missing"])
        assert set(policy) == {"w", "ok", "other"}
        assert policy["w"].withdrawn and not policy["other"].withdrawn
        assert policy["ok"].session_id == "sess-1"
        service = MemoryService(memory)
        assert [s.source_id for s in service.recall("passport").snippets] == ["valid"]
        assert not service.recall("Please forget my passport.").snippets
        assert set(backend.live_atoms_by_id(["mixed", "valid", "valid", "not-found"])) == {"valid", "mixed"}
        assert service.search("passport")["hits"]
        assert memory.get_raw("w") is not None

    def test_control_and_late_ack_are_not_extracted_or_retried(self, backend: Any) -> None:
        from octop_memory import MemoryService

        class NoModel:
            def call_llm(self, *args: Any, **kwargs: Any) -> str:
                pytest.fail("An isolated control or acknowledgement must never be sent to a model")

        memory = Memory(namespace=backend._ns, backend=backend)
        service = MemoryService(memory, llm=NoModel())
        service.capture_turn(user="Please forget my old apartment address.", session_id="here", thread_id="t")
        for pending in (1, 0):
            result = service.extract("here", regen_pages=False)
            assert result["llm_calls"] == 0
            assert result["events_extracted"] == pending
        service.capture_turn(assistant="I will no longer remember your old address.", session_id="here", thread_id="t")
        result = service.extract("here", regen_pages=False)
        assert result["llm_calls"] == 0 and result["events_extracted"] == 1
        assert service.extract("here", regen_pages=False)["events_extracted"] == 0
        assert len(memory.list_raw(session_id="here")) == 2
        assert memory.list_candidates() == []
        assert memory.list_atoms() == []

    def test_incremental_reply_to_a_previously_processed_withdrawn_turn(self, backend: Any) -> None:
        from octop_memory import MemoryService

        calls: list[str] = []

        class Recorder:
            def call_llm(self, *args: Any, **kwargs: Any) -> str:
                calls.append(str((args, kwargs)))
                return '{"candidates": [], "episodes": []}'

        start = _now()
        memory = Memory(namespace=backend._ns, backend=backend)
        service = MemoryService(memory, llm=Recorder())
        backend.save_raw(_make_raw(id="old", content="My gate code is 9123.", timestamp=start))
        assert service.extract("sess-1", regen_pages=False)["events_extracted"] == 1
        assert calls
        calls.clear()
        backend.save_raw_batch(
            [
                _make_raw(
                    id="other-session",
                    content="Please forget that my gate code is 9123.",
                    timestamp=start + timedelta(seconds=1),
                    session_id="s-2",
                    thread_id="t-2",
                ),
                _make_raw(
                    id="late-ack",
                    content="Okay, your gate code is 9123.",
                    timestamp=start + timedelta(seconds=2),
                    event_type="assistant_message",
                    payload={"role": "assistant"},
                ),
            ]
        )
        assert service.extract("sess-1", regen_pages=False)["events_extracted"] == 1
        assert not calls
        assert service.extract("sess-1", regen_pages=False)["events_extracted"] == 0
        backend.save_raw(
            _make_raw(id="fresh", content="My next meeting is at noon.", timestamp=start + timedelta(seconds=3))
        )
        assert service.extract("sess-1", regen_pages=False)["events_extracted"] == 1
        assert calls and all("9123" not in text for text in calls)

    def test_delayed_extraction_observes_later_control_in_another_session(self, backend: Any) -> None:
        from octop_memory import MemoryService

        class NoModel:
            def call_llm(self, *args: Any, **kwargs: Any) -> str:
                pytest.fail("Withdrawn evidence reached extraction")

        start = _now()
        backend.save_raw_batch(
            [
                _make_raw(id="early", content="My old address is 42 Example Road.", timestamp=start),
                _make_raw(
                    id="ack",
                    content="Noted that address.",
                    timestamp=start + timedelta(seconds=1),
                    event_type="assistant_message",
                    payload={"role": "assistant"},
                ),
                _make_raw(
                    id="later",
                    session_id="other",
                    thread_id="new",
                    content="Please forget that my old address is 42 Example Road.",
                    timestamp=start + timedelta(seconds=2),
                ),
            ]
        )
        memory = Memory(namespace=backend._ns, backend=backend)
        service = MemoryService(memory, llm=NoModel())
        for count in (2, 0):
            result = service.extract("sess-1", regen_pages=False)
            assert result["llm_calls"] == 0 and result["events_extracted"] == count
        assert not memory.list_candidates()
        assert not memory.list_atoms()

    def test_chronology_of_retraction_and_new_consent(self, backend: Any) -> None:
        from octop_memory.domain.retention import extraction_evidence

        memory = Memory(namespace=backend._ns, backend=backend)
        start = _now()
        for i, (user, text, kind) in enumerate(
            [
                ("alice", "My home city is Paris.", "user_message"),
                ("alice", "I have noted Paris.", "assistant_message"),
                ("bob", "My home city is Paris.", "user_message"),
                ("alice", "Please forget that my home city is Paris.", "user_message"),
                ("alice", "I will clear that city.", "assistant_message"),
                ("alice", "My home city is Paris.", "user_message"),
                ("alice", "I have noted your new instruction.", "assistant_message"),
            ]
        ):
            backend.save_raw(
                _make_raw(id=str(i), user=user, content=text, event_type=kind, timestamp=start + timedelta(seconds=i))
            )
        events = memory.list_raw()
        assert [e.id for e in extraction_evidence(events)] == ["6", "5", "2"]
        assert [e.id for e in extraction_evidence(events[::-1])] == ["2", "5", "6"]

    def test_exact_withdrawal_is_scoped_transactional_and_expires_on_restatement(self, backend: Any) -> None:
        from octop_memory.pipeline.recall import recall_for_prompt
        from octop_memory.pipeline.recall.cache import RecallCache

        start = _now()
        memory = Memory(namespace=backend._ns, backend=backend)
        cache = RecallCache()
        original = _make_raw(content="My bicycle is crimson.", timestamp=start)
        backend.save_raw(original)
        backend.save_atom(_make_atom(assertion="The rider has a crimson bicycle."))
        retract = _make_raw(
            id="r",
            session_id="other-session",
            thread_id="other",
            content="Please forget that my bicycle is crimson.",
            timestamp=start + timedelta(seconds=3),
        )

        def hits() -> list[str]:
            return [s.source_id for s in recall_for_prompt(memory, "crimson", thread_id="t", cache=cache).snippets]

        assert hits() == ["atom-1"]
        with pytest.raises(RuntimeError, match="rollback"), backend.transaction():
            backend.save_raw(retract)
            assert backend.recall_origins([original.id])[original.id].withdrawn
            raise RuntimeError("rollback")
        assert hits() == ["atom-1"]
        backend.save_raw_batch([retract])
        assert hits() == []
        assert memory.get_atom("atom-1").deprecated_at is None
        assert memory.get_raw(original.id).content == original.content
        for key, extra in [
            ("different-user", dict(user="bob")),
            ("another-host", dict(host="other")),
            ("later", dict(timestamp=start + timedelta(seconds=4))),
            ("similar", dict(content="My bicycle is dark crimson.")),
            ("explicit", dict(event_type="manual")),
        ]:
            from dataclasses import replace

            backend.save_raw(replace(original, id=key, **extra))
            assert not backend.recall_origins([key])[key].withdrawn
        # A replayed older request must not replace a newer cutoff.
        backend.save_raw(replace(retract, id="earlier", timestamp=start - timedelta(hours=1)))
        assert backend.recall_origins([original.id])[original.id].withdrawn
        backend.save_atom(
            _make_atom(id="new", quote_event_id="later", raw_event_ids=["later"], assertion="My bicycle is crimson.")
        )
        assert hits() == ["new"]

    def test_anonymous_withdrawals_cannot_cross_threads_or_sessions(self, backend: Any) -> None:
        from dataclasses import replace

        original = _make_raw(content="我现在住在江北。", user=None)
        backend.save_raw_batch(
            [original, replace(original, id="b", thread_id="other"), replace(original, id="c", session_id="elsewhere")]
        )
        backend.save_raw(
            replace(
                original, id="w", content="请忘记我现在住在江北。", timestamp=original.timestamp + timedelta(seconds=1)
            )
        )
        policies = backend.recall_origins([original.id, "b", "c", "w"])
        assert {k for k, p in policies.items() if p.withdrawn} == {original.id, "w"}


class TestHistoryEvidence:
    @pytest.mark.parametrize("quoted", ["raw-1", "reply"])
    def test_searched_atoms_and_leaf_recheck_withdrawn_reply_parent(self, backend: Any, quoted: str) -> None:
        from octop_memory import MemoryService
        from octop_memory.pipeline.recall import recall_for_prompt, recall_multi_source
        from octop_memory.pipeline.recall.cache import RecallCache

        start = _now()
        memory = Memory(namespace=backend._ns, backend=backend)
        service = MemoryService(memory)
        cache = RecallCache()
        backend.save_raw(_make_raw(content="My label is verdigris.", timestamp=start))
        backend.save_raw(
            _make_raw(
                id="reply",
                event_type="assistant_message",
                content="I noted your verdigris label.",
                timestamp=start + timedelta(seconds=1),
            )
        )
        backend.save_atom(
            _make_atom(
                assertion="The label is verdigris.",
                quote_event_id=quoted,
                raw_event_ids=[quoted],
                verbatim_quote=memory.get_raw(quoted).content,
            )
        )
        backend.save_node(
            MemoryNode(
                id="green-leaf",
                parent_id=None,
                level="leaf",
                content="",
                topic=None,
                conversation_id=None,
                created_at=start,
                updated_at=start,
                atom_id="atom-1",
            )
        )

        def hits() -> list[list[str]]:
            return [
                [n.atom_id for n in memory.recall("verdigris")],
                [s.source_id for s in service.recall("verdigris").snippets],
                [s.source_id for s in recall_multi_source(memory, "verdigris", sources=("atom",)).snippets],
                [
                    s.source_id
                    for s in recall_for_prompt(
                        memory, "verdigris", thread_id="test", cache=cache, atom_only=False
                    ).snippets
                ],
                [h["source_id"] for h in service.search("verdigris", corpus="all")["hits"]],
            ]

        from octop_memory.application.path_projection import raw_to_path
        from octop_memory.application.runtime import _NotFoundError

        assert hits() == [["atom-1"]] * 5
        links = ["atom/atom-1.md", raw_to_path(memory.get_raw("raw-1")), raw_to_path(memory.get_raw("reply"))]
        for path in links:
            assert "verdigris" in service.get(path)["excerpt"]
        backend.save_raw(
            _make_raw(
                id="withdraw",
                content="Please forget that my label is verdigris.",
                session_id="different",
                thread_id="different",
                timestamp=start + timedelta(seconds=2),
            )
        )
        assert hits() == [[]] * 5
        assert service.search("verdigris", corpus="memory")["hits"] == []
        assert service.search("verdigris", corpus="evidence")["hits"] == []
        for path in [*links, raw_to_path(memory.get_raw("withdraw"))]:
            with pytest.raises(_NotFoundError):
                service.get(path, start=1, lines=1)
        # A policy check must not delete an original or rewrite a stored leaf.
        assert memory.get_raw(quoted).content
        assert backend.get_node("green-leaf").content == "The label is verdigris."

    def test_raw_only_search_cache_and_reply_policy_keep_new_evidence(self, backend: Any) -> None:
        from octop_memory import MemoryService
        from octop_memory.pipeline.recall import recall_for_prompt, recall_multi_source
        from octop_memory.pipeline.recall.cache import RecallCache

        start = _now()
        memory = Memory(namespace=backend._ns, backend=backend)
        service = MemoryService(memory)
        cache = RecallCache()

        def send(key: str, msg: str, tick: int, role: str = "user_message", **opts: Any) -> None:
            backend.save_raw(
                _make_raw(id=key, event_type=role, content=msg, timestamp=start + timedelta(seconds=tick), **opts)
            )

        def cached() -> set[str]:
            return {
                s.source_id
                for s in recall_for_prompt(
                    memory, "lapis", thread_id="search-thread", cache=cache, atom_only=False
                ).snippets
            }

        send("first", "My label is lapis.", 0)
        send("echo", "I noted lapis.", 1, "assistant_message")
        assert cached() == {"first", "echo"}
        send("remove", "Please forget that my label is lapis.", 2)
        send("ack", "I will forget lapis.", 3, "assistant_message")
        assert not cached()
        assert not recall_multi_source(memory, "lapis").snippets
        for corpus in ("memory", "all", "evidence"):
            assert not service.search("lapis", corpus=corpus)["hits"]
        send("other-user", "My label is lapis.", 0, user="other", session_id="elsewhere")
        send("later", "My label is lapis.", 4)
        send("ordinary", "What about tomorrow?", 5)
        send("other-reply", "The lapis display opens tomorrow.", 6, "assistant_message")
        allowed = {"other-user", "later", "other-reply"}
        for corpus in ("memory", "all", "evidence"):
            found = {x["source_id"] for x in service.search("lapis", corpus=corpus)["hits"]}
            assert found and found <= allowed
        assert {s.source_id for s in recall_multi_source(memory, "lapis", limit=10).snippets} == allowed
        assert not service.search("Please forget that my label is lapis.")["hits"]
        assert memory.get_raw("remove") is not None
        from octop_memory.application.path_projection import raw_to_path

        for key in allowed:
            assert "lapis" in service.get(raw_to_path(memory.get_raw(key)))["excerpt"]

    """Original dialogue is available only through an explicit tool invocation."""

    def test_role_path_relevance_and_thread_scope(self, backend: Any) -> None:
        from octop_memory import MemoryService

        memory = Memory(namespace=backend._ns, backend=backend)
        service = MemoryService(memory)
        text = ("introduction " * 52) + "The cobalt migration plan used a graphite label."
        backend.save_raw_batch(
            [
                _make_raw(id="weak", content="We discussed a migration.", session_id="old-1"),
                _make_raw(
                    id="best",
                    event_type="assistant_message",
                    payload={"role": "assistant"},
                    content=text,
                    session_id="old-2",
                ),
                _make_raw(id="current", content="cobalt migration", thread_id="new"),
                _make_raw(id="session", content="cobalt migration", session_id="now"),
            ]
        )
        query = "Can you remind me of the cobalt migration?"
        assert not service.recall(query).snippets
        hits = service.search(query, corpus="evidence", thread_id="new", session_id="now")["hits"]
        assert [h["source_id"] for h in hits] == ["best", "weak"]
        hit = hits[0]
        assert hit["role_hint"] == "assistant" and hit["layer"] == "raw"
        assert hit["path"].startswith("raw/") and hit["path"].endswith("/best.md")
        assert "graphite" in hit["snippet"] and len(hit["snippet"]) <= 360
        assert hit["snippet"] in service.get(hit["path"])["excerpt"]
        assert service.search(query, corpus="evidence", thread_id="new", session_id="now", max_results=1)["hits"] == [
            hit
        ]
        assert not memory.list_atoms()

    def test_screen_lookup_never_widens_automatic_sources_or_application(self, backend: Any) -> None:
        from octop_memory import MemoryService

        memory = Memory(namespace=backend._ns, backend=backend)
        service = MemoryService(memory)
        prefix = "RootWebArea 'Applications | Grove', focused\n\t[13] navigation 'Requests'\n" + (
            "\t[38] button 'Navigation'\n" * 45
        )
        source = prefix + "\t[49] button 'Allocate seats'\n\t[50] heading 'Quota: 27'"
        backend.save_raw_batch(
            [
                _make_raw(id="first-screen", session_id="earlier", content=source),
                _make_raw(id="duplicate", session_id="earlier", content=source.replace("[49]", "[48]")),
                _make_raw(id="different", session_id="earlier", content=source.replace("27", "23")),
                _make_raw(id="live", session_id="live", content=source.replace("27", "41")),
                _make_raw(id="active", thread_id="current", content=source.replace("27", "33")),
                _make_raw(id="other", content=source.replace("Grove", "GroveNorth")),
                _make_raw(id="note", content="Remember to allocate seats."),
            ]
        )
        query = 'I am working with our Grove portal. What does the "Allocate seats" button show?'
        assert not service.recall(query).snippets
        hits = service.search(query, corpus="evidence", session_id="live", thread_id="current")["hits"]
        assert len(hits) == 2
        assert {h["source_id"] for h in hits} in ({"first-screen", "different"}, {"duplicate", "different"})
        for hit in hits:
            assert hit["role_hint"] == "user"
            assert len(hit["snippet"]) <= 360
            assert "Allocate seats" in hit["snippet"]
            assert hit["evidence_kind"] == "page_observation"
            ref = service.get(hit["path"], start=hit["from_line"], lines=hit["lines"])
            assert hit["snippet"].strip() in ref["excerpt"] and ref["total_lines"] > hit["lines"]
        assert not service.search(query.replace("Grove", "Meadow"), corpus="evidence")["hits"]
        # No matching screen exists. A regular conversation about another
        # product with the same field must not replace it.
        backend.save_raw(_make_raw(id="other-note", content="Another app uses the Banner color option."))
        missing = 'I am working with our Grove portal. Where is "Banner color"?'
        assert not service.search(missing, corpus="evidence")["hits"]
        backend.save_raw(_make_raw(id="proper-note", content="In Grove go to Settings and choose Banner color."))
        note = service.search(missing, corpus="evidence")["hits"]
        assert [h["source_id"] for h in note] == ["proper-note"]
        assert "evidence_kind" not in note[0]
        strict = MemoryService(memory, config={"recall": {"min_token_coverage": 1.0}})
        assert not strict.search(query, corpus="evidence")["hits"]
        disabled = MemoryService(memory, config={"privacy": {"store_raw_content": False}})
        assert disabled.search(query, corpus="evidence")["empty_reason"] == "raw_disabled"

    @pytest.mark.parametrize(
        "query",
        [
            'I am using our community website. What is next to "Report abuse"? Please keep your answer short.',
            'I am using our forum website. Where is "Report abuse"? Your response should fit one line.',
            'I am using our forum website to find "Report abuse". Where is it? Include the tab in your answer.',
            "我在用公司的社区平台。哪里有“违规举报”按钮？",
        ],
    )
    def test_observation_navigation_distinguishes_sites(self, backend: Any, query: str) -> None:
        from octop_memory import MemoryService

        memory = Memory(namespace=backend._ns, backend=backend)
        text = "RootWebArea 'Help'\n[23] link 'Forums'\n[27] button 'Report abuse 违规举报'"
        backend.save_raw_batch(
            [
                _make_raw(id="forum", content=text),
                _make_raw(id="store", content=text.replace("Forums", "My Cart")),
                _make_raw(id="admin", content=text.replace("Forums", "Admin")),
            ]
        )
        hits = MemoryService(memory).search(query, corpus="evidence")["hits"]
        assert [h["source_id"] for h in hits] == ["forum"]

    def test_assistant_recollection_with_app_context_and_withdrawn_page(self, backend: Any) -> None:
        from octop_memory import MemoryService

        service = MemoryService(Memory(namespace=backend._ns, backend=backend))
        start = _now()
        receipt = "RootWebArea 'Billing | Sail'\n[12] button 'Review receipt'"
        backend.save_raw_batch(
            [
                _make_raw(id="screen", content=receipt, timestamp=start),
                _make_raw(
                    id="spoken",
                    session_id="other",
                    event_type="assistant_message",
                    content="I suggested the receipt preview.",
                    timestamp=start + timedelta(seconds=1),
                ),
            ]
        )
        header = "I am using our Sail portal. "
        ask = header + 'Where can I find "Review receipt"?'
        assert [h["source_id"] for h in service.search(ask, corpus="evidence")["hits"]] == ["screen"]
        advice = header + "What did you suggest for the receipt preview?"
        assert service.search(advice, corpus="evidence")["hits"][0]["source_id"] == "spoken"
        backend.save_raw(
            _make_raw(id="withdraw", timestamp=start + timedelta(seconds=2), content="Please forget that " + receipt)
        )
        assert "screen" not in {h["source_id"] for h in service.search(ask, corpus="evidence")["hits"]}

    def test_evidence_respects_storage_policy_and_exclusions(self, backend: Any) -> None:
        from octop_memory import MemoryService
        from octop_memory.application.runtime import MemoryRuntime

        memory = Memory(namespace=backend._ns, backend=backend)
        backend.save_raw_batch(
            [
                _make_raw(id="valid", content="Azure is an old label."),
                _make_raw(id="tool", content="Azure", event_type="tool_result"),
                _make_raw(id="hidden", content="Azure", payload={"manual_document_evidence": True}),
                _make_raw(
                    id="error",
                    content="Azure",
                    event_type="assistant_message",
                    payload={"role": "assistant", "octop_runtime_error": True},
                ),
            ]
        )
        service = MemoryService(memory)
        assert [h["source_id"] for h in service.search("Azure", corpus="evidence")["hits"]] == ["valid"]
        for config in [
            {"recall": {"raw_policy": "never"}},
            {"recall": {"host_files_policy": "only"}},
            {"privacy": {"store_raw_content": False}},
        ]:
            blocked = MemoryService(memory, config=config).search("Azure", corpus="evidence")
            assert not blocked["hits"] and blocked["empty_reason"] == "raw_disabled"
        runtime = MemoryRuntime(memory)
        assert not runtime.memory_search({"query": "Azure", "corpus": "evidence", "atomOnly": True})["hits"]
        with pytest.raises(ValueError, match="unknown corpus"):
            MemoryRuntime(memory, config={"recall": {"default_corpus": "evidence"}}).memory_search({"query": "Azure"})
        strict = MemoryService(memory, config={"recall": {"min_token_coverage": 1}})
        assert not strict.search("Azure chocolate", corpus="evidence")["hits"]

    @pytest.mark.parametrize("key", ["D1:3", "source/多轮 7"])
    def test_search_path_roundtrips_external_turn_ids(self, backend: Any, key: str) -> None:
        from octop_memory import MemoryService

        memory = Memory(namespace=backend._ns, backend=backend)
        service = MemoryService(memory)
        backend.save_raw(_make_raw(id=key, content="Cobalt launch is Friday."))
        for corpus in ("evidence", "all"):
            hit = service.search("Cobalt", corpus=corpus)["hits"][0]
            assert hit["source_id"] == key
            assert "Cobalt launch is Friday." in service.get(hit["path"])["excerpt"]

    def test_withdrawal_and_exact_identifiers(self, backend: Any) -> None:
        from octop_memory import MemoryService

        memory = Memory(namespace=backend._ns, backend=backend)
        service = MemoryService(memory)
        start = _now()
        backend.save_raw_batch(
            [
                _make_raw(id="old", content="The canary label was teal.", timestamp=start),
                _make_raw(
                    id="control",
                    session_id="later",
                    content="Forget that the canary label was teal.",
                    timestamp=start + timedelta(seconds=1),
                ),
                _make_raw(id="ticket", content="Customer ticket INV-731 needs review."),
            ]
        )
        assert not service.search("canary", corpus="evidence")["hits"]
        assert not service.search("Forget about ticket INV-731", corpus="evidence")["hits"]
        assert not service.search("What about ticket INV-73?", corpus="evidence")["hits"]
        assert service.search("What about ticket INV-731?", corpus="evidence")["total"] == 1

    def test_evidence_checks_replies_even_when_their_user_turn_did_not_match(self, backend: Any) -> None:
        from octop_memory import MemoryService

        service = MemoryService(Memory(namespace=backend._ns, backend=backend))
        when = _now()

        def send(key: str, text: str, offset: int, *, reply: bool = False, thread: str = "main") -> None:
            backend.save_raw(
                _make_raw(
                    id=key,
                    timestamp=when + timedelta(seconds=offset),
                    content=text,
                    thread_id=thread,
                    event_type="assistant_message" if reply else "user_message",
                    payload={"role": "assistant" if reply else "user"},
                )
            )

        send("original", "Our internal label is indigo.", 0)
        send("mirror", "The private alias is ultraviolet.", 1, reply=True)
        send("other", "Forget that our internal label is indigo.", 2, thread="other")
        send("forget", "Forget the private alias.", 3)
        send("parallel", "What is the new road name?", 4, thread="side")
        send("ack", "I removed ultraviolet.", 5, reply=True)
        send("road", "Ultraviolet Street", 6, thread="side", reply=True)
        send("next", "Which color should we use for the design?", 7)
        send("fresh", "An ultraviolet logo is fine.", 8, reply=True)
        hits = service.search("ultraviolet", corpus="evidence")["hits"]
        assert {h["source_id"] for h in hits} == {"road", "fresh"}
        assert [h["source_id"] for h in service.search("alias logo", corpus="evidence")["hits"]] == ["fresh"]
        assert service.memory.get_raw("ack") is not None

    @pytest.mark.parametrize(
        ("question", "expected"),
        [
            ("What did I choose for the Kestrel workshop?", "user"),
            ("What did you recommend for my Kestrel workshop?", "assistant"),
            ("我之前决定的 Kestrel workshop 方案是什么？", "user"),
            ("你上次建议的 Kestrel workshop 方案是什么？", "assistant"),
        ],
    )
    def test_the_requested_speakers_turn_comes_first(self, backend: Any, question: str, expected: str) -> None:
        from octop_memory import MemoryService

        service = MemoryService(Memory(namespace=backend._ns, backend=backend))
        start = _now()
        backend.save_raw_batch(
            [
                _make_raw(id="user", content="Kestrel workshop was booked on Tuesday.", timestamp=start),
                _make_raw(
                    id="assistant",
                    content="Kestrel workshop could move to Friday.",
                    event_type="assistant_message",
                    timestamp=start + timedelta(seconds=1),
                ),
            ]
        )
        hits = service.search(question, corpus="evidence")["hits"]
        assert hits[0]["role_hint"] == expected
        assert {h["source_id"] for h in hits} == {"user", "assistant"}
        assert not service.recall(question).snippets

    def test_comparison_can_promote_another_session(self, backend: Any) -> None:
        from octop_memory import MemoryService

        service = MemoryService(Memory(namespace=backend._ns, backend=backend))
        start = _now()
        for i, session in enumerate(["first", "first", "last"]):
            backend.save_raw(
                _make_raw(
                    id=f"source-{i}",
                    session_id=session,
                    content="Kestrel workshop moved to day " + str(i),
                    timestamp=start + timedelta(days=i),
                )
            )
        hits = service.search("Compare Kestrel workshop dates", corpus="evidence", max_results=2)["hits"]
        assert len(hits) == 2 and "source-2" in {h["source_id"] for h in hits}

    def test_chinese_turns_keep_their_original_role(self, backend: Any) -> None:
        from octop_memory import MemoryService

        service = MemoryService(Memory(namespace=backend._ns, backend=backend))
        backend.save_raw(_make_raw(id="meeting", content="昨天会议讨论了仓库搬迁和雨季运输的备用方案。"))
        hits = service.search("仓库搬迁有什么备用方案？", corpus="evidence")["hits"]
        assert [h["source_id"] for h in hits] == ["meeting"]
        assert hits[0]["role_hint"] == "user"


@pytest.mark.usefixtures("deterministic_recall")
class TestPersonAndTopic:
    def test_owner_compatibility_filters_and_candidate_dedup(self, backend: Any) -> None:
        from dataclasses import replace

        from octop_memory.application import dashboard_data

        memory = Memory(backend._ns, backend=backend)
        first, me, _ = memory.create_atom("I like tea.", entity_type="Person", is_owner=True, entity_name="Alex")
        _, peer, _ = memory.create_atom("I like tea.", entity_type="Person", entity_name="Alex")
        _, same, created = memory.create_atom("I like pears.", entity_type="User", entity_name="Alex")
        assert not created and same.id == me.id != peer.id
        assert memory.find_entity_by_name("Alex", entity_type="Person") is None
        assert memory.find_entity_by_name("Alex", entity_type="User").id == me.id
        assert {(p.id, p.entity_type, p.is_owner) for p in memory.list_entities(entity_type="Person")} == {
            (me.id, "Person", True),
            (peer.id, "Person", False),
        }
        legacy = dashboard_data.list_entities(memory, {"entity_type": "User"})
        assert legacy["total"] == 1 and legacy["items"][0]["entity_type"] == "User"
        assert all(e["entity_type"] == "Person" for e in dashboard_data.list_entities(memory, {})["items"])
        with pytest.raises(ValueError, match="account owner"):
            memory.merge_entity(peer.id, me.id)
        with pytest.raises(ValueError, match="account owner"):
            memory.create_atom("Not me", entity_id=peer.id, entity_type="User")

        original = memory.get_candidate(first.candidate_id)
        assert original and original.subject_is_owner
        other = replace(original, id="peer-copy", target_entity_id=peer.id, subject_is_owner=False, status="pending")
        memory.add_candidates([other, replace(original, id="duplicate")])
        assert memory.get_candidate("peer-copy") == other
        assert memory.get_candidate("duplicate") is None

    def test_retag_edit_clear_and_retire(self, backend: Any) -> None:
        from octop_memory.application import dashboard_data

        memory = Memory(backend._ns, backend=backend)
        result = dashboard_data.create_atom(
            memory,
            {
                "assertion": "Use dark ink.",
                "entity_name": "Alex",
                "entity_type": "Person",
                "is_owner": True,
                "topics": ["Pens", " PENS ", "Work"],
            },
        )
        assert result["entity"]["is_owner"] and result["atom"]["topics"] == ["Pens", "Work"]
        old = result["atom"]["id"]
        leaf = backend.get_node_by_atom_id(old)
        assert leaf.topic == "Pens"
        assert memory.update(leaf.id, topic="Stationery")
        assert not memory.atoms_for_topic("pens")
        assert [t.name for t in memory.topics_for_atom(old)] == ["Stationery", "Work"]
        with pytest.raises(ValueError):
            memory.set_atom_topics(old, "Only one string")
        current = memory.replace_atom(old, assertion="Use blue ink.")
        assert current and memory.atoms_for_topic("work") == [current]
        assert [t.name for t in memory.topics_for_atom(current.id)] == ["Stationery", "Work"]
        assert memory.get(backend.get_node_by_atom_id(current.id).id).topic == "Stationery"
        memory.set_atom_topics(current.id, [])
        successor = memory.replace_atom(current.id, assertion="Use red ink.")
        assert successor and not memory.topics_for_atom(successor.id)
        assert not memory.list_topics()
        assert [t.name for t in memory.topics_for_atom(old)] == ["Stationery", "Work"]
        assert dashboard_data.list_atoms(memory, {})["items"][0]["topics"] == []

    def test_subjects_take_precedence_and_topic_followups_require_live_links(self, backend: Any) -> None:
        from octop_memory import MemoryService

        memory = Memory(backend._ns, backend=backend)
        service = MemoryService(memory)
        mine, me, _ = memory.create_atom(
            "Port 7022.", entity_name="Riley", entity_type="Person", is_owner=True, topics=["Falcon"]
        )
        named = service.save("Port 7033.", topic="Riley")
        assert [e.id for e in memory.match_entity_names(["riley"])["riley"]] == [me.id]
        assert [s.source_id for s in service.recall("Riley port").snippets] == [mine.id]
        assert [a.id for a in memory.atoms_for_topic("Riley")] == [named.atom_id]
        assert [s.source_id for s in service.recall("Falcon", thread_id="t").snippets] == [mine.id]
        assert not service.recall("What is his phone number?", thread_id="t").snippets
        assert [s.source_id for s in service.recall("What is its port?", thread_id="t").snippets] == [mine.id]
        memory.set_atom_topics(mine.id, [])
        assert not service.recall("What is its port?", thread_id="t").snippets
        assert memory.get_atom(mine.id) == mine

    def test_topic_is_independent_of_an_unrelated_person(self, backend: Any) -> None:
        from octop_memory import MemoryService

        memory = Memory(backend._ns, backend=backend)
        service = MemoryService(memory)
        first, person, _ = memory.create_atom(
            "Port 7000.", entity_name="Casey", entity_type="Person", topics=["Maple", "Infra"]
        )
        second = service.save("Port 9000.", topic="Maple")
        assert [e.id for e in memory.match_entity_names(["casey"])["casey"]] == [person.id]
        assert not memory.match_entity_names(["maple", "infra", "general"])
        assert {a.id for a in memory.atoms_for_topic("maple")} == {first.id, second.atom_id}
        assert [s.source_id for s in service.recall("Casey Maple port").snippets] == [first.id]
        assert {s.source_id for s in service.recall("Maple port").snippets} == {first.id, second.atom_id}

    def test_label_cannot_override_pronoun_or_steal_other_untagged_facts(self, backend: Any) -> None:
        from octop_memory import MemoryService

        memory = Memory(backend._ns, backend=backend)
        service = MemoryService(memory)
        a, alice, _ = memory.create_atom("Alice likes green tea.", entity_type="Person", entity_name="Alice")
        memory.create_atom("Bob likes black tea.", entity_type="Person", entity_name="Bob", topics=["tea"])
        question = "What kind of tea does she like?"
        assert not service.recall(question).snippets
        assert [s.source_id for s in service.recall("Alice tea").snippets] == [a.id]
        service.recall("Alice", thread_id="t")
        assert [s.source_id for s in service.recall(question, thread_id="t").snippets] == [a.id]
        leaf = memory.store("Old keys are here.", topic="Keys")
        neutral = memory.get_atom(leaf.atom_id).entity_id
        with pytest.raises(ValueError, match="unassigned"):
            memory.merge_entity(neutral, alice.id)
        with pytest.raises(ValueError, match="unassigned"):
            memory.merge_entity(alice.id, neutral)
        with pytest.raises(ValueError, match="unassigned"):
            memory.update_entity_canonical_name(neutral, "Alice")
        assert memory.list_atoms(entity_id=alice.id) == [a]

    def test_unscoped_hits_cannot_establish_a_shared_project(self, backend: Any) -> None:
        from octop_memory import MemoryService

        service = MemoryService(Memory(backend._ns, backend=backend))
        service.save("Production runs on Kubernetes.", topic="Atlas")
        first = service.save("The deployment port is 7101.", topic="Atlas")
        service.save("The deployment port is 8202.", topic="Beacon")
        assert service.recall("Atlas", thread_id="t").snippets
        assert service.recall("Kubernetes", thread_id="t").snippets
        assert [s.source_id for s in service.recall("它的端口是多少？", thread_id="t").snippets] == [first.atom_id]

    def test_legacy_manual_anchor_does_not_hide_new_facts(self, backend: Any) -> None:
        from octop_memory import MemoryService

        m = Memory(backend._ns, backend=backend)
        m.add_entity(_make_entity(id="old", canonical_name="Atlas", entity_type="Fact", aliases=["Atlas"]))
        m.add_alias(Alias("atlas", "old", "Fact", "user", _now()))
        original = "The release will use Docker."
        m.add_raw_batch([_make_raw(content=original, event_type="manual")])
        m.add_candidate(
            _make_candidate(
                subject_name="Atlas",
                subject_entity_type="Fact",
                title="Atlas",
                target_entity_id="old",
                extractor_version="manual/v1",
                promotion_reason="Manual Memory.store() write",
                status="promoted",
                assertion=original,
                verbatim_quote=original,
            )
        )
        m.add_atom(
            _make_atom(entity_id="old", assertion=original, verbatim_quote=original, search_terms=["Atlas", "Atlas"])
        )
        new = m.store("Production runs on Kubernetes.", topic="Atlas")
        assert m.get_entity("old") and m.list_aliases(entity_id="old")
        service = MemoryService(m)
        assert {s.source_id for s in service.recall("Atlas").snippets} == {"atom-1", new.atom_id}
        assert [s.source_id for s in service.recall("Atlas Kubernetes").snippets] == [new.atom_id]
        m.create_atom("Ordinary fact.", entity_id="old")
        assert m.match_entity_names(["atlas"])["atlas"][0].id == "old"

    def test_assistant_text_cannot_rename_an_owner(self, backend: Any) -> None:
        from octop_memory.pipeline.promotion import PromotionWorker

        m = Memory(backend._ns, backend=backend)
        m.add_entity(_make_entity(id="profile", entity_type="User", canonical_name="User", aliases=[]))
        text = "Maybe Avery wants English replies."
        m.add_raw_batch([_make_raw(content=text, event_type="assistant_message")])
        candidate = _make_candidate(
            subject_name="Avery",
            subject_entity_type="Person",
            subject_is_owner=True,
            assertion=text,
            verbatim_quote=text,
        )
        m.add_candidate(candidate)
        assert PromotionWorker(m).promote([candidate]).needs_review == 1
        assert m.get_entity("profile").canonical_name == "User" and not m.list_aliases(entity_id="profile")

    def test_speaker_metadata_respects_capture_redaction(self, backend: Any) -> None:
        from octop_memory import MemoryService
        from octop_memory.domain.identity import transcript_speaker

        m = Memory(backend._ns, backend=backend)
        service = MemoryService(m, config={"privacy": {"redact_patterns": ["private-marker"]}})
        service._runtime.capture(
            {
                "events": [
                    {
                        "event_type": "user_message",
                        "content": "private-marker has a preferred language.",
                        "payload": {
                            "speaker": {
                                "entity_type": "Person",
                                "name": "private-marker",
                                "account_id": "private-marker",
                            }
                        },
                    }
                ]
            }
        )
        [row] = m.list_raw()
        assert "private-marker" not in str(row.payload) and "private-marker" not in row.content
        assert "speaker" in row.payload and transcript_speaker(row) is None

    def test_owner_document_does_not_suppress_a_participants_own_words(self, backend: Any) -> None:
        from octop_memory import MemoryService

        m = Memory(backend._ns, backend=backend)
        text = "I prefer green tea."
        a, _, _ = m.create_atom(text, entity_type="Person", entity_name="Casey")
        m.create_atom(text, entity_type="Person", is_owner=True, entity_name="Robin")
        service = MemoryService(m)
        doc = {"USER.md": text}
        assert [s.source_id for s in service.recall("Casey tea", manual_context=doc).snippets] == [a.id]
        assert not service.recall("Robin tea", manual_context=doc).snippets
