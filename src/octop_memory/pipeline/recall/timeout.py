"""Stage deadlines for recall (D43-A).

The recall pipeline is on the user's per-turn critical path. Default
budgets:

- **atom FTS** ≤ 50ms
- **page lookup** ≤ 30ms
- **raw FTS** ≤ 30ms
- **total stage budget** 200ms (excludes cancellation of native calls)

We expose two helpers:

- :func:`with_deadline` — helper that runs a callable inside
  a thread and aborts if it doesn't return within ``budget_ms``. The
  thread is allowed to finish in the background (we can't kill native
  SQLite calls cleanly), but we don't wait for it.
- :class:`Stopwatch` — start / split timer to track elapsed budget
  across the pipeline so each stage knows the remaining slice.

Implementation note: we explicitly avoid ``signal.alarm`` because it
breaks under threading and on Windows. ``concurrent.futures.Future.result(timeout)``
is the simplest correct primitive.
"""

from __future__ import annotations

import concurrent.futures
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

DEFAULT_TOTAL_BUDGET_MS = 200
"""Default shared budget for staged reads, including worker admission."""

DEFAULT_ATOM_BUDGET_MS = 50
DEFAULT_PAGE_BUDGET_MS = 30
DEFAULT_RAW_BUDGET_MS = 30


class TimeoutExceededError(Exception):
    """Raised when one recall stage exceeds its time budget.

    Raised when a stage exceeds its individual budget. The caller
    typically catches and skips to the next source rather than
    propagating to the user."""

    def __init__(self, stage: str, budget_ms: int):
        super().__init__(f"stage {stage!r} exceeded {budget_ms}ms budget")
        self.stage = stage
        self.budget_ms = budget_ms


# Raw probes are independent reads. Bound outstanding work even when a driver
# is still finishing an earlier call. Keep embedding capacity entirely separate.
_RAW_WORKERS = concurrent.futures.ThreadPoolExecutor(max_workers=8, thread_name_prefix="memory-raw")
_RAW_SLOTS = threading.BoundedSemaphore(8)


def collect_raw[T](probes: Iterator[T], *, deadline: float) -> tuple[list[T], bool]:
    """Collect completed term results until the raw deadline, without waiting for a late read."""
    remaining = deadline - time.monotonic()
    if remaining <= 0 or not _RAW_SLOTS.acquire(timeout=remaining):
        return [], False
    batches: list[T] = []
    lock = threading.Lock()

    def read() -> bool:
        while time.monotonic() < deadline:
            try:
                batch = next(probes)
            except StopIteration:
                return time.monotonic() < deadline
            with lock:
                if time.monotonic() >= deadline:
                    return False
                batches.append(batch)
        return False

    try:
        future = _RAW_WORKERS.submit(read)
    except BaseException:
        _RAW_SLOTS.release()
        raise
    future.add_done_callback(lambda _: _RAW_SLOTS.release())
    try:
        complete = future.result(timeout=max(0, deadline - time.monotonic()))
    except TimeoutError:
        complete = False
    # A worker may still be inside the database. Never iterate its mutable
    # list or re-read the database to reconstruct a partial result.
    with lock:
        return batches.copy(), complete


class _ReadPool:
    """Admit only bounded, read-only work. A timed-out native read may finish later."""

    def __init__(self, size: int, prefix: str):
        self.workers = concurrent.futures.ThreadPoolExecutor(max_workers=size, thread_name_prefix=prefix)
        self.slots = threading.BoundedSemaphore(size)

    def run[T](self, fn: Callable[[], T], stage: str, budget_ms: int, *, wait: bool) -> T:
        seconds = budget_ms / 1000.0
        deadline = time.monotonic() + seconds
        if seconds <= 0 or not self.slots.acquire(timeout=seconds if wait else 0):
            raise TimeoutExceededError(stage, budget_ms)
        try:
            if time.monotonic() >= deadline:
                raise TimeoutExceededError(stage, budget_ms)
            future = self.workers.submit(fn)
        except BaseException:
            self.slots.release()
            raise
        future.add_done_callback(lambda _: self.slots.release())
        try:
            return future.result(timeout=max(0.0, deadline - time.monotonic()))
        except concurrent.futures.TimeoutError as exc:
            future.cancel()
            raise TimeoutExceededError(stage, budget_ms) from exc


# Do not use an executor context manager in the request path. Its shutdown
# waits for the worker even when result(timeout=...) has already timed out.
# Slow embedding connections must not consume the SQL reader slots.
_READS = _ReadPool(16, "memory-lookup")
_VECTORS = _ReadPool(4, "memory-vector")
_RERANK = _ReadPool(2, "memory-rerank")


def rerank_with_deadline[T](fn: Callable[[], T], budget_ms: int) -> T:
    """Skip optional local scoring instead of queuing behind another request."""
    return _RERANK.run(fn, "rerank", budget_ms, wait=False)


def with_deadline[T](fn: Callable[[], T], *, stage: str, budget_ms: int) -> T:
    """Wait at most the stage budget, including waiting for a free SQL worker."""
    return _READS.run(fn, stage, budget_ms, wait=True)


def vector_with_deadline[T](fn: Callable[[], T], budget_ms: int) -> T:
    """Immediately fall back to lexical recall when vector workers are saturated."""
    return _VECTORS.run(fn, "vector", budget_ms, wait=False)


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

    @property
    def incomplete(self) -> bool:
        return any(label.endswith("_timeout") for label in self.splits)

    def split(self, label: str) -> None:
        """Record a stage boundary for diagnostics."""
        self.splits[label] = (time.monotonic() - self.started_at) * 1000.0


__all__ = [
    "DEFAULT_ATOM_BUDGET_MS",
    "DEFAULT_PAGE_BUDGET_MS",
    "DEFAULT_RAW_BUDGET_MS",
    "DEFAULT_TOTAL_BUDGET_MS",
    "Stopwatch",
    "TimeoutExceededError",
    "collect_raw",
    "rerank_with_deadline",
    "with_deadline",
]
