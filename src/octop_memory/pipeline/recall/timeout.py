"""Per-source deadlines and a shared recall stopwatch.

Default budgets are 50 ms for atoms, 30 ms for raw probes and 200 ms for
the overall recall. These are scheduling budgets. Python cannot interrupt
an active database call. The one-shot helper also waits during executor
shutdown. Raw and vector reads use separate bounded pools so a caller can
stop waiting while a slow operation finishes.
"""

from __future__ import annotations

import concurrent.futures
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

DEFAULT_TOTAL_BUDGET_MS = 200
"""Time available to start and collect recall sources."""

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


def with_deadline[T](
    fn: Callable[[], T],
    *,
    stage: str,
    budget_ms: int,
) -> T:
    """Run ``fn()`` in a worker thread, abort if it exceeds ``budget_ms``.

    Returns ``fn()``'s value on success. Raises :class:`TimeoutExceededError`
    on timeout. Exiting the executor waits for a running worker, so a
    slow driver can delay propagation of the exception.
    """
    if budget_ms <= 0:
        # Caller has already burned the budget — short-circuit.
        raise TimeoutExceededError(stage=stage, budget_ms=budget_ms)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(fn)
        try:
            return future.result(timeout=budget_ms / 1000.0)
        except concurrent.futures.TimeoutError as exc:
            raise TimeoutExceededError(stage=stage, budget_ms=budget_ms) from exc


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


# A timed-out embedding HTTP call may continue until its transport timeout.
# Reserve a bounded slot before submission so concurrent recalls never queue stale requests.
_VECTOR_WORKERS = concurrent.futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="memory-vector")
_VECTOR_SLOTS = threading.BoundedSemaphore(4)


def vector_with_deadline[T](fn: Callable[[], T], budget_ms: int) -> T:
    if budget_ms <= 0 or not _VECTOR_SLOTS.acquire(blocking=False):
        raise TimeoutExceededError("vector", budget_ms)
    try:
        future = _VECTOR_WORKERS.submit(fn)
    except BaseException:
        _VECTOR_SLOTS.release()
        raise
    future.add_done_callback(lambda _: _VECTOR_SLOTS.release())
    try:
        return future.result(timeout=budget_ms / 1000)
    except concurrent.futures.TimeoutError as exc:
        raise TimeoutExceededError("vector", budget_ms) from exc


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
    "with_deadline",
]
