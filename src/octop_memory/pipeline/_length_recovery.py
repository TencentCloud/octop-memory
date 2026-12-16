"""Retry explicitly truncated structured completions with smaller, valid inputs."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Protocol, TypeVar

from octop_memory.types import RawEvent

logger = logging.getLogger(__name__)

# Per extraction stage, shared by every initial batch. A split costs two
# child requests, in addition to the existing bounded JSON repair policy.
_MAX_SPLITS = 15
_MAX_DEPTH = 4
_MIN_FRAGMENT = 128
_BOUNDARY = re.compile(r"\n+|(?<=[。\uff01\uff1f])|(?<=[.!?])\s+|\s+")


class _Result(Protocol):
    warnings: list[str]
    failure_reason: str | None
    llm_calls: int


T = TypeVar("T", bound=_Result)


@dataclass
class Truncated[T]:
    """A provider length signal, distinguished from parse/transport errors."""

    result: T
    split: bool = True
    reason: str = "output length limit"


def _split(events: list[RawEvent]) -> tuple[list[RawEvent], list[RawEvent]] | None:
    if len(events) > 1:
        # Keep source order and IDs, balancing by content rather than turn count.
        weights = [len(e.content) + 200 for e in events]
        remaining = sum(weights)
        cut = 1
        best = remaining
        for i, weight in enumerate(weights[:-1], 1):
            remaining -= 2 * weight
            if abs(remaining) < best:
                cut, best = i, abs(remaining)
        return events[:cut], events[cut:]

    event = events[0]
    text = event.content
    if len(text) < 2 * _MIN_FRAGMENT:
        return None
    middle = len(text) // 2
    margin = max(_MIN_FRAGMENT, len(text) // 3)
    boundaries = (m.end() for m in _BOUNDARY.finditer(text, margin, len(text) - margin))
    cut = min(boundaries, key=lambda pos: abs(pos - middle), default=middle)
    left, right = text[:cut], text[cut:]
    if not left.strip() or not right.strip():
        return None
    # Never split a serialized JSON document or mutate the stored RawEvent.
    return [replace(event, content=left)], [replace(event, content=right)]


@dataclass
class LengthRecovery:
    splits_left: int = _MAX_SPLITS

    def run(
        self,
        events: list[RawEvent],
        attempt: Callable[[list[RawEvent], int], T | Truncated[T]],
        merge: Callable[[list[T]], T],
        depth: int = 0,
    ) -> T:
        outcome = attempt(events, depth)
        if not isinstance(outcome, Truncated):
            return outcome
        parent = outcome.result
        parts = _split(events) if outcome.split and depth < _MAX_DEPTH and self.splits_left > 0 else None
        if parts is None:
            logger.warning("extraction reached %s at split depth %d (%d events)", outcome.reason, depth, len(events))
            parent.warnings.append(f"{outcome.reason}: cannot split further or split budget exhausted")
            return parent

        self.splits_left -= 1
        parent.warnings.append(f"{outcome.reason}: split {len(events)} event(s) at depth {depth + 1}")
        children = []
        for part in parts:
            child = self.run(part, attempt, merge, depth + 1)
            children.append(child)
            if child.failure_reason is not None:
                # Do not expose a successful sibling as a complete result. This
                # also protects Episode writes, which do not use the L1 cursor.
                parent.failure_reason = child.failure_reason
                for item in children:
                    parent.llm_calls += item.llm_calls
                    parent.warnings.extend(item.warnings)
                return parent
        result = merge(children)
        result.llm_calls += parent.llm_calls
        result.warnings[:0] = parent.warnings
        return result
