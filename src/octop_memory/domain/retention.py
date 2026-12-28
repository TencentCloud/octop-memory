"""Source-based retention rules shared by capture, extraction and recall.

401/timeout keywords do not identify a source: users may discuss these normally.
Only an explicit host marker identifies synthetic output.
User/manual quotes of that envelope are not runtime errors. User withdrawal
directions have their own narrow policy, independent of runtime errors.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import NamedTuple, Protocol, runtime_checkable

from octop_memory.domain.datetime import as_utc
from octop_memory.types import AtomCard, Candidate, RawEvent

MANUAL_DOCUMENTS_META_KEY = "manual_documents/v1"
MANUAL_DOCUMENTS_RECALL_KEY = "manual_documents/recall/v1"


PROMPT_EXCLUSION_PREFIX = "prompt_excluded/v1/"
WITHDRAWN_REPLY = "withdrawn"


def prompt_exclusion_key(event_id: str) -> str:
    """Keep only an opaque ID while an archived source outlives its retired fact or parent."""
    return PROMPT_EXCLUSION_PREFIX + hashlib.sha256(event_id.encode()).hexdigest()


def manual_documents_revision(documents: dict[str, str]) -> str:
    """Revision of the two authoritative documents, including absent files."""
    canonical = {name: documents.get(name, "") for name in ("USER.md", "MEMORY.md")}
    return hashlib.sha256(json.dumps(canonical, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def normalize_manual_fact(text: str) -> str:
    """Remove Markdown bullet/formatting whitespace while preserving factual values."""
    text = re.sub(r"^\s*[-+*]\s+", "", text)
    return " ".join(text.replace("**", "").replace("`", "").split())


def is_runtime_error(event: RawEvent) -> bool:
    """Identify synthetic assistant failures without filtering user error reports."""
    if event.event_type != "assistant_message" or event.payload.get("role") == "user":
        return False
    return event.payload.get("octop_runtime_error") is True


# A request to stop remembering is a control turn. Do not classify a reminder,
# a quoted example or a third person's report as a request from this user.
_WITHDRAWAL = re.compile(
    r"^(?:please\s+)?(?:(?:can|could|would|will)\s+you\s+(?:please\s+)?)?"
    r"(?:(?:forget|stop\s+remembering|(?:do\s+not|don['\u2019]t)\s+(?:remember|store|retain))\s+"
    r"(?!to\s)(?:(?:about|that)\s+)?|(?:delete|remove|erase)\s+"
    r"(?=[^\n]*(?:from (?:your )?memory|my (?:personal )?data)))"
    r"|^(?:麻烦|请|能否|可以)?(?:你|帮我)?(?:忘记|忘掉|别再记住|不要(?:再)?(?:记住|记得|保存|记录)|"
    r"从记忆(?:里|中)(?:删除|移除|清除)|(?:删除|清除)(?=[^\n]*记忆))(?!了|要)",
    re.I,
)


def withdrawal_target(text: str) -> str | None:
    """Recognise an explicit request for suppression, never a deletion instruction."""
    body = text.strip()
    match = _WITHDRAWAL.match(body)
    if match is None:
        return None
    target = body[match.end() :].strip(" \t。.?!？\uff01,，:：")
    # Bare 忘记 is also a common way to open a support question. It is
    # not a request to suppress a password, a PIN, or an appointment.
    if body.startswith(("忘记", "忘掉")) and re.search(r"怎么(?:办|找回|恢复|重置)|如何|咋办|了[，,？?]?$", body):
        return None
    return target or None


@dataclass(frozen=True)
class RecallOrigin:
    """Source policy only. Raw content never crosses into a prompt candidate."""

    session_id: str | None
    withdrawn: bool


def _scope_key(host: str, user: str | None, session: str | None, thread: str | None, statement: str) -> str | None:
    """Address a short, exact user statement. Never infer consent by similarity."""
    if not statement or len(statement) > 512 or not (user or session or thread):
        return None
    owner = [user] if user else [None, session, thread]
    normalized = statement.strip(" \t。.?!？\uff01").casefold()
    if not normalized:
        return None
    data = json.dumps([host, owner, normalized], ensure_ascii=False).encode()
    return "withdrawal/v1/" + hashlib.sha256(data).hexdigest()


def withdrawal_receipts(events: Sequence[RawEvent]) -> list[tuple[str, str]]:
    """Persist only an opaque lookup key and cutoff, atomically with capture."""
    latest: dict[str, str] = {}
    for event in events:
        if event.event_type != "user_message" or not (target := withdrawal_target(event.content)):
            continue
        key = _scope_key(event.host, event.user, event.session_id, event.thread_id, target)
        if key:
            stamp = as_utc(event.timestamp).isoformat(timespec="microseconds")
            latest[key] = max(latest.get(key, ""), stamp)
    return sorted(latest.items())


class OriginInput(NamedTuple):
    id: str
    host: str
    user: str | None
    session_id: str | None
    thread_id: str | None
    timestamp: datetime
    hint: str
    event_type: str


def origin_policy(
    rows: Iterable[OriginInput], read_receipts: Callable[[list[str]], dict[str, str]]
) -> dict[str, RecallOrigin]:
    """Only examine cited sources. A later re-statement is fresh evidence."""
    policy: dict[str, RecallOrigin] = {}
    prior: dict[str, tuple[str, datetime]] = {}
    replies: dict[str, str] = {}
    for row in rows:
        control = bool(withdrawal_target(row.hint))
        policy[row.id] = RecallOrigin(row.session_id, control)
        if not control and (key := _scope_key(row.host, row.user, row.session_id, row.thread_id, row.hint)):
            prior[row.id] = key, row.timestamp
        elif row.event_type == "assistant_message":
            # A bounded raw GC pass may have removed a withdrawn parent but
            # left its reply. A rejected draft only restricts prompt quotes.
            replies[prompt_exclusion_key(row.id)] = row.id
    if prior or replies:
        receipts = read_receipts([*dict.fromkeys(k for k, _ in prior.values()), *replies])
        for key, reply_id in replies.items():
            if receipts.get(key) == WITHDRAWN_REPLY:
                policy[reply_id] = RecallOrigin(policy[reply_id].session_id, True)
        for event_id, (key, when) in prior.items():
            if key in receipts and as_utc(when).isoformat(timespec="microseconds") < receipts[key]:
                policy[event_id] = RecallOrigin(policy[event_id].session_id, True)
    return policy


def is_withdrawal_atom(atom: AtomCard) -> bool:
    """An older extractor could recast a request to forget as a positive assertion."""
    return bool(withdrawal_target(atom.verbatim_quote) or withdrawal_target(atom.assertion))


@runtime_checkable
class OriginReader(Protocol):
    def recall_origins(self, event_ids: Sequence[str]) -> dict[str, RecallOrigin]: ...


@runtime_checkable
class ReplyParentReader(Protocol):
    """Optional reply provenance for history lookup and incremental extraction."""

    def reply_parent_ids(self, reply_ids: Sequence[str]) -> dict[str, str]: ...


def _read_controls(
    source: object, event_ids: Sequence[str], possible_replies: Sequence[str]
) -> tuple[dict[str, RecallOrigin], dict[str, str]]:
    """Read only origin status and reply links, including a parent outside the selected results."""
    if not event_ids or not isinstance(source, OriginReader):
        return {}, {}
    # Both built-in backends resolve only assistant events, within a single
    # host, thread and session. No message body is returned by either read.
    parents = (
        source.reply_parent_ids(possible_replies) if possible_replies and isinstance(source, ReplyParentReader) else {}
    )
    cited = list(dict.fromkeys((*event_ids, *parents.values())))
    return source.recall_origins(cited), parents


def eligible_history(source: object, events: list[RawEvent]) -> list[RawEvent]:
    """Screen explicit search results, preserving the original event order and content."""
    if not events:
        return []
    replies = [e.id for e in events if e.event_type == "assistant_message"]
    origins, parents = _read_controls(source, [e.id for e in events], replies)
    hidden = {k for k, o in origins.items() if o.withdrawn}
    return extraction_evidence(events, hidden_ids=hidden, reply_parents=parents)


def citation_controls(source: object, ids: Sequence[str]) -> tuple[dict[str, RecallOrigin], set[str]]:
    """Apply withdrawals to all cited events, including paraphrases of withdrawn turns."""
    provenance, parents = _read_controls(source, ids, ids)
    withdrawn = {k for k, origin in provenance.items() if origin.withdrawn}
    withdrawn.update(reply for reply, parent in parents.items() if parent in withdrawn)
    return provenance, withdrawn


def eligible_origins(source: object, atoms: Sequence[AtomCard]) -> dict[str, str | None]:
    """Apply the same provenance checks before prompt injection and vector export.

    A legacy Atom may cite a withdrawal alongside an otherwise normal quote.
    Custom stores without policy reads still enforce the text-level rule.
    """
    if not atoms:
        return {}
    ids = list(dict.fromkeys(ref for a in atoms for ref in (*a.raw_event_ids, a.quote_event_id) if ref))
    provenance, withdrawn = citation_controls(source, ids)
    allowed: dict[str, str | None] = {}
    for atom in atoms:
        if atom.deprecated_at or is_withdrawal_atom(atom):
            continue
        if atom.quote_event_id in withdrawn or not withdrawn.isdisjoint(atom.raw_event_ids):
            continue
        origin = provenance.get(atom.quote_event_id)
        allowed[atom.id] = origin.session_id if origin else None
    return allowed


def extraction_evidence(
    events: list[RawEvent], *, hidden_ids: Iterable[str] = (), reply_parents: Mapping[str, str] | None = None
) -> list[RawEvent]:
    """Exclude control turns and their replies before batching or model calls.

    Keep raw records and cursor accounting intact. Scope reply suppression to
    this conversation, and stop at the next user turn. An exact retraction in
    this batch also excludes the earlier statement from the same user.
    """
    # Stores list newest first. Callers may also supply chronological
    # batches. Evaluate conversational state in time order while keeping the
    # original ordering of the retained evidence (and hence prompt IDs).
    chronological = sorted(events, key=lambda e: (as_utc(e.timestamp), e.event_type == "assistant_message"))
    controls: set[tuple[str, str | None, str | None]] = set()
    hidden = set(hidden_ids)
    withdrawn: set[tuple[str, str | None, str | None, str | None, str]] = set()
    for event in reversed(chronological):
        if event.event_type != "user_message":
            continue
        target = withdrawal_target(event.content)
        if target:
            hidden.add(event.id)
            withdrawn.add((event.host, event.session_id, event.thread_id, event.user, target.casefold()))
        elif (
            withdrawn
            and (
                event.host,
                event.session_id,
                event.thread_id,
                event.user,
                event.content.strip(" \t。.?!？\uff01").casefold(),
            )
            in withdrawn
        ):
            hidden.add(event.id)
    for event in chronological:
        if is_runtime_error(event) or event.payload.get("manual_document_evidence"):
            hidden.add(event.id)
            continue
        session = (event.host, event.session_id, event.thread_id)
        if event.event_type == "user_message":
            if event.id in hidden:
                controls.add(session)
                continue
            controls.discard(session)
        if event.event_type == "assistant_message":
            # Keyword results may skip the actual parent, or an intervening
            # ordinary request. Full extraction batches already carry turns.
            parent = reply_parents.get(event.id) if reply_parents else None
            blocked = parent in hidden if parent else session in controls
            if blocked:
                hidden.add(event.id)
    return [event for event in events if event.id not in hidden]


def is_runtime_error_candidate(candidate: Candidate, get_raw: Callable[[str], RawEvent | None]) -> bool:
    """True only for automatic candidates demonstrably based on runtime failures.

    User approvals and manual saves are protected by provenance, never phrases.
    Every cited source must be explicitly marked; mixed, missing or unmarked
    evidence is ineligible for automatic retirement.
    """
    if candidate.decided_by == "user" or candidate.extractor_version.startswith("manual/"):
        return False
    events = {key: get_raw(key) for key in set([*candidate.raw_event_ids, candidate.quote_event_id]) if key}
    return bool(events) and all(event is not None and is_runtime_error(event) for event in events.values())
