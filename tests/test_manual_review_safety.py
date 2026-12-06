"""A model comparison proposes a replacement; only review retires live facts."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from octop_memory import Memory, MemoryService
from octop_memory.application.dashboard_data import promote_candidate, reject_candidate
from octop_memory.domain.retention import MANUAL_DOCUMENTS_META_KEY, MANUAL_DOCUMENTS_RECALL_KEY

OLD = "The user prefers English replies."
NEW = "The user prefers Chinese replies."
DOCS = {"USER.md": NEW}


class Comparison:
    def call_llm(self, prompt: str, **kwargs: Any) -> str:
        return json.dumps(
            {
                "matches": [
                    {
                        "atom_id": atom["id"],
                        "relation": "conflict" if atom["assertion"] == OLD else "unrelated",
                        "document": "USER.md",
                        "quote": NEW,
                        "confidence": "high",
                        "same_subject": True,
                        "same_scope": True,
                    }
                    for atom in json.loads(prompt)["atoms"]
                ]
            }
        )


@pytest.fixture(params=["sqlite", "postgres"])
def memory(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Memory]:
    if request.param == "sqlite":
        instance = Memory(namespace="review", backend_config={"db_path": str(tmp_path / "memory.sqlite")})
    else:
        instance = Memory(
            namespace="review_" + uuid.uuid4().hex,
            backend="postgres",
            backend_config={"dsn": request.getfixturevalue("postgres_dsn")},
        )
    try:
        yield instance
    finally:
        if request.param == "postgres":
            instance.backend.purge_namespace()
        instance.backend.close()


def pending(memory: Memory) -> tuple[Any, Any, MemoryService]:
    memory.store(OLD)
    old = memory.list_atoms()[0]
    service = MemoryService(memory, llm=Comparison())
    assert service.reconcile_manual_documents(DOCS)["conflicts"] == 1
    assert memory.get_atom(old.id).deprecated_at is None
    assert not json.loads(memory.get_meta(MANUAL_DOCUMENTS_RECALL_KEY))["demoted_raw_ids"]
    return old, memory.list_candidates(status="conflict")[0], service


@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_only_approval_retires_the_reviewed_fact(memory: Memory, decision: str) -> None:
    old, candidate, service = pending(memory)
    assert service.reconcile_manual_documents(DOCS)["conflicts"] == 1
    if decision == "reject":
        reject_candidate(memory, {"candidate_id": candidate.id})
        assert memory.get_atom(old.id).deprecated_at is None
        assert [a.assertion for a in memory.list_atoms()] == [OLD]
        assert not json.loads(memory.get_meta(MANUAL_DOCUMENTS_RECALL_KEY))["demoted_entity_ids"]
    else:
        promote_candidate(memory, {"candidate_id": candidate.id})
        replacement = memory.list_atoms()[0]
        assert replacement.assertion == NEW
        assert memory.get_atom(old.id).superseded_by == replacement.id
        assert old.quote_event_id in json.loads(memory.get_meta(MANUAL_DOCUMENTS_RECALL_KEY))["demoted_raw_ids"]
    assert memory.get_raw(old.quote_event_id) is not None
    assert service.reconcile_manual_documents(DOCS)["conflicts"] == 0


def test_approval_rejects_a_changed_target(memory: Memory) -> None:
    old, candidate, _ = pending(memory)
    assert memory.deprecate_atom(old.id, actor="user")
    with pytest.raises(ValueError, match="changed"):
        promote_candidate(memory, {"candidate_id": candidate.id})
    assert memory.get_candidate(candidate.id).status == "conflict"
    assert not memory.list_atoms()


def test_approval_merges_an_existing_replacement(memory: Memory) -> None:
    old, candidate, _ = pending(memory)
    memory.store(NEW)
    existing = next(a for a in memory.list_atoms() if a.assertion == NEW)
    result = promote_candidate(memory, {"candidate_id": candidate.id})
    assert result["merged"] == 1
    assert [a.id for a in memory.list_atoms()] == [existing.id]
    assert memory.get_atom(old.id).superseded_by == existing.id
    assert memory.get_entity(old.entity_id).atom_count == 1


def test_approval_failure_rolls_back_retirement_and_suppression(
    memory: Memory, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, candidate, _ = pending(memory)
    state = memory.get_meta(MANUAL_DOCUMENTS_META_KEY)
    raw_state = memory.get_meta(MANUAL_DOCUMENTS_RECALL_KEY)

    def fail(*args: Any, **kwargs: Any) -> bool:
        raise RuntimeError("write failed")

    monkeypatch.setattr(memory, "supersede_atom", fail)
    with pytest.raises(RuntimeError, match="write failed"):
        promote_candidate(memory, {"candidate_id": candidate.id})
    assert [a.id for a in memory.list_atoms()] == [old.id]
    assert memory.get_candidate(candidate.id).status == "conflict"
    assert memory.get_meta(MANUAL_DOCUMENTS_META_KEY) == state
    assert memory.get_meta(MANUAL_DOCUMENTS_RECALL_KEY) == raw_state


def test_legacy_candidate_remains_approvable(memory: Memory) -> None:
    old, candidate, _ = pending(memory)
    payload = dict(candidate.payload)
    payload.pop("previous_assertion")
    legacy = replace(candidate, id="legacy_" + uuid.uuid4().hex, payload=payload)
    memory.add_candidate(legacy)
    assert memory.deprecate_atom(old.id, actor="rule")
    promote_candidate(memory, {"candidate_id": legacy.id})
    assert [a.assertion for a in memory.list_atoms()] == [NEW]
    assert memory.get_atom(old.id).deprecated_at is not None
