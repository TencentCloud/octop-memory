"""Replaying the same evidence must not reopen or duplicate candidates (#27).

Ingestion used to dedupe only against ``promoted`` candidates, so replaying a raw
event (restart, ``incremental=False``) after a user rejected the candidate created a
fresh pending one, and the runtime still promoted candidates that ingestion skipped.
Two workers retrying the same batch could also both insert it.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest

from octop_memory import Memory
from octop_memory.application.runtime import MemoryRuntime
from octop_memory.ports.llm import MockLLMClient
from octop_memory.storage.backends.sqlite import SqliteMemoryBackend
from octop_memory.types import Candidate

PG_DSN = os.environ.get("TEST_POSTGRES_DSN", "postgresql://localhost/octop_memory_test")
OpenMemory = Callable[[], Memory]


@pytest.fixture(params=["sqlite", "postgres"])
def open_memory(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[OpenMemory]:
    """Factory returning independent handles (own connection) on one shared store."""
    opened: list[Memory] = []
    if request.param == "sqlite":
        ns, db = "replay", tmp_path / "replay.sqlite"

        def make() -> Memory:
            be = SqliteMemoryBackend(namespace=ns, db_path=db)
            opened.append(Memory(namespace=ns, backend=be))
            return opened[-1]

        yield make
    else:
        request.getfixturevalue("postgres_dsn")
        from octop_memory.storage.backends.postgres import PostgresMemoryBackend

        ns = f"replay_{uuid4().hex[:12]}"

        def make() -> Memory:
            opened.append(Memory(namespace=ns, backend=PostgresMemoryBackend(namespace=ns, dsn=PG_DSN)))
            return opened[-1]

        yield make
        opened[0].backend.purge_namespace()
    for m in opened:
        m.backend.close()


def _runtime(memory: Memory, llm: MockLLMClient, *, promote: bool) -> MemoryRuntime:
    return MemoryRuntime(
        memory,
        llm=llm,
        config={"capture": {"min_message_chars": 0}, "extraction": {"promote": promote, "regen_pages": False}},
    )


def _payload(event_id: str) -> str:
    cand = {
        "candidate_id": "",
        "candidate_type": "Decision",
        "status": "pending",
        "title": "mode decision",
        "assertion": "mode decision",
        "verbatim_quote": "mode decision",
        "quote_event_id": event_id,
        "subject": {"name": "Project X", "entity_type": "Project", "entity_id_hint": ""},
        "target_entities": [],
        "source_refs": [event_id],
        "confidence": "high",
        "importance": "high",
        "recommended_action": "promote",
        "promotion_reason": "explicit",
    }
    return json.dumps({"candidates": [cand], "episodes": []})


def _extracted(memory: Memory) -> tuple[MockLLMClient, Candidate]:
    ev = memory.add_raw(content="mode decision", event_type="user_message", host="manual", session_id="s1")
    llm = MockLLMClient(default_response=_payload(ev.id))
    assert _runtime(memory, llm, promote=False).extract({"session_id": "s1"})["candidates"] == 1
    (cand,) = memory.list_candidates(session_id="s1")
    return llm, cand


@pytest.mark.parametrize("status", ["rejected", "pending", "needs_review", "conflict"])
def test_replay_preserves_existing_decision(open_memory: OpenMemory, status: str) -> None:
    memory = open_memory()
    llm, cand = _extracted(memory)
    if status != "pending":
        memory.backend.update_candidate_status(cand.id, status=status, decided_by="user")

    replay = _runtime(memory, llm, promote=False).extract({"session_id": "s1", "incremental": False})

    assert replay["candidates"] == 0
    after = memory.list_candidates(session_id="s1")
    assert [(c.id, c.status) for c in after] == [(cand.id, status)]


def test_replay_does_not_promote_skipped_candidate(open_memory: OpenMemory) -> None:
    memory = open_memory()
    llm, cand = _extracted(memory)
    memory.backend.update_candidate_status(cand.id, status="rejected", decided_by="user")

    replay = _runtime(memory, llm, promote=True).extract({"session_id": "s1", "incremental": False})

    assert replay["promotion"] is None
    assert memory.list_atoms() == []


def test_new_evidence_for_same_assertion_is_still_stored(open_memory: OpenMemory) -> None:
    memory = open_memory()
    _, cand = _extracted(memory)
    memory.backend.update_candidate_status(cand.id, status="rejected", decided_by="user")

    other = replace(cand, id=str(uuid4()), raw_event_ids=["a-different-event"], status="pending")

    assert memory.add_candidates([other]) == [other]


def test_concurrent_workers_store_one_candidate(open_memory: OpenMemory) -> None:
    first, second = open_memory(), open_memory()
    base = Candidate(
        id="",
        raw_event_ids=["raw-1"],
        candidate_type="Decision",
        status="pending",
        title="mode decision",
        assertion="mode decision",
        verbatim_quote="mode decision",
        quote_event_id="raw-1",
        subject_name="Project X",
        subject_entity_type="Project",
        target_entity_id=None,
        confidence="high",
        importance="high",
        recommended_action="promote",
        promotion_reason="explicit",
        extractor_version="v2.0",
        created_at=datetime.now(UTC),
        session_id="s1",
    )
    # Hold worker 1 between its check and its insert so worker 2 provably overlaps.
    check = first.backend.find_duplicate_candidate

    def slow_check(*args: object) -> bool:
        found = check(*args)
        time.sleep(0.5)
        return found

    first.backend.find_duplicate_candidate = slow_check  # type: ignore[method-assign]

    results: dict[str, list[Candidate]] = {}

    def run(name: str, memory: Memory) -> None:
        results[name] = memory.add_candidates([replace(base, id=str(uuid4()))])

    t1 = threading.Thread(target=run, args=("first", first))
    t2 = threading.Thread(target=run, args=("second", second))
    t1.start()
    time.sleep(0.1)
    t2.start()
    t1.join()
    t2.join()

    assert len(first.list_candidates(session_id="s1")) == 1
    assert sorted(len(v) for v in results.values()) == [0, 1]
