"""Latency timeout primitives (D43-A — 100ms soft / 200ms hard).

The recall pipeline is on the user's per-turn critical path. Default
budgets:

- **atom FTS** ≤ 50ms
- **page lookup** ≤ 30ms
- **raw FTS** ≤ 30ms
- **total recall** ≤ 200ms (hard kill — return whatever's accumulated)

We expose two helpers:

- :func:`with_deadline` — context manager that runs a callable inside
  a thread and aborts if it doesn't return within ``budget_ms``. The
  thread is allowed to finish in the background (we can't kill native
  SQLite calls cleanly), but we don't wait for it.
- :class:`Stopwatch` — start / split timer to track elapsed budget
  across the pipeline so each stage knows the remaining slice.

A stage that times out keeps its worker running in the background.
:class:`OutstandingWork` bounds how many workers run for the same stage,
including the ones callers start at the same time.

Implementation note: we explicitly avoid ``signal.alarm`` because it
breaks under threading and on Windows. ``concurrent.futures.Future.result(timeout)``
is the simplest correct primitive.
"""

from __future__ import annotations

import concurrent.futures
import threading
import time
from collections.abc import Callable, Hashable
from dataclasses import dataclass, field

DEFAULT_TOTAL_BUDGET_MS = 200
"""Hard wall on the entire recall call."""

DEFAULT_ATOM_BUDGET_MS = 50
DEFAULT_PAGE_BUDGET_MS = 30
DEFAULT_RAW_BUDGET_MS = 30


class TimeoutExceededError(Exception):
    """Raised when one recall stage exceeds its time budget.

    Raised when a stage exceeds its individual budget, or when the stage is
    skipped because earlier work for it was abandoned and is still running.
    The caller typically catches and skips to the next source rather than
    propagating to the user."""

    def __init__(self, stage: str, budget_ms: int, *, previous_still_running: bool = False) -> None:
        if previous_still_running:
            message = f"stage {stage!r} skipped: earlier work is still running"
        else:
            message = f"stage {stage!r} exceeded {budget_ms}ms budget"
        super().__init__(message)
        self.stage = stage
        self.budget_ms = budget_ms
        self.previous_still_running = previous_still_running


class _Claim:
    """One reserved slot for a stage worker."""

    def __init__(self, owner: OutstandingWork, key: Hashable) -> None:
        self._owner = owner
        self._key = key

    def bind[T](self, future: concurrent.futures.Future[T]) -> None:
        """Release the slot once ``future`` finishes."""
        future.add_done_callback(lambda _future: self.release())

    def release(self) -> None:
        with self._owner._condition:
            claims = self._owner._running.get(self._key)
            if claims is not None:
                if self in claims:
                    claims.remove(self)
                if not claims:
                    del self._owner._running[self._key]
            self._owner._condition.notify_all()


class OutstandingWork:
    """Bounds the workers running for one stage, per key.

    A stage that exceeds its budget keeps its worker running in the background.
    Without a bound, every call to the same slow stage starts another worker,
    and all of them run their query once the slow dependency returns. A caller
    reserves a slot before starting work and waits for one for at most its own
    budget, so a slow stage never has more than ``limit`` workers behind it,
    whether callers arrive one after another or together. A caller with a
    larger budget can wait for an earlier worker to finish and then run.
    Slots are available again as workers finish.
    """

    def __init__(self, limit: int = 1) -> None:
        self._limit = limit
        self._condition = threading.Condition()
        self._running: dict[Hashable, list[_Claim]] = {}

    def reserve(self, key: Hashable, wait_ms: int) -> _Claim | None:
        """Reserve a slot for ``key``, waiting up to ``wait_ms`` for one to free up.

        Returns ``None`` when none became available in time.
        """
        deadline = time.monotonic() + max(wait_ms, 0) / 1000.0
        with self._condition:
            while True:
                claims = self._running.get(key, [])
                if len(claims) < self._limit:
                    claim = _Claim(self, key)
                    claims.append(claim)
                    self._running[key] = claims
                    return claim
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._condition.wait(remaining)

    def running(self, key: Hashable) -> int:
        """Number of workers for ``key`` that have not finished."""
        with self._condition:
            return len(self._running.get(key, []))


def _reserve(outstanding: OutstandingWork | None, stage: str, key: Hashable | None, budget_ms: int) -> _Claim | None:
    """Reserve a slot before a stage starts, when the caller tracks outstanding work."""
    if outstanding is None:
        return None
    claim = outstanding.reserve(stage if key is None else key, budget_ms)
    if claim is None:
        raise TimeoutExceededError(stage=stage, budget_ms=budget_ms, previous_still_running=True)
    return claim


def _wait_for[T](
    future: concurrent.futures.Future[T],
    *,
    stage: str,
    budget_ms: int,
    started_at: float,
) -> T:
    """Wait for ``future`` with what is left of the stage budget."""
    remaining = budget_ms / 1000.0 - (time.monotonic() - started_at)
    if remaining <= 0:
        raise TimeoutExceededError(stage=stage, budget_ms=budget_ms)
    try:
        return future.result(timeout=remaining)
    except concurrent.futures.TimeoutError as exc:
        raise TimeoutExceededError(stage=stage, budget_ms=budget_ms) from exc


def with_deadline[T](
    fn: Callable[[], T],
    *,
    stage: str,
    budget_ms: int,
    outstanding: OutstandingWork | None = None,
    key: Hashable | None = None,
) -> T:
    """Run ``fn()`` in a worker thread, abort if it exceeds ``budget_ms``.

    Returns ``fn()``'s value on success. Raises :class:`TimeoutExceededError`
    on timeout. The worker thread is left running in the background;
    callers MUST tolerate the duplicate work (idempotent reads only).

    Single-shot per call: this allocates a fresh executor each time,
    which is ~50us overhead — fine for the per-turn recall path.

    The executor is shut down without waiting: leaving a ``with`` block
    would join the worker and only surface the timeout once the slow call
    has finished, which defeats the deadline.

    With ``outstanding``, a slot for ``key`` (or ``stage`` when no key is
    given) is reserved before the worker starts. The caller waits for a slot
    for at most ``budget_ms``; see :class:`OutstandingWork`.
    """
    if budget_ms <= 0:
        # Caller has already burned the budget — short-circuit.
        raise TimeoutExceededError(stage=stage, budget_ms=budget_ms)
    started_at = time.monotonic()
    claim = _reserve(outstanding, stage, key, budget_ms)
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        future = pool.submit(fn)
    except BaseException:
        pool.shutdown(wait=False, cancel_futures=True)
        if claim is not None:
            claim.release()
        raise
    if claim is not None:
        claim.bind(future)
    try:
        return _wait_for(future, stage=stage, budget_ms=budget_ms, started_at=started_at)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


# A timed-out embedding HTTP call may continue until its transport timeout.
# Reserve a bounded slot before submission so concurrent recalls never queue stale requests.
_VECTOR_WORKERS = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="memory-vector")
_VECTOR_SLOTS = threading.BoundedSemaphore(4)


def vector_with_deadline[T](
    fn: Callable[[], T],
    budget_ms: int,
    *,
    outstanding: OutstandingWork | None = None,
    key: Hashable | None = None,
) -> T:
    """Run vector work on the shared pool, with the same deadline and outstanding-work
    rules as :func:`with_deadline`."""
    if budget_ms <= 0:
        raise TimeoutExceededError("vector", budget_ms)
    started_at = time.monotonic()
    claim = _reserve(outstanding, "vector", key, budget_ms)
    if not _VECTOR_SLOTS.acquire(blocking=False):
        if claim is not None:
            claim.release()
        raise TimeoutExceededError("vector", budget_ms)
    try:
        future = _VECTOR_WORKERS.submit(fn)
    except BaseException:
        _VECTOR_SLOTS.release()
        if claim is not None:
            claim.release()
        raise
    future.add_done_callback(lambda _future: _VECTOR_SLOTS.release())
    if claim is not None:
        claim.bind(future)
    return _wait_for(future, stage="vector", budget_ms=budget_ms, started_at=started_at)


@dataclass
class Stopwatch:
    """Tracks elapsed time so each stage knows the remaining global budget.

    Usage::

        sw = Stopwatch(total_budget_ms=200)
        try:
            atoms = with_deadline(fetch_atoms, stage="atom",
                                  budget_ms=min(50, sw.remaining_ms))
        finally:
            sw.split("atom")
        # ...continue, each stage clamps to remaining...
    """

    total_budget_ms: int = DEFAULT_TOTAL_BUDGET_MS
    started_at: float = field(default_factory=time.monotonic)
    splits: dict[str, float] = field(default_factory=dict)

    @property
    def elapsed_ms(self) -> int:
        return int((time.monotonic() - self.started_at) * 1000.0)

    @property
    def remaining_ms(self) -> int:
        return max(0, self.total_budget_ms - self.elapsed_ms)

    @property
    def expired(self) -> bool:
        return self.remaining_ms <= 0

    def split(self, label: str) -> None:
        """Record a stage boundary for diagnostics."""
        self.splits[label] = (time.monotonic() - self.started_at) * 1000.0


__all__ = [
    "DEFAULT_ATOM_BUDGET_MS",
    "DEFAULT_PAGE_BUDGET_MS",
    "DEFAULT_RAW_BUDGET_MS",
    "DEFAULT_TOTAL_BUDGET_MS",
    "OutstandingWork",
    "Stopwatch",
    "TimeoutExceededError",
    "vector_with_deadline",
    "with_deadline",
]
