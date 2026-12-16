"""Backend-neutral lifetime tokens for asynchronous checkpoint I/O."""

from __future__ import annotations

import asyncio
from collections.abc import Hashable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any


@dataclass(eq=False)
class ActivityScope:
    """An invocation token inherited by its asynchronous saver tasks."""

    key: Hashable
    session: Any = None
    lock_key: int = 0
    active: bool = True
    accepting: bool = True
    pending: set[asyncio.Task[Any]] = field(default_factory=set)

    def assert_usable(self) -> None:
        if not self.active or (not self.accepting and _accepted_io.get() is not self):
            raise RuntimeError("checkpoint activity scope has ended")

    @contextmanager
    def bind(self) -> Iterator[None]:
        token = _activity_context.set({**(_activity_context.get() or {}), self.key: self})
        try:
            yield
        finally:
            _activity_context.reset(token)

    @contextmanager
    def accepted_io(self) -> Iterator[None]:
        token = _accepted_io.set(self)
        try:
            yield
        finally:
            _accepted_io.reset(token)


_activity_context: ContextVar[dict[Hashable, ActivityScope] | None] = ContextVar("checkpoint_activity", default=None)
_accepted_io: ContextVar[ActivityScope | None] = ContextVar("accepted_checkpoint_io", default=None)


def current_scope(key: Hashable) -> ActivityScope | None:
    """Return inherited ended tokens too, allowing late I/O to fail closed."""
    return (_activity_context.get() or {}).get(key)
