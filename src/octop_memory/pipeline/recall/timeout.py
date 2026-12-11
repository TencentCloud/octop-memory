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
including the ones callers start at the same time. Callers that ask for
the same work while one of them is running share its result instead of
queuing behind it.

Implementation note: we explicitly avoid ``signal.alarm`` because it
breaks under threading and on Windows. ``concurrent.futures.Future.result(timeout)``
is the simplest correct primitive.
"""

from __future__ import annotations

import concurrent.futures
import math
import threading
import time
from collections.abc import Callable, Hashable
from dataclasses import dataclass, field
from typing import Any, cast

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


class _Flight:
    """One reserved slot for a stage worker, and the work it runs.

    ``future`` is ``None`` until the caller that reserved the slot has
    submitted its worker. Callers that ask for the same ``work`` wait on
    that future instead of starting a worker of their own.
    """

    def __init__(self, owner: OutstandingWork, key: Hashable, work: Hashable | None) -> None:
        self._owner = owner
        self._key = key
        self.work = work
        self.future: concurrent.futures.Future[Any] | None = None
        self.overdue_at = math.inf
        """When the worker has used up the budget of the caller that started it."""

    def attach(self, future: concurrent.futures.Future[Any], overdue_at: float) -> None:
        """Publish the worker once it has been submitted."""
        with self._owner._condition:
            self.future = future
            self.overdue_at = overdue_at
            self._owner._condition.notify_all()

    def submitted(self, deadline: float) -> concurrent.futures.Future[Any] | None:
        """Wait until the worker is submitted, or until ``deadline`` passes."""
        with self._owner._condition:
            while self.future is None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._owner._condition.wait(remaining)
            return self.future

    def bind(self, future: concurrent.futures.Future[Any]) -> None:
        """Release the slot once ``future`` finishes."""
        future.add_done_callback(lambda _future: self.release())

    def release(self) -> None:
        with self._owner._condition:
            flights = self._owner._running.get(self._key)
            if flights is not None:
                if self in flights:
                    flights.remove(self)
                if not flights:
                    del self._owner._running[self._key]
            self._owner._condition.notify_all()


class OutstandingWork:
    """Bounds the workers running for one stage, per key.

    A stage that exceeds its budget keeps its worker running in the background.
    Without a bound, every call to the same slow stage starts another worker,
    and all of them run their query once the slow dependency returns. A caller
    takes a slot before starting work, so a slow stage never has more than
    ``limit`` workers behind it, whether callers arrive one after another or
    together.

    A caller whose ``work`` is already running on one of those slots joins it
    and takes over its result. Four callers that ask for the same thing at
    the same time start one worker and all get its answer, where waiting for
    a free slot would cost each of them the worker's run time.

    Callers with different work wait for a turn. While the workers ahead of
    them are still within their own budget, a caller can wait for up to the
    time its caller allows (``wait_ms`` to :func:`with_deadline`). Once every
    worker ahead has outlived its budget, each was left behind by a caller
    that timed out, and the waiter gives up when its own stage budget is used up.

    Slots are available again as workers finish.
    """

    def __init__(self, limit: int = 1) -> None:
        self._limit = limit
        self._condition = threading.Condition()
        self._running: dict[Hashable, list[_Flight]] = {}

    def acquire(
        self, key: Hashable, wait_s: float, budget_s: float, work: Hashable | None = None
    ) -> tuple[_Flight, bool] | None:
        """Take a slot for ``key`` and wait for a turn.

        A turn may take up to ``wait_s`` seconds while the workers ahead are
        still within their own budget. Once they have all outlived it, they
        were left behind by callers that timed out, and waiting stops at
        ``budget_s``: more waiting would not make the stage answer in time.

        Returns the slot and whether the caller reserved it itself. The flag
        is false when the caller joined a slot that runs the same ``work``.
        Returns ``None`` when no turn came up in time.
        """
        now = time.monotonic()
        deadline = now + max(wait_s, 0.0)
        budget_deadline = now + max(budget_s, 0.0)
        with self._condition:
            while True:
                flights = self._running.get(key, [])
                if work is not None:
                    for flight in flights:
                        if flight.work == work:
                            return flight, False
                if len(flights) < self._limit:
                    flight = _Flight(self, key, work)
                    flights.append(flight)
                    self._running[key] = flights
                    return flight, True
                # Waiting is worth ``wait_s`` while a worker ahead may still
                # finish on time. Past its deadline the worker was abandoned,
                # so from then on only ``budget_s`` is left to wait.
                now = time.monotonic()
                overdue_at = max(flight.overdue_at for flight in flights)
                give_up = min(budget_deadline, deadline) if overdue_at <= now else min(deadline, overdue_at)
                remaining = give_up - time.monotonic()
                if remaining <= 0:
                    return None
                self._condition.wait(remaining)

    def running(self, key: Hashable) -> int:
        """Number of workers for ``key`` that have not finished."""
        with self._condition:
            return len(self._running.get(key, []))


def _acquire(
    outstanding: OutstandingWork | None,
    stage: str,
    key: Hashable | None,
    work: Hashable | None,
    budget_ms: int,
    wait_ms: int,
) -> tuple[_Flight, bool] | None:
    """Take a slot before a stage starts, when the caller tracks outstanding work."""
    if outstanding is None:
        return None
    slot = outstanding.acquire(stage if key is None else key, wait_ms / 1000.0, budget_ms / 1000.0, work)
    if slot is None:
        raise TimeoutExceededError(stage=stage, budget_ms=budget_ms, previous_still_running=True)
    return slot


def _join(slot: _Flight, *, stage: str, budget_ms: int, started_at: float) -> Any:
    """Wait for the work another caller is already running on this slot."""
    future = slot.submitted(started_at + budget_ms / 1000.0)
    if future is None:
        raise TimeoutExceededError(stage=stage, budget_ms=budget_ms)
    value = _wait_for(future, stage=stage, budget_ms=budget_ms, started_at=started_at)
    # Everyone gets the same answer, but not the same list to append to.
    return list(value) if isinstance(value, list) else value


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
    work: Hashable | None = None,
    wait_ms: int | None = None,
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
    given) is taken before the worker starts; see :class:`OutstandingWork`.
    A caller waits for a turn for at most ``wait_ms``, which defaults to
    ``budget_ms``. The wait stops at ``budget_ms`` once the workers ahead of
    it have outlived theirs. When another caller is already running the same
    ``work`` on a slot, this caller joins that worker and returns its result.
    ``work`` has to identify everything ``fn`` reads; leave it out when two
    calls may not share a result. A caller that gets a turn after waiting
    still has ``budget_ms`` for its own work, but never runs past ``wait_ms``
    after its call started.
    """
    if budget_ms <= 0:
        # Caller has already burned the budget — short-circuit.
        raise TimeoutExceededError(stage=stage, budget_ms=budget_ms)
    started_at = time.monotonic()
    wait_ms = budget_ms if wait_ms is None else max(wait_ms, 0)
    latest = started_at + wait_ms / 1000.0
    slot = _acquire(outstanding, stage, key, work, budget_ms, wait_ms)
    if slot is not None and not slot[1]:
        return cast(T, _join(slot[0], stage=stage, budget_ms=min(budget_ms, wait_ms), started_at=started_at))
    # Waiting for the turn is not part of the work's budget, but the call still ends by ``latest``.
    started_at = time.monotonic()
    budget_ms = min(budget_ms, max(1, int((latest - started_at) * 1000.0)))
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    try:
        future = pool.submit(fn)
    except BaseException:
        pool.shutdown(wait=False, cancel_futures=True)
        if slot is not None:
            slot[0].release()
        raise
    if slot is not None:
        slot[0].attach(future, overdue_at=started_at + budget_ms / 1000.0)
        slot[0].bind(future)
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
    work: Hashable | None = None,
    wait_ms: int | None = None,
) -> T:
    """Run vector work on the shared pool, with the same deadline and outstanding-work
    rules as :func:`with_deadline`."""
    if budget_ms <= 0:
        raise TimeoutExceededError("vector", budget_ms)
    started_at = time.monotonic()
    wait_ms = budget_ms if wait_ms is None else max(wait_ms, 0)
    latest = started_at + wait_ms / 1000.0
    slot = _acquire(outstanding, "vector", key, work, budget_ms, wait_ms)
    if slot is not None and not slot[1]:
        return cast(T, _join(slot[0], stage="vector", budget_ms=min(budget_ms, wait_ms), started_at=started_at))
    started_at = time.monotonic()
    budget_ms = min(budget_ms, max(1, int((latest - started_at) * 1000.0)))
    if not _VECTOR_SLOTS.acquire(blocking=False):
        if slot is not None:
            slot[0].release()
        raise TimeoutExceededError("vector", budget_ms)
    try:
        future = _VECTOR_WORKERS.submit(fn)
    except BaseException:
        _VECTOR_SLOTS.release()
        if slot is not None:
            slot[0].release()
        raise
    future.add_done_callback(lambda _future: _VECTOR_SLOTS.release())
    if slot is not None:
        slot[0].attach(future, overdue_at=started_at + budget_ms / 1000.0)
        slot[0].bind(future)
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
