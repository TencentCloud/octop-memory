"""Tests for the recall router (M4.3) + cache + timeout."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import pytest

from octop_memory.core import Memory
from octop_memory.pipeline.recall.cache import RecallCache
from octop_memory.pipeline.recall.parser import parse_query
from octop_memory.pipeline.recall.router import route
from octop_memory.pipeline.recall.timeout import (
    OutstandingWork,
    Stopwatch,
    TimeoutExceededError,
    with_deadline,
)
from octop_memory.storage.backends.sqlite import SqliteMemoryBackend
from octop_memory.types import Alias, Entity

_NOW = datetime(2026, 6, 3, 12, 0, tzinfo=UTC)


def _wait_until(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.perf_counter() + timeout
    while not condition() and time.perf_counter() < deadline:
        time.sleep(0.01)
    assert condition()


@pytest.fixture
def memory(tmp_path: Path) -> Memory:
    backend = SqliteMemoryBackend(namespace="rtr", db_path=tmp_path / "rtr.sqlite")
    return Memory(namespace="rtr", backend=backend)


@pytest.fixture
def memory_with_entity(memory: Memory) -> tuple[Memory, str]:
    eid = "ent-hermes-1"
    memory.add_entity(
        Entity(
            id=eid,
            entity_type="Project",
            canonical_name="Hermes",
            aliases=["hermes"],
            atom_count=0,
            created_at=_NOW,
        )
    )
    memory.add_alias(
        Alias(
            alias="hermes",
            entity_id=eid,
            entity_type="Project",
            created_by="test",
            created_at=_NOW,
        )
    )
    return memory, eid


class TestRouteEmpty:
    def test_empty_text(self, memory: Memory) -> None:
        decision = route(memory, parse_query("", now=_NOW))
        assert decision.sources == ()


class TestRouteEntityHint:
    def test_resolves_known_alias(self, memory_with_entity: tuple[Memory, str]) -> None:
        mem, eid = memory_with_entity
        parsed = parse_query("Hermes 怎么样", now=_NOW)
        decision = route(mem, parsed)
        assert eid in decision.resolved_entity_ids
        # page_headline is now included when entity anchors are resolved
        assert decision.sources == ("atom", "page_headline", "raw")

    def test_unknown_alias(self, memory: Memory) -> None:
        parsed = parse_query("Atlantis 怎么样", now=_NOW)
        decision = route(memory, parsed)
        assert decision.resolved_entity_ids == ()


class TestRouteCoreference:
    def test_pulls_from_active_stack(self, memory_with_entity: tuple[Memory, str]) -> None:
        mem, eid = memory_with_entity
        mem.upsert_active_entity("thr-1", eid, source="manual", when=_NOW)
        parsed = parse_query("那个项目最近怎么样", now=_NOW)
        decision = route(mem, parsed, thread_id="thr-1")
        assert decision.coref_resolved_entity_id == eid
        assert eid in decision.resolved_entity_ids

    def test_no_thread_id_no_coref(self, memory_with_entity: tuple[Memory, str]) -> None:
        mem, eid = memory_with_entity
        mem.upsert_active_entity("thr-1", eid, source="manual", when=_NOW)
        parsed = parse_query("那个项目最近怎么样", now=_NOW)
        decision = route(mem, parsed)  # no thread_id
        assert decision.coref_resolved_entity_id is None

    def test_explicit_hint_wins_over_coref(self, memory_with_entity: tuple[Memory, str]) -> None:
        mem, eid = memory_with_entity
        mem.upsert_active_entity("thr-1", "different-entity", source="manual", when=_NOW)
        # Both an explicit "Hermes" hint and a coreference marker are present;
        # we don't fall back to the stale stack entity.
        parsed = parse_query("那个 Hermes 怎么样", now=_NOW)
        decision = route(mem, parsed, thread_id="thr-1")
        assert decision.coref_resolved_entity_id is None  # explicit hint
        assert eid in decision.resolved_entity_ids


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------


class TestRecallCache:
    def test_get_miss(self) -> None:
        cache = RecallCache()
        assert cache.get(thread_id="t", query="q") is None

    def test_set_then_get(self) -> None:
        cache = RecallCache()
        from octop_memory.pipeline.recall import RecallResult, RecallSnippet

        result = RecallResult(
            snippets=[RecallSnippet(source_id="s1", timestamp_iso="t", role_hint="r", text="x")],
            rendered="hello",
        )
        cache.set(thread_id="t", query="q", value=result)
        got = cache.get(thread_id="t", query="q")
        assert got is not None
        assert got.rendered == "hello"

    def test_ttl_expiry(self) -> None:
        clock = [0.0]
        cache = RecallCache(ttl_seconds=10.0, _now_fn=lambda: clock[0])
        from octop_memory.pipeline.recall import RecallResult

        cache.set(thread_id="t", query="q", value=RecallResult(snippets=[], rendered="x"))
        clock[0] = 5.0
        assert cache.get(thread_id="t", query="q") is not None
        clock[0] = 11.0
        assert cache.get(thread_id="t", query="q") is None

    def test_eviction(self) -> None:
        cache = RecallCache(max_entries=2)
        from octop_memory.pipeline.recall import RecallResult

        cache.set(thread_id="t", query="a", value=RecallResult(snippets=[], rendered="A"))
        cache.set(thread_id="t", query="b", value=RecallResult(snippets=[], rendered="B"))
        cache.set(thread_id="t", query="c", value=RecallResult(snippets=[], rendered="C"))
        assert cache.stats()["size"] == 2


# ---------------------------------------------------------------------------
# Timeout
# ---------------------------------------------------------------------------


class TestWithDeadline:
    def test_returns_value_under_budget(self) -> None:
        out = with_deadline(lambda: 42, stage="x", budget_ms=200)
        assert out == 42

    def test_raises_on_overrun(self) -> None:
        def slow() -> int:
            time.sleep(0.1)
            return 1

        with pytest.raises(TimeoutExceededError) as exc_info:
            with_deadline(slow, stage="slow", budget_ms=10)
        assert exc_info.value.stage == "slow"

    def test_timeout_returns_before_the_worker_finishes(self) -> None:
        release = threading.Event()

        def blocked() -> int:
            release.wait(5)
            return 1

        started = time.perf_counter()
        try:
            with pytest.raises(TimeoutExceededError):
                with_deadline(blocked, stage="blocked", budget_ms=20)
            # The worker is still blocked here. Waiting for it would take
            # the full 5s, so a generous bound still catches a blocking exit.
            assert time.perf_counter() - started < 1.0
        finally:
            release.set()

    def test_repeated_timeouts_leave_one_worker_running(self) -> None:
        outstanding = OutstandingWork()
        release = threading.Event()
        started: list[int] = []

        def blocked() -> int:
            started.append(1)
            release.wait(5)
            return 1

        def call() -> TimeoutExceededError:
            with pytest.raises(TimeoutExceededError) as exc_info:
                with_deadline(blocked, stage="vector", budget_ms=20, outstanding=outstanding, key="vector:1")
            return exc_info.value

        try:
            assert not call().previous_still_running
            for _ in range(3):
                assert call().previous_still_running
            assert len(started) == 1
            assert outstanding.running("vector:1") == 1
            # Only the slow stage is held back; another key still runs.
            assert with_deadline(lambda: 42, stage="atom", budget_ms=200, outstanding=outstanding, key="atom:1") == 42
        finally:
            release.set()
        # Once the abandoned worker finishes, the stage runs again.
        _wait_until(lambda: outstanding.running("vector:1") == 0)
        assert with_deadline(lambda: 7, stage="vector", budget_ms=200, outstanding=outstanding, key="vector:1") == 7

    def test_concurrent_timeouts_start_one_worker(self) -> None:
        outstanding = OutstandingWork()
        release = threading.Event()
        gate = threading.Barrier(4)
        started: list[int] = []
        errors: list[TimeoutExceededError] = []

        def blocked() -> int:
            started.append(1)
            release.wait(5)
            return 1

        def call() -> None:
            gate.wait()
            with pytest.raises(TimeoutExceededError) as exc_info:
                with_deadline(blocked, stage="vector", budget_ms=20, outstanding=outstanding, key="vector:1")
            errors.append(exc_info.value)

        try:
            with ThreadPoolExecutor(max_workers=4) as callers:
                for future in [callers.submit(call) for _ in range(4)]:
                    future.result(timeout=5)
            # One caller started the worker and timed out on it. The other three
            # waited for the slot and gave up when their budgets ran out.
            assert len(started) == 1
            assert sorted(error.previous_still_running for error in errors) == [False, True, True, True]
            assert outstanding.running("vector:1") == 1
        finally:
            release.set()
        _wait_until(lambda: outstanding.running("vector:1") == 0)
        assert with_deadline(lambda: 7, stage="vector", budget_ms=200, outstanding=outstanding, key="vector:1") == 7

    def test_concurrent_callers_share_one_worker_for_the_same_work(self) -> None:
        outstanding = OutstandingWork()
        gate = threading.Barrier(4)
        started: list[int] = []

        def work() -> list[int]:
            started.append(1)
            time.sleep(0.03)
            return [7]

        def call() -> list[int]:
            gate.wait()
            return with_deadline(
                work, stage="vector", budget_ms=100, outstanding=outstanding, key="vector:1", work="query"
            )

        with ThreadPoolExecutor(max_workers=4) as callers:
            results = [future.result(timeout=5) for future in [callers.submit(call) for _ in range(4)]]
        # One worker answered all four callers. Queueing for a slot would have
        # made the second caller wait for the worker and then pay for its own run.
        assert results == [[7]] * 4
        assert len(started) == 1
        assert len({id(result) for result in results}) == 4
        assert outstanding.running("vector:1") == 0

    def test_callers_with_different_work_take_turns(self) -> None:
        outstanding = OutstandingWork()
        gate = threading.Barrier(3)
        events: list[tuple[str, int]] = []

        def work(n: int) -> list[int]:
            events.append(("start", n))
            time.sleep(0.03)
            events.append(("end", n))
            return [n]

        def call(n: int) -> list[int]:
            gate.wait()
            return with_deadline(
                lambda: work(n),
                stage="vector",
                budget_ms=500,
                outstanding=outstanding,
                key="vector:1",
                work=n,
                # Room for the two callers ahead, as the recall budget allows.
                wait_ms=5000,
            )

        with ThreadPoolExecutor(max_workers=3) as callers:
            results = [future.result(timeout=5) for future in [callers.submit(call, n) for n in range(3)]]
        # Queries that cannot share a result run one after another, each within
        # the previous one. Every caller still gets its own answer.
        assert sorted(results) == [[0], [1], [2]]
        assert [kind for kind, _ in events] == ["start", "end"] * 3
        assert [n for kind, n in events if kind == "start"] == [n for kind, n in events if kind == "end"]
        assert outstanding.running("vector:1") == 0

    def test_a_waiter_gives_up_once_the_worker_ahead_is_abandoned(self) -> None:
        outstanding = OutstandingWork()
        release = threading.Event()
        started: list[int] = []

        def blocked() -> int:
            started.append(1)
            release.wait(5)
            return 1

        try:
            with pytest.raises(TimeoutExceededError):
                with_deadline(blocked, stage="vector", budget_ms=20, outstanding=outstanding, key="vector:1")
            started_at = time.perf_counter()
            with pytest.raises(TimeoutExceededError) as exc_info:
                with_deadline(
                    lambda: 7,
                    stage="vector",
                    budget_ms=20,
                    outstanding=outstanding,
                    key="vector:1",
                    work="other query",
                    wait_ms=1000,
                )
            # The worker ahead was left behind by a caller that timed out. The
            # waiter stops at its stage budget and keeps the longer wait to spend
            # on a source that is still answering.
            assert exc_info.value.previous_still_running
            assert time.perf_counter() - started_at < 0.5
            assert started == [1]
        finally:
            release.set()

    def test_callers_for_stuck_work_never_start_a_second_worker(self) -> None:
        outstanding = OutstandingWork()
        release = threading.Event()
        started: list[int] = []

        def blocked() -> int:
            started.append(1)
            release.wait(5)
            return 1

        try:
            for _ in range(4):
                with pytest.raises(TimeoutExceededError):
                    with_deadline(
                        blocked, stage="vector", budget_ms=20, outstanding=outstanding, key="vector:1", work="query"
                    )
            # Later callers ask for the same work, so they wait on the one
            # worker that is running it instead of adding to it.
            assert started == [1]
            assert outstanding.running("vector:1") == 1
        finally:
            release.set()

    def test_callers_wait_for_a_healthy_worker(self) -> None:
        outstanding = OutstandingWork()
        gate = threading.Barrier(2)
        started: list[int] = []

        def work() -> int:
            started.append(1)
            time.sleep(0.05)
            return 7

        def call() -> int:
            gate.wait()
            return with_deadline(work, stage="atom", budget_ms=500, outstanding=outstanding, key="atom:1")

        with ThreadPoolExecutor(max_workers=2) as callers:
            futures = [callers.submit(call) for _ in range(2)]
            assert [future.result(timeout=5) for future in futures] == [7, 7]
        # The second caller waited for the first one's worker, then ran its own.
        assert len(started) == 2
        assert outstanding.running("atom:1") == 0

    def test_a_longer_budget_waits_for_an_abandoned_worker(self) -> None:
        outstanding = OutstandingWork()
        started: list[int] = []

        def work() -> int:
            started.append(1)
            time.sleep(0.15)
            return 7

        # The first caller gives up early and leaves its worker running.
        with pytest.raises(TimeoutExceededError):
            with_deadline(work, stage="vector", budget_ms=20, outstanding=outstanding, key="vector:1")
        assert outstanding.running("vector:1") == 1
        # A caller that can afford to wait gets the slot once that worker is
        # done, and then runs its own work.
        started_at = time.perf_counter()
        result = with_deadline(work, stage="vector", budget_ms=1000, outstanding=outstanding, key="vector:1")
        assert result == 7
        assert time.perf_counter() - started_at >= 0.25
        assert len(started) == 2
        assert outstanding.running("vector:1") == 0

    def test_completed_work_frees_its_slot(self) -> None:
        outstanding = OutstandingWork()
        assert with_deadline(lambda: 1, stage="atom", budget_ms=200, outstanding=outstanding, key="atom:1") == 1
        assert outstanding.running("atom:1") == 0

    def test_zero_budget_immediate_timeout(self) -> None:
        with pytest.raises(TimeoutExceededError):
            with_deadline(lambda: 1, stage="x", budget_ms=0)


class TestStopwatch:
    def test_remaining_decreases(self) -> None:
        sw = Stopwatch(total_budget_ms=100)
        time.sleep(0.02)
        assert sw.remaining_ms < 100
        assert not sw.expired

    def test_split_records_label(self) -> None:
        sw = Stopwatch(total_budget_ms=100)
        sw.split("first")
        assert "first" in sw.splits
