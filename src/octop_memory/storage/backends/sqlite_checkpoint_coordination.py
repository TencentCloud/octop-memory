"""Coordinate SQLite checkpoint reads with retention.

Graph activity holds a shared lease from the first restore read until accepted
saver I/O has finished. Maintenance takes the matching exclusive lease or
skips that thread. The in-process gate covers one process, including two
``Memory`` instances of the same file. A sidecar file lock covers other
processes that use this module. Writers that never take the lease, including
older Memory releases and raw saver calls, are outside this protocol;
automatic pruning must not be described as safe for those deployments.

Lock order is always the in-process gate, then the file lock, then the saver
connection. Exclusive acquisition never waits and never upgrades a shared
lease, so a prune invoked from inside an active read cannot deadlock.
"""

from __future__ import annotations

import hashlib
import os
import threading
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - POSIX hosts provide fcntl
    fcntl = None  # type: ignore[assignment]

_REGISTRY_LOCK = threading.Lock()
_GATES: dict[tuple[str, str], _Gate] = {}
_LEASES: ContextVar[dict[tuple[str, str], list[Lease]] | None] = ContextVar("sqlite_checkpoint_leases", default=None)


@dataclass
class _Gate:
    condition: threading.Condition
    readers: int = 0
    writer: int = 0
    writer_thread: int | None = None
    fd: int | None = None
    file_shared: int = 0
    file_exclusive: int = 0


@dataclass
class Lease:
    """One shared or exclusive hold.

    Same-owner reentry on this context shares the object and only changes
    ``depth``. A different owner never reuses it. ``covered`` is a same-thread
    shared enter that sits inside an exclusive hold without changing the gate.
    """

    key: tuple[str, str]
    owner: int
    kind: str
    depth: int
    covered: bool = False
    released: bool = False


def sqlite_db_key(memory: Any) -> str | None:
    """Identity shared by every instance that opens the same SQLite file."""
    backend = getattr(memory, "_backend", None) or getattr(memory, "backend", None)
    raw = getattr(backend, "_db_path", None)
    if raw is None:
        return None
    text = str(raw)
    if text == ":memory:":
        return f"memory:{id(backend)}"
    return str(Path(text).expanduser().resolve())


def _gate(key: tuple[str, str]) -> _Gate:
    with _REGISTRY_LOCK:
        gate = _GATES.get(key)
        if gate is None:
            gate = _Gate(condition=threading.Condition(threading.Lock()))
            _GATES[key] = gate
        return gate


def _stack(key: tuple[str, str]) -> list[Lease]:
    current = _LEASES.get() or {}
    return list(current.get(key) or [])


def _top(key: tuple[str, str]) -> Lease | None:
    stack = _stack(key)
    return stack[-1] if stack else None


def _push(lease: Lease) -> None:
    current = dict(_LEASES.get() or {})
    current[lease.key] = [*_stack(lease.key), lease]
    _LEASES.set(current)


def _pop(lease: Lease) -> None:
    current = dict(_LEASES.get() or {})
    stack = [item for item in _stack(lease.key) if item is not lease]
    if stack:
        current[lease.key] = stack
    else:
        current.pop(lease.key, None)
    _LEASES.set(current)


def _lock_fd(db_key: str, thread_id: str) -> int | None:
    if fcntl is None or db_key.startswith("memory:"):
        return None
    path = Path(db_key)
    directory = path.parent / f".{path.name}.checkpoint-locks"
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / hashlib.sha256(thread_id.encode()).hexdigest()
    return os.open(target, os.O_CREAT | os.O_RDWR, 0o600)


def _flock(fd: int | None, operation: int) -> bool:
    if fd is None or fcntl is None:
        return True
    try:
        fcntl.flock(fd, operation)
    except OSError:
        return False
    return True


def _close_fd(fd: int | None) -> None:
    if fd is None:
        return
    if fcntl is not None:
        with suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
    os.close(fd)


def _file_acquire_shared(gate: _Gate, db_key: str, thread_id: str) -> None:
    """Caller holds ``gate.condition``. The process lock is reference counted."""
    if gate.file_shared or gate.file_exclusive:
        gate.file_shared += 1
        return
    fd = _lock_fd(db_key, thread_id)
    try:
        if not _flock(fd, 0 if fcntl is None else fcntl.LOCK_SH):
            raise OSError("shared checkpoint lease was interrupted")
    except Exception:
        _close_fd(fd)
        raise
    gate.fd = fd
    gate.file_shared = 1


def _file_acquire_exclusive(gate: _Gate, db_key: str, thread_id: str) -> bool:
    """Caller holds ``gate.condition``. Never upgrades a shared process lock."""
    if gate.file_shared:
        return False
    if gate.file_exclusive:
        gate.file_exclusive += 1
        return True
    fd = _lock_fd(db_key, thread_id)
    if not _flock(fd, 0 if fcntl is None else fcntl.LOCK_EX | fcntl.LOCK_NB):
        _close_fd(fd)
        return False
    gate.fd = fd
    gate.file_exclusive = 1
    return True


def _file_release(gate: _Gate, *, exclusive: bool) -> None:
    if exclusive:
        gate.file_exclusive = max(0, gate.file_exclusive - 1)
    else:
        gate.file_shared = max(0, gate.file_shared - 1)
    if gate.file_shared == 0 and gate.file_exclusive == 0 and gate.fd is not None:
        _close_fd(gate.fd)
        gate.fd = None


def acquire_shared(db_key: str, thread_id: str, owner: int) -> Lease:
    """Block only while another thread is pruning this checkpoint thread."""
    key = (db_key, thread_id)
    existing = _top(key)
    if existing is not None and existing.owner == owner and not existing.released:
        existing.depth += 1
        return existing
    gate = _gate(key)
    with gate.condition:
        while gate.writer and gate.writer_thread != threading.get_ident():
            gate.condition.wait()
        if gate.writer and gate.writer_thread == threading.get_ident():
            lease = Lease(key=key, owner=owner, kind="shared", depth=1, covered=True)
            _push(lease)
            return lease
        gate.readers += 1
        try:
            _file_acquire_shared(gate, db_key, thread_id)
        except Exception:
            gate.readers -= 1
            gate.condition.notify_all()
            raise
    lease = Lease(key=key, owner=owner, kind="shared", depth=1)
    _push(lease)
    return lease


def try_acquire_exclusive(db_key: str, thread_id: str, owner: int) -> tuple[Lease | None, bool]:
    """Return ``(lease, created)``. A busy thread returns ``(None, False)``."""
    key = (db_key, thread_id)
    existing = _top(key)
    if existing is not None and existing.owner == owner and not existing.released:
        if existing.kind != "exclusive":
            return None, False
        existing.depth += 1
        return existing, False
    gate = _gate(key)
    with gate.condition:
        if gate.readers or gate.writer:
            return None, False
        if not _file_acquire_exclusive(gate, db_key, thread_id):
            return None, False
        gate.writer = 1
        gate.writer_thread = threading.get_ident()
    lease = Lease(key=key, owner=owner, kind="exclusive", depth=1)
    _push(lease)
    return lease, True


def release_lease(lease: Lease) -> None:
    """Release one outermost hold. Nested enters only decrement ``depth``."""
    if lease.released:
        return
    if lease.depth > 1:
        lease.depth -= 1
        return
    lease.released = True
    _pop(lease)
    if lease.covered:
        return
    gate = _gate(lease.key)
    with gate.condition:
        if lease.kind == "shared":
            gate.readers = max(0, gate.readers - 1)
            _file_release(gate, exclusive=False)
        else:
            gate.writer = 0
            gate.writer_thread = None
            _file_release(gate, exclusive=True)
        gate.condition.notify_all()
