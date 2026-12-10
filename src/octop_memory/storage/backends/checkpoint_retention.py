"""Backend-independent checkpoint dependency planning."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

# ID, parent ID, format version, stored channels, messages channel version exists.
type CheckpointRetentionRow = tuple[str, str | None, int, Iterable[str], bool]

_TASK_NAMESPACE = re.compile(r"[^:|]+:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_MAX_CHECKPOINT_PARENTS = 10_000

# Hosts compare this constant before enabling destructive defaults.
# 2 requires task-scoped subgraph deletion, SQLite activity exclusion, and
# an error when a delta parent chain is missing. Older packages do not define it.
CHECKPOINT_RETENTION_CAPABILITY = 2


def is_task_namespace(namespace: str) -> bool:
    """Recognize LangGraph paths whose segments all carry task IDs."""
    return all(_TASK_NAMESPACE.fullmatch(part) for part in namespace.split("|"))


def select_victim_ids(ids: list[str], *, keep_last: int | None, cutoff_id: str | None) -> list[str]:
    """Select from newest-first IDs. Always retain the newest checkpoint."""
    survivors = set(ids[: keep_last or 1])
    if cutoff_id is not None:
        survivors.update(cid for cid in ids if cid >= cutoff_id)
    return [cid for cid in ids if cid not in survivors]


def checkpoint_has_pending_work(checkpoint: Mapping[str, Any]) -> bool:
    values = checkpoint["channel_values"]
    return bool(
        any(name.startswith("branch:to:") for name in values)
        or "__start__" in values
        or values.get("__pregel_tasks")
        or values.get("__interrupt__")
        or checkpoint.get("pending_sends")
    )


def unwrap_messages_snapshot(messages: Any) -> Any:
    try:
        from langgraph.checkpoint.serde.types import _DeltaSnapshot
    except ImportError:
        return messages
    return messages.value if isinstance(messages, _DeltaSnapshot) else messages


def messages_end_with_final_reply(messages: Any) -> bool:
    messages = unwrap_messages_snapshot(messages)
    if not isinstance(messages, list) or not messages:
        return False
    last = messages[-1]
    if isinstance(last, dict):
        return str(last.get("type") or "") in {"ai", "AIMessage", "AIMessageChunk"} and not last.get("tool_calls")
    return (
        type(last).__name__ in {"AIMessage", "AIMessageChunk"} or getattr(last, "type", None) == "ai"
    ) and not getattr(last, "tool_calls", None)


def _can_replay_channel(name: str) -> bool:
    # LangGraph uses these names for scheduling and task bookkeeping, not
    # DeltaChannel data. Consumed branch triggers routinely disappear from
    # channel_values while remaining in channel_versions.
    return not name.startswith("branch:to:") and name not in {
        "__start__",
        "__pregel_tasks",
        "__error__",
        "__interrupt__",
        "__resume__",
        "__return__",
        "__no_writes__",
    }


@dataclass
class CheckpointPrunePlan:
    victims: list[str]
    detach: list[str]
    message_snapshot_ids: list[str]


def plan_checkpoint_dependencies(
    checkpoints: Iterable[CheckpointRetentionRow],
    write_channels: Iterable[tuple[str, str]],
    candidates: list[str],
    *,
    snapshot_messages: bool = False,
) -> CheckpointPrunePlan:
    """Find safe cuts and message-only boundaries over an ordered parent graph."""
    if not candidates:
        return CheckpointPrunePlan([], [], [])
    candidate_ids = set(candidates)
    writes: dict[str, set[str]] = defaultdict(set)
    sends: set[str] = set()
    for cid, channel in write_channels:
        if channel == "__pregel_tasks":
            sends.add(cid)
        if _can_replay_channel(channel):
            writes[cid].add(channel)

    channels_through: dict[str, set[str]] = {}
    parents: dict[str, str | None] = {}
    needs_parent: set[str] = set()
    message_boundaries: set[str] = set()
    for cid, parent, version, stored, messages_versioned in checkpoints:
        if parent is not None and parent not in parents:
            raise ValueError("Missing or out-of-order checkpoint ancestor")
        values = {name for name in stored if _can_replay_channel(name)}
        inherited = channels_through[parent] if parent is not None else set()
        missing = inherited - values
        if (
            snapshot_messages
            and version == 4
            and missing == {"messages"}
            and messages_versioned
            and cid not in candidate_ids
            and parent in candidate_ids
        ):
            message_boundaries.add(cid)
        # Older readers can reconstruct pending sends from the parent's
        # writes. An unknown newer format may have additional dependencies.
        elif missing or (version < 4 and parent in sends) or version > 4:
            needs_parent.add(cid)
        parents[cid] = parent
        channels_through[cid] = inherited | values | writes.get(cid, set())

    keep = parents.keys() - candidate_ids
    for cid in reversed(parents):
        parent = parents[cid]
        if parent is not None and cid in keep and cid in needs_parent:
            keep.add(parent)
    victims = [cid for cid in candidates if cid not in keep]
    detach = [cid for cid in keep if parents[cid] is not None and parents[cid] not in keep]
    return CheckpointPrunePlan(victims, detach, sorted(message_boundaries.intersection(detach)))


class CheckpointMessageError(ValueError):
    """Latest messages could not be reconstructed without inventing or dropping state."""


def read_latest_root_messages(saver: Any, thread_id: str, *, messages_channel: Any = None) -> list[Any]:
    """Return the newest root transcript from a saver already opened by the caller.

    A missing checkpoint or a stored empty list is an empty transcript.
    ``_DeltaSnapshot`` values are unwrapped. Any other representation is
    replayed with ``messages_channel``. Decode and replay failures raise
    :class:`CheckpointMessageError` instead of looking like an empty history.
    """
    if not isinstance(thread_id, str) or not thread_id:
        raise CheckpointMessageError("checkpoint message reads require a nonempty thread_id")
    config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
    try:
        checkpoint_tuple = saver.get_tuple(config)
    except CheckpointMessageError:
        raise
    except Exception as exc:
        raise CheckpointMessageError("checkpoint message read failed") from exc
    if checkpoint_tuple is None:
        return []
    values = checkpoint_tuple.checkpoint.get("channel_values") or {}
    if "messages" in values:
        messages = unwrap_messages_snapshot(values["messages"])
        if isinstance(messages, list):
            return messages
        raise CheckpointMessageError("checkpoint messages are not a concrete list")
    if messages_channel is None:
        raise CheckpointMessageError("checkpoint messages are not a concrete list")
    _require_message_ancestors(saver, checkpoint_tuple)
    checkpoint_id = checkpoint_tuple.checkpoint.get("id") or checkpoint_tuple.config["configurable"]["checkpoint_id"]
    try:
        from langgraph._internal._typing import MISSING
        from langgraph.checkpoint.base import BaseCheckpointSaver

        history = BaseCheckpointSaver.get_delta_channel_history(
            saver,
            config={"configurable": {"thread_id": thread_id, "checkpoint_ns": "", "checkpoint_id": checkpoint_id}},
            channels=["messages"],
        )["messages"]
        reduced = messages_channel.from_checkpoint(history.get("seed", MISSING))
        reduced.replay_writes(history["writes"])
        messages = unwrap_messages_snapshot(reduced.get())
    except CheckpointMessageError:
        raise
    except Exception as exc:
        raise CheckpointMessageError("checkpoint message replay failed") from exc
    if not isinstance(messages, list):
        raise CheckpointMessageError("replayed checkpoint messages are not a list")
    return messages


def _require_message_ancestors(saver: Any, checkpoint_tuple: Any) -> None:
    """Fail when a declared parent needed for message replay cannot be read.

    ``get_delta_channel_history`` stops at a missing parent and lets the caller
    start from an empty seed. A missing checkpoint, a real empty list, and a
    chain that reaches a root or an inline messages value stay valid.
    """
    current = checkpoint_tuple
    seen: set[str] = set()
    for _ in range(_MAX_CHECKPOINT_PARENTS):
        configurable = current.config.get("configurable", {})
        checkpoint_id = str(configurable.get("checkpoint_id") or current.checkpoint.get("id") or "")
        if checkpoint_id:
            if checkpoint_id in seen:
                raise CheckpointMessageError("checkpoint parent chain contains a cycle")
            seen.add(checkpoint_id)
        if "messages" in (current.checkpoint.get("channel_values") or {}):
            return
        parent = current.parent_config
        if not parent:
            return
        try:
            parent_tuple = saver.get_tuple(parent)
        except CheckpointMessageError:
            raise
        except Exception as exc:
            raise CheckpointMessageError("checkpoint parent could not be read") from exc
        if parent_tuple is None:
            raise CheckpointMessageError("checkpoint parent is missing")
        current = parent_tuple
    raise CheckpointMessageError("checkpoint parent chain is too long")
