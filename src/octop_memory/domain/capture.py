"""Source identities used by raw capture and by the legacy receipt backfill."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from typing import Any

from octop_memory.domain.datetime import as_utc
from octop_memory.domain.disclosure import OMITTED
from octop_memory.domain.retention import reply_guard_key, stopped_content, turn_label, withdrawal_receipts
from octop_memory.types import RawEvent


def capture_event_key(payload: dict[str, Any], event: dict[str, Any]) -> str:
    """Stable per-event id inside a space/session scope (client ``src_key`` first)."""
    src_key = str(payload.get("src_key") or "").strip()
    if src_key:
        return f"src:{src_key}"
    digest = hashlib.sha256()
    digest.update(str(event.get("event_type") or "").encode("utf-8", "replace"))
    digest.update(b"\x00")
    digest.update(str(event.get("content") or "").encode("utf-8", "replace"))
    digest.update(b"\x00")
    digest.update(str(event.get("timestamp_iso") or "").encode("utf-8", "replace"))
    return f"hash:{digest.hexdigest()}"


def stored_event_key(event: RawEvent) -> str:
    stored = event.payload.get("octop_event_key")
    if isinstance(stored, str) and stored.strip():
        return stored.strip()
    return capture_event_key(
        event.payload,
        {"event_type": event.event_type, "content": event.content, "timestamp_iso": event.timestamp.isoformat()},
    )


def receipt_key(caller: str, session: str, *source: str) -> str:
    """The two-field digest marks an indexed session; three fields identify a delivery."""
    data = json.dumps([caller, session, *source], ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("ascii")).hexdigest()


def verify_capture_revision(previous: RawEvent, incoming: RawEvent, *, compare_content: bool = True) -> None:
    # An empty tombstone cannot authorize evidence. Do not reconstruct or
    # retain its private body just to compare a later delivery with it.
    if previous.payload.get(OMITTED) is True and not previous.content and previous.payload.get("content_redacted"):
        compare_content = False
    if previous.event_type != incoming.event_type or (compare_content and previous.content != incoming.content):
        raise ValueError("Capture source key has different evidence. Send a new source key for a new revision.")


def limit_content(event: RawEvent, text: str) -> None:
    """Host extensions may mirror the omitted body, including nested strings."""
    event.content = text
    event.payload = {
        key: value
        for key, value in event.payload.items()
        if key in ("role", "speaker", "turn_id", "octop_model_review", "codex_review")
    }
    event.payload[OMITTED] = True
    if not text:
        event.payload["content_redacted"] = True


def protect_delivery(
    events: list[RawEvent],
    fields: dict[str, str],
    read: Callable[[str], str | None],
    write: Callable[[str, str], None],
    *,
    fresh: set[str] | None = None,
) -> None:
    """Check fresh writes, respecting earlier controls in this delivery.

    Already-received events establish no fresh authority. Do not apply a
    delivery's stale instructions to an archive or to future retries.
    """
    modes: dict[str, str] = {}

    def mode(key: str) -> str:
        if key not in modes:
            modes[key] = read(key) or ""
        return modes[key]

    restrict_reply: bool | None = None
    previous_turn = ""
    for event in events:
        if fresh is not None and event.id not in fresh:
            if event.event_type == "user_message":
                restrict_reply = bool(event.payload.get(OMITTED))
                previous_turn = turn_label(event)
            continue
        if event.event_type == "user_message" and event.payload.get("role", "user") == "user":
            controls = withdrawal_receipts([event], include_long=False)
            for key, value in controls:
                if key.endswith("/mode"):
                    modes[key] = max(mode(key), value)
            if not event.payload.get("content_redacted"):
                text = stopped_content(event, fields.get(event.id), mode)
                if text != event.content:
                    limit_content(event, text)
            previous_turn = turn_label(event)
            restrict_reply = bool(event.payload.get(OMITTED) or controls)
            # Some hosts deliver a response separately, possibly after GC
            # or a second request. A turn key stays held. Without one only
            # the latest pending response in this conversation can be known.
            if event.session_id or event.thread_id:
                stamp = as_utc(event.timestamp).isoformat(timespec="microseconds")
                key = reply_guard_key(event, "")
                last = mode(key)
                guard = stamp + ("|hold" if restrict_reply else "|clear")
                if guard > last and (restrict_reply or last.endswith("|hold")):
                    write(key, guard)
                    modes[key] = guard
                if previous_turn and restrict_reply:
                    key = reply_guard_key(event, previous_turn)
                    write(key, guard)
                    modes[key] = guard
        elif event.event_type == "assistant_message":
            label = turn_label(event)
            blocked = restrict_reply and (not label or not previous_turn or label == previous_turn)
            if not blocked and (event.session_id or event.thread_id) and (label or restrict_reply is None):
                blocked = mode(reply_guard_key(event, label)).endswith("|hold")
            if blocked:
                limit_content(event, "")
