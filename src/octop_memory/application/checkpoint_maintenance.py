"""Backend dispatch for explicit checkpoint maintenance; never boots an agent."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO

from octop_memory.pipeline.lifecycle.checkpoint_gc import _postgres_backend

if TYPE_CHECKING:
    from octop_memory.core import Memory
    from octop_memory.pipeline.lifecycle.checkpoint_gc import CheckpointGcStats

__all__ = [
    "backup_postgres_checkpoints",
    "maintain_checkpoints",
    "read_checkpoint_messages",
    "run_checkpoint_retention",
    "slim_live_checkpoints",
]


def read_checkpoint_messages(saver: Any, thread_id: str, *, messages_channel: Any = None) -> list[Any]:
    """Read one thread's newest root messages without copying saver codecs.

    Empty history is a list. A decode or replay failure raises
    ``CheckpointMessageError`` and must not be stored as a successful projection.
    """
    from octop_memory.storage.backends.checkpoint_retention import read_latest_root_messages

    return read_latest_root_messages(saver, thread_id, messages_channel=messages_channel)


def run_checkpoint_retention(memory: Memory, *, keep_last: int) -> CheckpointGcStats | None:
    """Run dependency-aware host retention on completed SQLite threads.

    PostgreSQL requires a verified thread and an offline window. Return None
    for shared or unsupported stores.
    """
    from octop_memory.storage.backends.sqlite import SqliteMemoryBackend

    if not isinstance(getattr(memory, "backend", None), SqliteMemoryBackend):
        return None

    from octop_memory.pipeline.lifecycle.checkpoint_gc import prune_checkpoints

    return prune_checkpoints(memory, keep_last=keep_last, skip_pending=True)


def backup_postgres_checkpoints(memory: Memory, output: BinaryIO, *, thread_id: str | None = None) -> None:
    """Back up saver tables, optionally limited to a caller-verified thread.

    Keep the thread's maintenance guard (or an offline window across all hosts)
    until backup and pruning complete. With no thread_id the whole store is copied.
    """
    backend = _postgres_backend(memory)
    if backend is None:
        raise ValueError("PostgreSQL checkpoint backup requires a PostgreSQL backend")
    from octop_memory.storage.backends.postgres_checkpoint_retention import backup_checkpoint_tables

    backup_checkpoint_tables(backend, output, thread_id=thread_id)


def maintain_checkpoints(db_path: Path, *, backend: str = "sqlite", **options: Any) -> dict[str, Any]:
    """Inspect/migrate SQLite checkpoints; reject unsupported backends explicitly.

    Options and offline guarantees are defined by the SQLite maintenance job.
    Import it lazily so the core/CLI remain usable without LangGraph extras.
    """
    if backend != "sqlite":
        raise ValueError("Checkpoint field migration is SQLite-only; PostgreSQL keeps its existing saver")
    from octop_memory.storage.backends.sqlite_checkpoint_job import maintain_checkpoints as run

    return run(db_path, **options)


def slim_live_checkpoints(db_path: Path, *, backend: str = "sqlite", **options: Any) -> dict[str, Any]:
    """Host-only live maintenance; the host supplies compatible readers and a pause gate."""
    if backend != "sqlite":
        raise ValueError("Live checkpoint maintenance is SQLite-only")
    from octop_memory.storage.backends.sqlite_checkpoint_live import slim_live_checkpoints as run

    return run(db_path, **options)
