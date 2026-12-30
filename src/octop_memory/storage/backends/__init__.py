"""Memory backend protocol and registry."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, replace
from datetime import datetime
from itertools import batched
from typing import Any, Protocol, Self, runtime_checkable

from octop_memory.domain.datetime import as_utc
from octop_memory.domain.disclosure import permitted_prefix
from octop_memory.domain.retention import (
    ORIGIN_PREFIX,
    WITHDRAWN_REPLY,
    OriginInput,
    OriginReader,
    RecallOrigin,
    ReplyParentReader,
    origin_policy,
    reply_field_key,
    speaker_text,
    withdrawal_addresses,
    withdrawal_blocked,
)
from octop_memory.domain.retention import (
    PROMPT_EXCLUSION_PREFIX as PROMPT_EXCLUSION_PREFIX,
)
from octop_memory.domain.retention import (
    prompt_exclusion_key as prompt_exclusion_key,
)
from octop_memory.types import (
    ActiveEntity,
    Alias,
    AtomCard,
    Candidate,
    CandidateStatus,
    DigestPeriod,
    DigestRecord,
    Entity,
    EntityPage,
    EntityType,
    Episode,
    ImportanceLevel,
    JournalAction,
    JournalEntry,
    MemoryNode,
    RawEvent,
    RawEventType,
    Topic,
)

# Only opaque retention families are transferable. Other metadata includes host
# credentials, application state and document snapshots and must remain local.
RETENTION_PREFIXES = (
    "withdrawal/v1/",
    "withdrawal/v2/",
    "withdrawal/field/v1/",
    "withdrawal/pending/v1/",
    "withdrawal/link/v1/",
    ORIGIN_PREFIX,
    PROMPT_EXCLUSION_PREFIX,
    "role_until/v1/",
)
LEGACY_BODY_LIMIT = 64 * 1024


def purged_references(rows: Iterable[Any]) -> set[str]:
    """Decode only the two returned reference columns, never the underlying text."""
    ids: set[str] = set()
    for row in rows:
        ids.add(row["quote_event_id"])
        refs = row["raw_event_ids"]
        if isinstance(refs, str):
            refs = json.loads(refs)
        if isinstance(refs, list):
            ids.update(ref for ref in refs if isinstance(ref, str))
    return ids


@runtime_checkable
class PromptEvidenceReader(OriginReader, ReplyParentReader, Protocol):
    """Optional capability. Only stores with all three guards can supply a prompt quote."""

    def blocked_evidence_ids(self, event_ids: Sequence[str]) -> set[str]:
        """Return the requested sources cited by retired facts or unapproved drafts."""
        ...


def purged_withdrawals(rows: Iterable[Any]) -> list[tuple[str, str]]:
    """Only a withdrawal, unlike a quotation hold, must outlive the deleted raw row."""
    return [(row["key"] + "/purged", WITHDRAWN_REPLY) for row in rows if row["value"] == WITHDRAWN_REPLY]


def pruned_origin_key(event_id: str) -> str:
    return ORIGIN_PREFIX + prompt_exclusion_key(event_id).removeprefix(PROMPT_EXCLUSION_PREFIX)


def _blocked_origins(
    checks: dict[str, tuple[str, tuple[str, ...]]], lookup: Callable[[list[str]], dict[str, str]]
) -> set[str]:
    needed: set[str] = set()
    for _, addresses in checks.values():
        needed.update(addresses)
        needed.update(k + "/mode" for k in addresses if k.startswith("withdrawal/field/") and not k.endswith("/mode"))
    if not needed:
        return set()
    controls = lookup(list(needed))
    return {key for key, (stamp, selectors) in checks.items() if withdrawal_blocked(selectors, stamp, controls)}


def _read_with_origins(
    keys: list[str], lookup: Callable[[list[str]], dict[str, str]], retained: set[str] | None = None
) -> dict[str, str]:
    """Use the normal tombstone query for live replies and missing citations.

    Only a hit on a retained origin needs a second lookup. The return value
    projects still-active restrictions onto the ordinary /purged keys.
    """
    mapped = {
        ORIGIN_PREFIX + key.removeprefix(PROMPT_EXCLUSION_PREFIX).removesuffix("/purged"): key
        for key in keys
        if key.startswith(PROMPT_EXCLUSION_PREFIX) and key.endswith("/purged")
    }
    receipts = lookup([*keys, *mapped])
    checks: dict[str, tuple[str, tuple[str, ...]]] = {}
    for marker, key in mapped.items():
        if record := receipts.pop(marker, None):
            if retained is not None:
                retained.add(marker)
            stamp, *addresses = record.split("|")
            checks[key] = stamp, tuple(addresses)
    for key in _blocked_origins(checks, lookup):
        receipts[key] = WITHDRAWN_REPLY
    return receipts


def recall_with_origins(
    event_ids: Sequence[str],
    rows: Iterable[OriginInput],
    lookup: Callable[[list[str]], dict[str, str]],
    guarded_texts: Callable[[list[str], list[str]], dict[str, str]],
) -> dict[str, RecallOrigin]:
    """Recheck absent citations without retaining bodies, users or mixed-turn permissions."""
    retained: set[str] = set()
    replies: set[str] = set()
    long_users: dict[str, OriginInput] = {}

    def sources() -> Iterator[OriginInput]:
        for row in rows:
            if row.event_type == "assistant_message":
                replies.add(row.id)
            elif row.event_type == "user_message" and len(row.hint) == 513:
                long_users[row.id] = row
            yield row

    origins = origin_policy(sources(), lambda keys: _read_with_origins(keys, lookup, retained))
    if retained:
        for eid in replies:
            if pruned_origin_key(eid) in retained:
                origins[eid] = replace(origins[eid], detached_reply=True)
    # Origin selectors cover field controls only. An archived private suffix
    # must still be checked independently, even when selectors are present.
    for batch in batched((eid for eid in long_users if not origins[eid].withdrawn), 32):
        legacy = [eid for eid in batch if pruned_origin_key(eid) not in retained]
        bodies = guarded_texts(list(batch), legacy)
        if not bodies:
            continue
        fields = set(bodies).intersection(legacy)
        links = lookup([reply_field_key(eid) for eid in fields]) if fields else {}
        checks: dict[str, tuple[str, tuple[str, ...]]] = {}
        for eid, text in bodies.items():
            row = long_users[eid]._replace(hint=text)
            direct = speaker_text(text, row.speaker)
            if len(text) > LEGACY_BODY_LIMIT or permitted_prefix(direct) != direct:
                # An unchecked suffix cannot establish that a source is safe.
                origins[eid] = RecallOrigin(origins[eid].session_id, True)
                continue
            if eid not in fields:
                continue
            addresses = withdrawal_addresses(row, links.get(reply_field_key(eid)))
            checks[eid] = as_utc(row.timestamp).isoformat(timespec="microseconds"), addresses
        for eid in _blocked_origins(checks, lookup):
            origins[eid] = RecallOrigin(origins[eid].session_id, True)
    missing = {prompt_exclusion_key(eid) + "/purged": eid for eid in event_ids if eid not in origins}
    if missing:
        for key in _read_with_origins(list(missing), lookup):
            origins[missing[key]] = RecallOrigin(None, True)
    return origins


def _retained_origins(
    keep: dict[str, list[str]],
    fetch: Callable[[list[str]], list[RawEvent]],
    links: Callable[[list[str]], dict[str, str]],
) -> dict[str, str]:
    """Keep only original time and opaque selectors for still-dependent sources."""
    markers: dict[str, str] = {}
    for batch in batched(keep, 128):
        bindings = links([reply_field_key(eid) for eid in batch])
        for event in fetch(list(batch)):
            row = OriginInput(
                event.id,
                event.host,
                event.user,
                event.session_id,
                event.thread_id,
                event.timestamp,
                event.content,
                event.event_type,
                event.payload.get("speaker"),
                event.payload.get("private_detail_omitted") is True,
            )
            addresses = withdrawal_addresses(row, bindings.get(reply_field_key(row.id)))
            stamp = as_utc(row.timestamp).isoformat(timespec="microseconds")
            value = "|".join((stamp, *addresses))
            for eid in keep[event.id]:
                # Even a parent without a supported selector must not be
                # silently replaced by a different user in the same thread.
                if addresses or eid != event.id:
                    markers[pruned_origin_key(eid)] = value
    return markers


def reply_exclusions(
    source: PromptEvidenceReader,
    victims: dict[str, str],
    cited: set[str],
    turns: Callable[[list[str]], Iterable[Any]],
    fetch: Callable[[list[str]], list[RawEvent]],
    links: Callable[[list[str]], dict[str, str]],
) -> dict[str, str]:
    """Keep a policy for deleted citations and replies that outlive their user turn."""
    parent_ids = [eid for eid, kind in victims.items() if kind == "user_message"]
    if not parent_ids:
        return {}
    origins = source.recall_origins(parent_ids)
    withdrawn = {key for key, origin in origins.items() if origin.withdrawn}
    restricted = withdrawn | {key for key, origin in origins.items() if origin.suppress_reply}
    held = restricted | source.blocked_evidence_ids(parent_ids)
    parents: dict[tuple[str, str | None, str | None, str | None, str | None], tuple[int, str]] = {}
    exclusions = {prompt_exclusion_key(eid): WITHDRAWN_REPLY for eid in withdrawn}
    keep = {eid: [eid] for eid in parent_ids if eid in cited and eid not in withdrawn}
    replies: dict[str, str] = {}
    # The same ordering as reply_parent_ids, without rescanning the conversation
    # for each reply. None indexes all users/turns; "" indexes legacy gaps.
    for index, row in enumerate(turns(parent_ids)):
        scope = (row["host"], row["session_id"], row["thread_id"])
        eid = row["id"]
        actor = row["actor"] or ""
        turn = row["turn_id"] or ""
        if row["event_type"] == "user_message":
            for owner in (actor, None):
                parents[*scope, owner, turn] = parents[*scope, owner, None] = index, eid
            continue
        # Some hosts give every event a new turn ID. Prefer an exact match
        # and otherwise use the nearest compatible user, never a different one.
        for target in (turn, None) if turn else (None,):
            candidates = (
                parents.get((*scope, owner, target), (-1, "")) for owner in ((actor, "") if actor else (None,))
            )
            if parent := max(candidates)[1]:
                if parent in victims:
                    replies[eid] = parent
                break
    # A second sweep must not attach an orphaned reply to an earlier speaker.
    for batch in batched(replies, 512):
        detached = links([pruned_origin_key(eid) for eid in batch])
        for eid in batch:
            if pruned_origin_key(eid) in detached:
                continue
            parent = replies[eid]
            if parent in held:
                exclusions[prompt_exclusion_key(eid)] = WITHDRAWN_REPLY if parent in restricted else "1"
            if parent not in restricted and (eid not in victims or eid in cited):
                keep.setdefault(parent, []).append(eid)
    exclusions.update(_retained_origins(keep, fetch, links))
    return exclusions


class SearchIndexUpgradeRequired(RuntimeError):
    """The stored raw-event index does not have the current text projection."""

    def __init__(self) -> None:
        super().__init__(
            "Raw memory search index needs an upgrade. Run `octop-memory db upgrade-index` "
            "with the store's connection settings during maintenance."
        )


@dataclass(frozen=True)
class CodexReviewEvidence:
    event_id: str
    timestamp: datetime
    session_id: str
    caller: str
    turn_id: str
    model: str | None
    proposals: int

    @property
    def cursor(self) -> str:
        # Both backends return UTC. Fixed-width timestamps and the raw ID also order tied events.
        return f"{self.timestamp.isoformat(timespec='microseconds')}/{self.event_id}"


@runtime_checkable
class CodexReviewBackend(Protocol):
    def latest_codex_review_evidence(self, caller: str | None = None) -> CodexReviewEvidence | None: ...

    def advance_codex_review_cursor(self, cursor: str) -> None: ...


@runtime_checkable
class SearchIndexMaintenance(Protocol):
    """Optional maintenance capability of the built-in relational backends."""

    def raw_search_index_ready(self) -> bool: ...

    def upgrade_search_index(self) -> bool:
        """Upgrade the stored search index, returning whether work was needed."""
        ...


class _Unset:
    """Sentinel type for "argument not provided" in update APIs.

    Used so that ``None`` can be passed explicitly to mean "set this
    field to NULL" (e.g. clearing ``topic``), distinct from "leave this
    field unchanged".
    """

    _instance: _Unset | None = None

    def __new__(cls) -> Self:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance  # type: ignore[return-value]

    def __repr__(self) -> str:
        return "_UNSET"


_UNSET = _Unset()


@runtime_checkable
class RawCaptureBackend(Protocol):
    def claim_capture_keys(
        self, entries: dict[str, str], policy: str | None = None
    ) -> dict[str, tuple[str, str | None]]:
        """Reserve new keys and return the stored raw ID and privacy policy for conflicts."""
        ...

    def capture_history_pages(self, user: str, session: str) -> Iterator[list[RawEvent]]:
        """Stream old raws in stable order inside the receipt transaction."""
        ...


@runtime_checkable
class RecallBatchBackend(OriginReader, Protocol):
    """Optional, namespace-scoped reads for the bounded recall pool."""

    def live_atoms_by_id(self, atom_ids: Sequence[str]) -> dict[str, AtomCard]: ...


@runtime_checkable
class MemoryBackend(Protocol):
    """Abstract interface for memory storage backends.

    Implementations: SqliteMemoryBackend, PostgresMemoryBackend, QdrantMemoryBackend.
    """

    def transaction(self, *, write: bool = False) -> AbstractContextManager[None]:
        """Context manager that wraps multiple writes in a single atomic transaction.

        Pass ``write=True`` when the block reads then writes based on what it
        read (check-then-insert): SQLite then takes the write lock up front so a
        concurrent writer waits instead of failing to upgrade a stale read. It
        only applies to the outermost call, so nested callers must pass it too.
        PostgreSQL ignores it (it serializes with advisory locks instead).

        Usage::

            with memory.backend.transaction():
                backend.save_raw(raw)
                backend.save_candidate(candidate)
                backend.save_atom(atom)
                backend.save_node(leaf)

        All writes inside the block are committed together on exit.
        On exception the entire block is rolled back, leaving no partial rows.
        Implementations must be re-entrant safe (nested calls are no-ops).
        """
        ...

    def save_node(self, node: MemoryNode) -> None:
        """Insert a new node. Re-inserting same id raises an error."""
        ...

    def get_node(self, node_id: str) -> MemoryNode | None:
        """Fetch a node by id, or ``None`` if not found."""
        ...

    def get_node_by_atom_id(self, atom_id: str) -> MemoryNode | None:
        """Fetch the leaf node that references ``atom_id``, or ``None`` if not found.

        Used by ``Memory._link_atom_to_tree`` to avoid a full-tree scan
        when checking for an existing leaf reference.
        """
        ...

    def get_children(self, parent_id: str | None) -> list[MemoryNode]:
        """Return child nodes of ``parent_id`` (``None`` means roots)."""
        ...

    def update_node(
        self,
        node_id: str,
        *,
        content: str | None = None,
        topic: str | _Unset | None = _UNSET,
        metadata: dict[str, Any] | _Unset | None = _UNSET,
    ) -> bool:
        """Update mutable fields. ``parent_id`` / ``level`` are not mutable here."""
        ...

    def delete_node(self, node_id: str, *, cascade: bool = False) -> bool:
        """Delete node. Without ``cascade`` and with children → raises ValueError."""
        ...

    def search_memories(self, query: str, limit: int = 5) -> list[MemoryNode]:
        """Full-text search over memory-tree nodes."""
        ...

    def get_tree(self) -> list[MemoryNode]:
        """Return every node in the memory tree."""
        ...

    # L0 raw events (M1)
    def save_raw(self, event: RawEvent) -> None:
        """Append a raw event. Raw events are immutable / append-only."""
        ...

    def save_raw_batch(self, events: list[RawEvent]) -> None:
        """Append many raw events in a single transaction (1 fsync)."""
        ...

    def get_raw(self, event_id: str) -> RawEvent | None:
        """Return one raw event, or ``None`` if it does not exist."""
        ...

    def list_raw(
        self,
        *,
        host: str | None = None,
        session_id: str | None = None,
        thread_id: str | None = None,
        user: str | None = None,
        event_type: RawEventType | None = None,
        after: datetime | None = None,
        before: datetime | None = None,
        limit: int = 100,
    ) -> list[RawEvent]:
        """List raw events matching the given filters."""
        ...

    def search_raw(self, query: str, *, limit: int = 10) -> list[RawEvent]:
        """Match and rank text with image blocks excluded, returning original records."""
        ...

    def delete_raw_before(self, before: datetime) -> int:
        """GC: delete events older than ``before``. Returns row count."""
        ...

    def get_raw_events_by_ids(self, event_ids: list[str]) -> list[RawEvent]:
        """Fetch multiple raw events by their IDs."""
        ...

    # ------------------------------------------------------------------
    # M2 — Candidates / Atoms / Entities / Aliases / Journal
    # ------------------------------------------------------------------

    # Candidates --------------------------------------------------------

    def find_duplicate_candidate(self, assertion: str, raw_event_ids: list[str], subject_name: str) -> bool:
        """Whether this assertion was already stored for the same events.

        Whether a candidate in any status except ``extractor_failed`` already
        has this assertion + subject and the exact same ``raw_event_ids`` set.

        Guards against re-extracting an old raw event after a restart or a
        concurrent retry, and preserves the existing review decision. Call it
        inside the transaction that inserts, so backends can serialize the
        check-then-insert (PostgreSQL takes an advisory lock here).
        """
        ...

    def codex_fact_targets(self, caller: str) -> list[dict[str, Any]]: ...
    def append_codex_evidence(self, candidate: Candidate, atom: AtomCard | None, event_id: str, quote: str) -> None: ...
    def retire_codex_draft(self, candidate_id: str, successor: str) -> bool: ...

    def save_candidate(self, candidate: Candidate) -> None:
        """Insert a new candidate. Re-inserting same id raises an error."""
        ...

    def get_candidate(self, candidate_id: str) -> Candidate | None:
        """Return one candidate, or ``None`` if it does not exist."""
        ...

    def list_candidates(
        self,
        *,
        status: CandidateStatus | None = None,
        session_id: str | None = None,
        target_entity_id: str | None = None,
        after: datetime | None = None,
        before: datetime | None = None,
        limit: int = 100,
    ) -> list[Candidate]:
        """List candidates matching the given filters."""
        ...

    def update_candidate_status(
        self,
        candidate_id: str,
        *,
        status: CandidateStatus,
        decided_by: str | None = None,
        decided_at: datetime | None = None,
        target_entity_id: str | _Unset | None = _UNSET,
        promotion_reason: str | None = None,
    ) -> bool:
        """Update candidate decision-state fields. Other fields stay frozen."""
        ...

    def search_candidates(
        self,
        query: str,
        *,
        limit: int = 10,
    ) -> list[Candidate]:
        """FTS over title + assertion + verbatim_quote."""
        ...

    # Atoms -------------------------------------------------------------

    def legacy_topic_anchors(self, entity_ids: Sequence[str]) -> set[str]: ...

    def match_topic_ids(self, ids: Sequence[str]) -> dict[str, str]: ...

    def atom_topic_names(self, *, atom_ids: Sequence[str] | None = None) -> dict[str, list[str]]: ...

    def list_topics(self, *, limit: int = 100) -> list[Topic]: ...

    def topics_for_atom(self, atom_id: str) -> list[Topic]: ...

    def atoms_for_topic(self, name: str, *, limit: int = 100) -> list[AtomCard]: ...

    def set_atom_topics(self, atom_id: str, names: Sequence[str]) -> None: ...

    def save_atom(self, atom: AtomCard) -> None:
        """Insert a new atom. Re-inserting same id raises an error."""
        ...

    def get_atom(self, atom_id: str) -> AtomCard | None:
        """Return one atom, or ``None`` if it does not exist."""
        ...

    def list_atoms(
        self,
        *,
        entity_id: str | None = None,
        importance: ImportanceLevel | None = None,
        include_deprecated: bool = False,
        limit: int = 100,
    ) -> list[AtomCard]:
        """List atoms matching the given filters."""
        ...

    def supersede_atom(
        self,
        old_atom_id: str,
        *,
        new_atom_id: str,
        deprecated_at: datetime,
    ) -> bool:
        """Supersede an active atom, returning false when it is missing or already inactive."""
        ...

    def deprecate_atom(self, atom_id: str, *, deprecated_at: datetime) -> bool:
        """Mark an atom inactive without creating a replacement."""
        ...

    def migrate_atoms_to_entity(
        self,
        source_entity_id: str,
        target_entity_id: str,
    ) -> int:
        """Move non-deprecated atoms from one entity to another.

        Bulk-update the entity_id of every non-deprecated atom under
        ``source_entity_id`` to ``target_entity_id``, in a single database
        transaction.

        Any atom that ends up with a duplicate assertion signature under
        the target entity after the migration is marked deprecated
        (``superseded_by`` points at the keeper under the target entity).

        Returns the number of atoms actually migrated (entity_id updated).
        """
        ...

    def find_atom_by_signature(self, signature: str) -> AtomCard | None:
        """Look up an atom by its assertion signature hash."""
        ...

    def search_atoms(
        self,
        query: str,
        *,
        include_deprecated: bool = False,
        limit: int = 10,
    ) -> list[AtomCard]:
        """FTS over assertion + verbatim_quote + search_terms."""
        ...

    def search_atom_terms(
        self,
        terms: Sequence[str],
        *,
        entity_ids: Sequence[str] = (),
        topic_ids: Sequence[str] = (),
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int = 20,
    ) -> list[AtomCard]: ...

    def search_atoms_by_time_range(
        self,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        entity_id: str | None = None,
        include_deprecated: bool = False,
        limit: int = 50,
    ) -> list[AtomCard]:
        """Time-bounded atom lookup ordered by ``occurred_at DESC``.

        Used by the recall router for time-anchored queries
        ("yesterday", "上次", "上周")  — the parser converts the
        time hint into a ``[start, end]`` window and asks for the
        most recent atoms inside it. ``entity_id`` further narrows
        when an entity hint coexists ("那个项目上周").
        """
        ...

    # Thread Active-Entity Stack (M4) -----------------------------------

    def upsert_active_entity(self, record: ActiveEntity) -> None:
        """Insert or refresh ``last_seen_at`` for ``(thread_id, entity_id)``.

        D41b-B: persisted to SQLite / Postgres so co-reference still
        resolves after a host restart. Idempotent — re-seeing the
        same entity bumps the timestamp instead of duplicating rows.
        """
        ...

    def list_active_entities(
        self,
        thread_id: str,
        *,
        limit: int = 5,
    ) -> list[ActiveEntity]:
        """Return entities active in ``thread_id``, newest first.

        The recall router pulls the head of this list to resolve
        co-references like "那个项目"; the rest is for debugging via
        ``octop-memory thread show <thread_id>``.
        """
        ...

    def evict_active_entities(
        self,
        thread_id: str,
        *,
        keep: int = 5,
    ) -> int:
        """Trim a thread's stack to the most recent ``keep`` entries.

        Called from :class:`Memory.upsert_active_entity` after every
        insert so the table doesn't grow unbounded for long-lived
        threads. Returns the number of rows removed.
        """
        ...

    # Entities ----------------------------------------------------------

    def save_entity(self, entity: Entity) -> None:
        """Insert a new entity. Re-inserting same id raises an error."""
        ...

    def get_entity(self, entity_id: str) -> Entity | None:
        """Return one entity, or ``None`` if it does not exist."""
        ...

    def find_entity_by_name(
        self,
        canonical_name: str,
        *,
        entity_type: EntityType | None = None,
    ) -> Entity | None:
        """Return the entity with this canonical name, if any."""
        ...

    def list_entities(
        self,
        *,
        entity_type: EntityType | None = None,
        limit: int = 100,
    ) -> list[Entity]:
        """List entities, optionally filtered by type."""
        ...

    def bump_entity_atom_count(
        self,
        entity_id: str,
        *,
        delta: int,
        last_promoted_at: datetime | None = None,
    ) -> bool:
        """Increment / decrement ``atom_count`` (used by promotion worker)."""
        ...

    def update_entity_canonical_name(self, entity_id: str, canonical_name: str) -> bool:
        """Update the canonical_name of an existing entity.

        Used by the User singleton upgrade path when the user reveals their
        real name after the entity was initially created with a generic
        placeholder (e.g. 'User'). Returns True if a row was updated.
        """
        ...

    # Entity Pages (M3) -------------------------------------------------

    def upsert_entity_page(self, page: EntityPage) -> None:
        """Insert or replace the EntityPage row keyed by ``entity_id``.

        Page rows are NOT append-only: every successful regen / user edit
        rewrites the row in place. The journal captures the full history.
        """
        ...

    def get_entity_page(self, entity_id: str) -> EntityPage | None:
        """Fetch the page attached to ``entity_id``, or ``None`` if absent."""
        ...

    def count_stats(self) -> dict[str, int]:
        """Cheap row counts for status surfaces.

        Returns ``{"raw_events", "atoms", "entities", "dirty_pages"}``
        computed via ``COUNT(*)`` — never by materializing rows.
        """
        ...

    def list_dirty_entity_pages(self, *, limit: int = 50) -> list[EntityPage]:
        """List pages with ``dirty=True`` ordered by oldest ``updated_at`` first.

        Used by the async cron worker (``memory page regen --dirty``);
        ``last_regen_at IS NULL`` rows always sort first so brand-new
        entities are picked up before stale ones.
        """
        ...

    def mark_entity_page_dirty(self, entity_id: str, *, when: datetime) -> None:
        """Set ``dirty=True`` on the page for ``entity_id``.

        If no page row exists yet (first promotion against this entity),
        a stub row is inserted with empty ``summary_markdown`` /
        ``headline`` so the cron worker has something to materialize.
        Repeated invalidation advances ``mutation_version`` even when
        already dirty, so an in-flight generation cannot clear new work.
        """
        ...

    def apply_entity_page_regen(
        self,
        entity_id: str,
        *,
        summary_markdown: str,
        headline: str,
        topics: list[str],
        when: datetime,
        expected_mutation_version: int | None = None,
    ) -> bool:
        """Store a successful entity-page regeneration.

        Apply a successful regen: replace summary fields, clear dirty,
        bump ``summary_version``, reset ``regen_attempt_count``.

        Returns ``True`` if the row existed and was updated. When supplied,
        ``expected_mutation_version`` must match in the same UPDATE;
        otherwise no fields change and ``False`` is returned.
        """
        ...

    def record_entity_page_regen_failure(
        self,
        entity_id: str,
        *,
        when: datetime,
        expected_mutation_version: int | None = None,
    ) -> bool:
        """Record a failed entity-page regeneration.

        Record an LLM regen failure: keep ``dirty=True``, increment
        ``regen_attempt_count``, leave ``summary_markdown`` /
        ``headline`` untouched (D35-A — keep old version on failure).

        Returns ``True`` if the row existed and its optional expected
        mutation version matched. A stale attempt leaves the page untouched.
        Failure bookkeeping does not advance ``mutation_version``; a
        valid generation based on unchanged inputs can still commit.
        """
        ...

    def apply_entity_page_user_edit(
        self,
        entity_id: str,
        *,
        summary_markdown: str,
        when: datetime,
    ) -> bool:
        """Apply a user edit to ``summary_markdown``.

        Bumps ``summary_version`` and updates ``last_user_edit_at``;
        does NOT mark the row dirty (the user's edit is the latest
        truth — only future promotions re-dirty the page).

        Returns ``True`` if the row existed and was updated.
        """
        ...

    # Aliases -----------------------------------------------------------

    def save_alias(self, alias: Alias) -> None:
        """Insert a new alias mapping. Duplicate (alias, entity_id) is a no-op."""
        ...

    def scan_live_atoms(self, after_id: str, *, limit: int) -> list[AtomCard]: ...

    def similar_name_candidates(self, entity: Entity, prefix: str, *, limit: int) -> list[Entity]: ...

    def match_entity_names(self, names: Sequence[str]) -> dict[str, list[Entity]]: ...

    def find_entity_by_alias(self, alias: str) -> Entity | None:
        """Look up the entity that the given alias resolves to."""
        ...

    def list_aliases(
        self,
        *,
        entity_id: str | None = None,
        limit: int = 100,
    ) -> list[Alias]:
        """List alias rows, optionally for one entity."""
        ...

    # Journal -----------------------------------------------------------

    def append_journal(self, entry: JournalEntry) -> None:
        """Append a journal entry. Decision rows stay; pipeline rows expire (ADR-028)."""
        ...

    def list_journal(
        self,
        *,
        action: JournalAction | None = None,
        target_entity_id: str | None = None,
        target_atom_id: str | None = None,
        target_candidate_id: str | None = None,
        after: datetime | None = None,
        before: datetime | None = None,
        limit: int = 100,
    ) -> list[JournalEntry]:
        """List journal rows matching the given filters."""
        ...

    def delete_journal(
        self,
        *,
        actions: Sequence[str],
        before: datetime,
        limit: int,
        dry_run: bool = False,
    ) -> int:
        """Delete up to ``limit`` rows with ``action IN actions`` and ``timestamp < before``.

        ``dry_run`` counts without deleting. Returns the row count.
        """
        ...

    def delete_rejected_candidates(
        self,
        *,
        before: datetime,
        limit: int,
        dry_run: bool = False,
    ) -> int:
        """Delete up to ``limit`` rejected candidates with ``decided_at < before``.

        ``dry_run`` counts without deleting. Returns the row count.
        """
        ...

    def delete_deprecated_atoms(
        self,
        *,
        before: datetime,
        limit: int,
        dry_run: bool = False,
    ) -> int:
        """Delete up to ``limit`` deprecated atoms with ``deprecated_at < before``.

        ``dry_run`` counts without deleting. Returns the row count.
        """
        ...

    def delete_orphan_raw_events(
        self,
        *,
        before: datetime,
        limit: int,
        dry_run: bool = False,
    ) -> int:
        """Delete up to ``limit`` unreferenced raw events with ``timestamp < before``.

        Excludes raw events referenced by any atom, candidate or episode in the same
        namespace. Must not hydrate ``content`` / ``payload`` blobs.
        ``dry_run`` counts without deleting. Returns the row count.
        """
        ...

    def get_meta(self, key: str) -> str | None:
        """Return a namespace-scoped meta value, or ``None`` if missing."""
        ...

    def set_meta(self, key: str, value: str) -> None:
        """Upsert a namespace-scoped meta value."""
        ...

    # Episodes (M5 — L2.5 diary layer) ----------------------------------

    def save_episode(self, episode: Episode) -> None:
        """Insert a new Episode. Strict insert; duplicate id raises."""
        ...

    def get_episode(self, episode_id: str) -> Episode | None:
        """Return one episode, or ``None`` if it does not exist."""
        ...

    def list_episodes(
        self,
        *,
        session_id: str | None = None,
        emotion: str | None = None,
        after: datetime | None = None,
        before: datetime | None = None,
        limit: int = 100,
    ) -> list[Episode]:
        """List episodes matching the given filters."""
        ...

    def search_episodes(self, query: str, *, limit: int = 10) -> list[Episode]:
        """FTS over summary + verbatim_quote + people + topics."""
        ...

    def list_episodes_in_range(
        self,
        *,
        start: datetime,
        end: datetime,
        limit: int = 500,
    ) -> list[Episode]:
        """List episodes whose ``occurred_at`` falls in ``[start, end)``.

        Used by the digest aggregator. Ordered ASC.
        """
        ...

    # Digests (M5 — weekly/monthly aggregates over episodes) -----------

    def upsert_digest(self, digest: DigestRecord) -> None:
        """Insert or replace a digest row keyed by ``(period_kind, period_key)``."""
        ...

    def get_digest(self, period_kind: DigestPeriod, period_key: str) -> DigestRecord | None:
        """Return one digest row, or ``None`` if it does not exist."""
        ...

    def list_digests(
        self,
        *,
        period_kind: DigestPeriod | None = None,
        limit: int = 50,
    ) -> list[DigestRecord]:
        """List digest rows, optionally for one period kind."""
        ...


__all__ = ["_UNSET", "MemoryBackend", "_Unset"]
