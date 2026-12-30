"""Memory — the unified interface for the memory system."""

from __future__ import annotations

import asyncio
import builtins
import json
import logging
import os
import threading
import uuid
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from contextlib import ExitStack, asynccontextmanager, contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

from octop_memory.domain import codex_review, proposals
from octop_memory.domain.alias import normalize_alias
from octop_memory.domain.capture import protect_delivery, receipt_key, stored_event_key, verify_capture_revision
from octop_memory.domain.disclosure import OMITTED
from octop_memory.domain.evidence import EVIDENCE_REVIEW_PREFIX, evidence_risk
from octop_memory.domain.identity import UNASSIGNED_ENTITY_ID, legacy_type
from octop_memory.domain.retention import (
    citation_controls,
    eligible_origins,
    fact_history,
    stopped_content,
    withdrawal_target,
)
from octop_memory.domain.topics import normalize_topics
from octop_memory.storage.backends import (
    _UNSET,
    CodexReviewBackend,
    MemoryBackend,
    RawCaptureBackend,
    RecallBatchBackend,
    SearchIndexMaintenance,
    _Unset,
)
from octop_memory.storage.checkpoint_activity import ActivityScope, current_scope
from octop_memory.storage.driver_errors import DRIVER_ERRORS, vector_errors
from octop_memory.storage.vector.managed import ManagedEmbedding, revision
from octop_memory.types import (
    ActiveEntity,
    Alias,
    AtomCard,
    Candidate,
    CandidateStatus,
    CandidateType,
    CodexFact,
    ConfidenceLevel,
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
    ThreadState,
    ThreadSummary,
    Topic,
)

if TYPE_CHECKING:
    from octop_memory.pipeline.promotion import PromotionResult
    from octop_memory.storage.backends.postgres import PostgresMemoryBackend
    from octop_memory.storage.vector import EmbeddingProvider, VectorIndex

logger = logging.getLogger("octop_memory")

MemoryLevel = Literal["root", "branch", "leaf"]
_VALID_LEVELS: frozenset[str] = frozenset({"root", "branch", "leaf"})
_ENTITY_TYPES: frozenset[str] = frozenset({"User", "Person", "Project", "Decision", "Task", "Fact"})
_ATOM_KINDS: frozenset[str] = frozenset({"Fact", "Decision", "Task", "Preference", "ConflictCandidate"})
_MANUAL_ATOM_KINDS = _ATOM_KINDS - {"ConflictCandidate"}
_LEVELS: frozenset[str] = frozenset({"low", "medium", "high"})

# ---------------------------------------------------------------------------
# Dynamic base class: inherit from BaseCheckpointSaver when langgraph available
# ---------------------------------------------------------------------------

try:
    from langgraph.checkpoint.base import BaseCheckpointSaver

    _LANGGRAPH_AVAILABLE = True
    _CheckpointerBase: type = BaseCheckpointSaver
except ImportError:  # pragma: no cover
    _LANGGRAPH_AVAILABLE = False
    _CheckpointerBase = object


async def _run_checkpoint_io[T](operation: Callable[..., T], /, *args: Any, _activity: Any = None, **kwargs: Any) -> T:
    """Settle even a queued saver worker before a cancelled host releases its guard."""
    if _activity is not None and not _activity.accepting:
        raise RuntimeError("checkpoint activity scope has ended")

    async def run() -> T:
        if _activity is None:
            return await asyncio.to_thread(operation, *args, **kwargs)
        with _activity.accepted_io():
            return await asyncio.to_thread(operation, *args, **kwargs)

    worker = asyncio.create_task(run())
    if _activity is not None:
        _activity.pending.add(worker)
        worker.add_done_callback(_activity.pending.discard)
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        while not worker.done():
            try:
                await asyncio.shield(worker)
            except asyncio.CancelledError:
                continue
        worker.result()
        raise


async def _drain_checkpoint_activity(scope: Any) -> bool:
    """Close new admission and settle only this invocation's accepted saver I/O."""
    scope.accepting = False
    cancelled = False
    while scope.pending:
        # A worker may be done before its discard callback gets a loop turn.
        # gather(done_tasks) can also finish immediately: remove them here so
        # the drain cannot spin forever and starve the callbacks it awaits.
        finished = {worker for worker in scope.pending if worker.done()}
        for worker in finished:
            if not worker.cancelled():
                worker.exception()
        scope.pending.difference_update(finished)
        if not scope.pending:
            break
        batch = asyncio.gather(*tuple(scope.pending), return_exceptions=True)
        while not batch.done():
            try:
                await asyncio.shield(batch)
            except asyncio.CancelledError:
                cancelled = True
        batch.result()
    return cancelled


class Memory(_CheckpointerBase):  # type: ignore[misc]
    """High-level memory interface.

    Wraps a ``MemoryBackend`` and provides the developer-facing API for
    storing/recalling memories.

    When ``langgraph`` is installed, Memory also acts as a
    ``BaseCheckpointSaver``, delegating checkpointer operations to
    an internal saver backed by the same database.

    Args:
        namespace: Isolation namespace (typically agent name).
        backend: Either a backend type string (``"sqlite"`` / ``"postgres"``)
            that will be resolved via factory, or a pre-built
            ``MemoryBackend`` instance for direct injection.
        backend_config: Backend-specific configuration dict. Only used when
            ``backend`` is a string. Ignored when ``backend`` is an instance.
    """

    def __init__(
        self,
        namespace: str,
        backend: str | MemoryBackend = "sqlite",
        backend_config: dict[str, Any] | None = None,
        *,
        vector_index: VectorIndex | None = None,
        embedding_provider: EmbeddingProvider | None = None,
        embedding_config: dict[str, Any] | None = None,
    ) -> None:
        if _LANGGRAPH_AVAILABLE:
            super().__init__()

        settings = embedding_config if embedding_config is not None else {}
        if not isinstance(settings, dict) or not isinstance(settings.get("enabled", False), bool):
            raise ValueError("embedding config must be an object with a boolean enabled field")
        enabled = settings.get("enabled", False)
        if enabled and (vector_index is not None or embedding_provider is not None):
            raise ValueError("supply either embedding_config or injected vector components")
        self._namespace = namespace
        if isinstance(backend, str):
            self._backend = _resolve_memory_backend(backend, namespace, backend_config or {})
        else:
            self._backend = backend

        # Until the checkpointer is ready the caller has no Memory to close.
        # Roll back only resources acquired by this constructor.
        with ExitStack() as opening:
            if isinstance(backend, str):
                close = getattr(self._backend, "close", None)
                if close is not None:
                    opening.callback(close)
            self.managed_embedding = ManagedEmbedding.open(self._backend, settings) if enabled else None
            if self.managed_embedding:
                opening.callback(self.managed_embedding.index.close)
                vector_index = self.managed_embedding.index
                embedding_provider = self.managed_embedding.provider
            self._vector_index = vector_index
            self._embedding_provider = embedding_provider

            self._checkpointer_pool: Any | None = None
            # Postgres savers are built on first use. Prevent double opens.
            self._checkpointer_lock = threading.Lock()
            self._checkpointer = self._create_checkpointer()
            opening.pop_all()

    def close(self) -> None:
        """Release the configured projection, checkpoint handles and business backend."""
        try:
            if self.managed_embedding is not None:
                self.managed_embedding.index.close()
        finally:
            try:
                if self._checkpointer_pool is not None:
                    self._checkpointer_pool.close()
                elif self._checkpointer is not None:
                    self._checkpointer.conn.close()
            finally:
                close = getattr(self._backend, "close", None)
                if close is not None:
                    close()

    @property
    def backend(self) -> MemoryBackend:
        """The underlying storage backend."""
        return self._backend

    @property
    def namespace(self) -> str:
        """The isolation namespace."""
        return self._namespace

    # ------------------------------------------------------------------
    # Memory management
    # ------------------------------------------------------------------

    def store(
        self,
        content: str,
        *,
        topic: str | None = None,
        kind: CandidateType = "Fact",
        level: MemoryLevel = "leaf",
        parent_id: str | None = None,
        conversation_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> MemoryNode:
        """Create an organizational node or a canonical memory fact.

        ``root`` and ``branch`` create directory nodes. ``leaf`` takes the
        manual-write path ``RawEvent → Candidate → AtomCard`` and creates a
        tree leaf that references the atom. The leaf's displayed ``content``
        is projected from ``AtomCard.assertion``; it is not stored twice.

        Validation:
        - ``level`` must be one of ``root`` / ``branch`` / ``leaf``.
        - ``root`` nodes MUST NOT have a ``parent_id``.
        - ``branch`` / ``leaf`` nodes with ``parent_id`` require the
          parent to exist.
        - A node cannot be its own parent (self-loop).
        - **leaf nodes cannot have children.** Trying to create
          ``branch`` / ``leaf`` under a ``leaf`` parent raises
          ``ValueError``. Promote the parent to ``branch`` first via a
          dedicated API (not via ``update``, which is intentionally
          immutable for ``level``).

        ``kind`` classifies leaf content as Fact, Preference, Decision or Task;
        it is independent of topic/entity type and never invokes a model.
        Omitted kinds retain the legacy Fact default. Organizational nodes
        accept only the default; ConflictCandidate requires review instead of
        direct manual promotion. ``metadata`` is organizational only.
        """
        if kind not in _MANUAL_ATOM_KINDS:
            raise ValueError(f"kind must be one of {sorted(_MANUAL_ATOM_KINDS)}")
        if level not in _VALID_LEVELS:
            raise ValueError(f"Invalid level {level!r}; must be one of {sorted(_VALID_LEVELS)}")
        if level != "leaf" and kind != "Fact":
            raise ValueError("kind only classifies leaf memories")

        if level == "root":
            if parent_id is not None:
                raise ValueError("root nodes must not have a parent_id")
        elif parent_id is not None:
            parent = self._backend.get_node(parent_id)
            if parent is None:
                raise ValueError(f"parent_id {parent_id!r} does not exist")
            if parent.level == "leaf":
                raise ValueError(
                    f"cannot attach {level!r} under leaf parent {parent_id!r}; leaf nodes cannot have children"
                )

        if level == "leaf":
            return self._store_manual_atom(
                content,
                topic=topic,
                kind=kind,
                parent_id=parent_id,
                conversation_id=conversation_id,
                metadata=metadata,
            )

        now = datetime.now(UTC)
        node = MemoryNode(
            id=str(uuid.uuid4()),
            parent_id=parent_id,
            level=level,
            content=content,
            topic=topic,
            conversation_id=conversation_id,
            created_at=now,
            updated_at=now,
            metadata=dict(metadata) if metadata else {},
        )
        # Self-parent is structurally impossible since id is freshly
        # generated, but we keep the check here as a property guard
        # against future API shifts (e.g. caller-supplied id).
        if node.parent_id == node.id:
            raise ValueError("a node cannot be its own parent")
        self._backend.save_node(node)
        return node

    def get(self, node_id: str) -> MemoryNode | None:
        """Fetch a memory node by id, or ``None`` if not found."""
        return self._backend.get_node(node_id)

    def update(
        self,
        node_id: str,
        *,
        content: str | None = None,
        topic: str | _Unset | None = _UNSET,
        metadata: dict[str, Any] | _Unset | None = _UNSET,
    ) -> bool:
        """Update organizational fields on an existing node.

        - ``parent_id`` and ``level`` are intentionally **not** mutable
          here. Re-parenting belongs in a future ``move()`` API where
          cycle detection is centralized.
        - ``metadata`` semantics is **replace** (whole-dict overwrite),
          not patch-merge.

        Returns ``True`` if the node existed and was updated.
        """
        node = self._backend.get_node(node_id)
        if node is None:
            return False
        if node.level == "leaf" and content is not None:
            raise ValueError("leaf content is owned by AtomCard; create a replacement atom instead")
        with self._backend.transaction():
            if node.atom_id and not isinstance(topic, _Unset):
                # Legacy callers can edit the primary label without losing other labels.
                labels = [label.name for label in self.topics_for_atom(node.atom_id)][1:]
                if topic:
                    labels.insert(0, topic)
                labels = normalize_topics(labels)
                self._backend.set_atom_topics(node.atom_id, labels)
                topic = labels[0] if labels else None
            return self._backend.update_node(node_id, content=content, topic=topic, metadata=metadata)

    def delete(self, node_id: str, *, cascade: bool = False) -> bool:
        """Delete a memory node.

        Without ``cascade`` and with children → raises ``ValueError``.
        With ``cascade=True`` deletes the entire subtree.
        """
        node = self._backend.get_node(node_id)
        if node is None:
            return False

        descendants = self._subtree_nodes(node_id) if cascade else [node]
        if not cascade and self._backend.get_children(node_id):
            return self._backend.delete_node(node_id, cascade=False)

        deleted = self._backend.delete_node(node_id, cascade=cascade)
        if not deleted:
            return False

        now = datetime.now(UTC)
        for descendant in descendants:
            if descendant.atom_id is None:
                continue
            atom = self._backend.get_atom(descendant.atom_id)
            if atom is None:
                continue
            self._backend.deprecate_atom(atom.id, deprecated_at=now)
            self._drop_atom_vector(atom.id)
            self._backend.bump_entity_atom_count(atom.entity_id, delta=-1)
            self._backend.mark_entity_page_dirty(atom.entity_id, when=now)
            self._backend.append_journal(
                JournalEntry(
                    id=str(uuid.uuid4()),
                    timestamp=now,
                    action="delete",
                    actor="user",
                    target_entity_id=atom.entity_id,
                    target_atom_id=atom.id,
                    target_candidate_id=atom.candidate_id,
                    before={"assertion": atom.assertion},
                    note="Deleted through Memory.delete(); atom deprecated and tree reference removed.",
                )
            )
        return True

    def recall(self, query: str, *, limit: int = 5) -> list[MemoryNode]:
        """Recall eligible canonical atoms projected as their tree leaves."""
        if withdrawal_target(query):
            return []
        nodes = self._backend.search_memories(query, limit=limit)
        live = self.live_atoms_by_id([n.atom_id for n in nodes if n.atom_id])
        allowed = eligible_origins(self._backend, list(live.values()))
        return [n for n in nodes if n.atom_id and n.atom_id in allowed and n.content == live[n.atom_id].assertion]

    # ------------------------------------------------------------------
    # L0 Raw events (M1)
    # ------------------------------------------------------------------

    def add_raw(
        self,
        content: str,
        *,
        event_type: RawEventType,
        host: str = "manual",
        session_id: str | None = None,
        thread_id: str | None = None,
        user: str | None = None,
        timestamp: datetime | None = None,
        payload: dict[str, Any] | None = None,
    ) -> RawEvent:
        """Append a raw event to L0.

        ``host`` defaults to ``"manual"`` so calling ``add_raw(...)``
        from CLI / tests doesn't need to invent a host name. Real
        adapters supply the actual host (``"openclaw"`` / ``"hermes"``).

        ``timestamp`` defaults to ``now(UTC)`` if not provided. Adapters
        with their own clock should pass the host-supplied time.

        Raw events are immutable once written; corrections must append
        new events rather than mutate old ones.
        """
        event = RawEvent(
            id=str(uuid.uuid4()),
            host=host,
            session_id=session_id,
            thread_id=thread_id,
            user=user,
            timestamp=timestamp or datetime.now(UTC),
            event_type=event_type,
            content=content,
            payload=dict(payload) if payload else {},
        )
        self._backend.save_raw(event)
        return event

    def add_raw_batch(self, events: list[RawEvent]) -> None:
        """Append many raw events in a single transaction (1 fsync).

        Use this for high-throughput mirror writes where ``save_raw``
        per event would cause an fsync storm. Caller is responsible for
        constructing fully-populated ``RawEvent`` objects.
        """
        self._backend.save_raw_batch(events)

    def capture_raw_batch(
        self,
        caller: str,
        session: str,
        events: list[RawEvent],
        source_keys: list[str],
        *,
        policy: str = "",
        reply_fields: dict[str, str] | None = None,
    ) -> tuple[int, list[RawEvent]]:
        """Persist one MCP batch and return evidence in delivery order, including retries."""
        backend = self._backend
        if not isinstance(backend, RawCaptureBackend):
            raise NotImplementedError("Backend does not support durable capture receipts")
        if len(events) > 200 or any(e.user != caller or e.session_id != session for e in events):
            raise ValueError("Capture batch must be scoped to one caller/session and at most 200 events")
        keyed: dict[str, RawEvent] = {}
        for key, event in zip(source_keys, events, strict=True):
            previous = keyed.setdefault(receipt_key(caller, session, key), event)
            verify_capture_revision(previous, event)
        marker = receipt_key(caller, session)
        with backend.transaction():
            # The marker and backfill commit together. The first operation takes
            # the writer lock on SQLite before any reads; PostgreSQL contenders
            # wait on the unique key if another process is still bootstrapping.
            if not backend.claim_capture_keys({marker: ""}):
                for page in backend.capture_history_pages(caller, session):
                    legacy: dict[str, str] = {}
                    for row in page:
                        legacy.setdefault(receipt_key(caller, session, stored_event_key(row)), row.id)
                    backend.claim_capture_keys(legacy)

            existing = backend.claim_capture_keys({key: e.id for key, e in keyed.items()}, policy)
            fresh = [e for key, e in keyed.items() if key not in existing]
            # A receipt outlives a pruned raw. A late retry cannot resurrect
            # deleted content or return an evidence ID that no longer resolves.
            saved = {e.id: e for e in backend.get_raw_events_by_ids([raw_id for raw_id, _ in existing.values()])}
            evidence = []
            for key, event in keyed.items():
                if key not in existing:
                    evidence.append(event)
                    continue
                raw_id, prior_policy = existing[key]
                if prior := saved.get(raw_id):
                    projected = event
                    if prior.payload.get(OMITTED) and prior.content and prior.content != event.content:
                        # Compare the retained fragment under the original
                        # delivery time, even if a later event resumed use.
                        original = replace(event, timestamp=prior.timestamp)
                        projected = replace(event, content=stopped_content(original, None, self.get_meta))
                    verify_capture_revision(prior, projected, compare_content=prior_policy == policy)
                    evidence.append(prior)
            if fresh:
                protect_delivery(
                    evidence, reply_fields or {}, self.get_meta, self.set_meta, fresh={e.id for e in fresh}
                )
            backend.save_raw_batch(fresh)
            return len(fresh), evidence

    def _advance_restrictions(self, updates: list[tuple[str, str]]) -> None:
        """Monotonic cutoffs in the surrounding writer transaction."""
        advance = getattr(self._backend, "advance_restrictions", None)
        if advance is not None:
            advance(sorted(updates))
            return
        for key, value in updates:
            if value > (self.get_meta(key) or ""):
                self.set_meta(key, value)

    def get_raw(self, event_id: str) -> RawEvent | None:
        """Fetch a raw event by id, or ``None`` if not found."""
        return self._backend.get_raw(event_id)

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
        """List raw events with optional filters, ordered by timestamp DESC."""
        return self._backend.list_raw(
            host=host,
            session_id=session_id,
            thread_id=thread_id,
            user=user,
            event_type=event_type,
            after=after,
            before=before,
            limit=limit,
        )

    def raw_search_index_ready(self) -> bool:
        """Custom backends without versioned indexes manage their own search."""
        return not isinstance(self._backend, SearchIndexMaintenance) or self._backend.raw_search_index_ready()

    def upgrade_search_index(self) -> bool:
        """Run the built-in backend's offline search index upgrade."""
        if not isinstance(self._backend, SearchIndexMaintenance):
            raise NotImplementedError("This backend does not provide a search index upgrade")
        return self._backend.upgrade_search_index()

    def search_raw(self, query: str, *, limit: int = 10) -> list[RawEvent]:
        """Search the text of raw events and return the original records."""
        return self._backend.search_raw(query, limit=limit)

    def get_raw_events_by_ids(self, event_ids: list[str]) -> list[RawEvent]:
        """Batch-fetch raw events by a list of ids, returning the matching RawEvent list."""
        return self._backend.get_raw_events_by_ids(event_ids)

    # ------------------------------------------------------------------
    # M2 — Candidates (L1)
    # ------------------------------------------------------------------

    def add_candidate(self, candidate: Candidate) -> None:
        """Persist a candidate. Strict insert; duplicate id raises."""
        self._backend.save_candidate(candidate)

    def add_candidates(self, candidates: list[Candidate]) -> list[Candidate]:
        """Persist many candidates (one transaction per row in current backends).

        Skips candidates whose ``assertion``, ``subject_name`` and
        ``raw_event_ids`` match an existing one in any status, so a replay or a
        concurrent retry neither duplicates candidates nor reopens a decided
        review. The check and insert share one transaction so they are atomic.

        Returns the candidates actually stored; callers must promote only these.
        """
        stored_ids: set[int] = set()
        # PostgreSQL takes one advisory lock per (subject, assertion) and holds it
        # to commit; a fixed order stops A/B and B/A batches from deadlocking.
        ordered = sorted(candidates, key=lambda c: (c.subject_name, c.assertion))
        with self._backend.transaction(write=True):
            for c in ordered:
                if self._backend.find_duplicate_candidate(c.assertion, c.raw_event_ids, c.subject_name):
                    continue
                self._backend.save_candidate(c)
                stored_ids.add(id(c))
        # Input order is kept for promotion, which may depend on it.
        return [c for c in candidates if id(c) in stored_ids]

    def get_candidate(self, candidate_id: str) -> Candidate | None:
        return self._backend.get_candidate(candidate_id)

    @contextmanager
    def _review_writer(self, caller: str | None) -> Iterator[None]:
        """Serialize Codex proposals, expiry and approval for the same caller."""
        with self._backend.transaction():
            if caller:
                # Take the writer lock before reading any mutable proposal or target.
                self.set_meta("codex.writer." + caller, "1")
            yield

    def _checked_proposals(self, candidates: list[Candidate], *, replay: RawEvent | None = None) -> list[Candidate]:
        """A retry may reference other turns whose evidence has since been withdrawn."""
        refs = list(dict.fromkeys(ref for c in candidates for ref in (*c.raw_event_ids, c.quote_event_id)))
        origins, withdrawn = citation_controls(self._backend, refs)
        visible = [
            c
            for c in candidates
            if codex_review.permitted_proposal(
                c.quote_event_id, c.verbatim_quote, c.assertion, c.raw_event_ids, origins, withdrawn, c.payload
            )
        ]
        # Old receipts may contain an independently authorized sibling. New
        # batches must still fail atomically if a citation has become invalid.
        if len(visible) != len(candidates) and not (replay and visible):
            raise ValueError("user evidence is unavailable")
        if replay:
            # A repeat can legitimately point to a candidate from an older
            # turn, but must have appended evidence from this caller's turn.
            others = [c for c in visible if replay.id not in c.raw_event_ids]
            if others:
                ids = list(dict.fromkeys(ref for c in others for ref in c.raw_event_ids))
                linked = {e.id for e in self.get_raw_events_by_ids(ids) if codex_review.same_review_turn(e, replay)}
                if any(linked.isdisjoint(c.raw_event_ids) for c in others):
                    raise ValueError("user evidence is unavailable")
        return visible

    def propose_quote(
        self,
        event_id: str,
        quote: str,
        *,
        caller: str,
        kind: Literal["Preference", "Decision", "Fact"],
        review_model: str | None = None,
    ) -> Candidate:
        """Queue an exact excerpt from the caller's stored user message for review."""
        fact = CodexFact(event_id, kind, quote.strip(), quote.strip())
        with self._review_writer(caller):
            event = self._proposal_evidence(fact, caller)
            candidate_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"octop:proposal:{event.id}:{fact.quote}"))
            if existing := self.get_candidate(candidate_id):
                if existing.quote_event_id != event.id or existing.verbatim_quote != fact.quote:
                    raise ValueError("user evidence is unavailable")
                return self._checked_proposals([existing])[0]
            proposal = self._quote_candidate(fact, event, candidate_id, "host-quote/v1", review_model)
            self.add_candidate(proposal)
            return proposal

    def _proposal_evidence(self, fact: CodexFact, caller: str) -> RawEvent:
        event = self.get_raw(fact.event_id)
        if (
            not caller
            or event is None
            or event.user != caller
            or event.event_type != "user_message"
            or not (eligible := fact_history(self._backend, [event]))
        ):
            raise ValueError("user evidence is unavailable")
        if eligible[0].content != event.content:
            origins, withdrawn = citation_controls(self._backend, [event.id])
            fields = proposals.proposal_fields(scope=fact.scope, aspect=fact.aspect, value=fact.value)
            if not codex_review.permitted_proposal(
                event.id, fact.quote, fact.assertion, [event.id], origins, withdrawn, fields
            ):
                raise ValueError("user evidence is unavailable")
            event = eligible[0]
        if (
            event.payload.get("content_redacted")
            or not fact.quote.strip()
            or len(fact.quote) > 200
            or fact.quote not in event.content
        ):
            raise ValueError("quote must match the stored user evidence")
        return event

    def propose_codex_facts(
        self, facts: list[CodexFact], *, caller: str, review_model: str | None = None
    ) -> list[Candidate]:
        """Return the turn's receipt, appending independently evidenced omissions up to three facts."""
        if not 1 <= len(facts) <= 3:
            raise ValueError("expected one to three facts")
        events = [self._proposal_evidence(fact, caller) for fact in facts]
        first = events[0]
        turn = first.payload.get("turn_id")
        if not all(codex_review.same_review_turn(event, first) for event in events):
            raise ValueError("facts must cite eligible user evidence from the same Codex turn")
        assertions = [fact.assertion.strip() for fact in facts]
        if len(set(assertions)) != len(facts) or any(not 1 <= len(text) <= 400 for text in assertions):
            raise ValueError("each fact needs a distinct, non-empty assertion of at most 400 characters")

        sentence_endings = " .!?。！？"  # noqa: RUF001 — includes Chinese sentence punctuation
        if any(
            assertion.rstrip(sentence_endings) == fact.quote.strip().rstrip(sentence_endings)
            for assertion, fact in zip(assertions, facts, strict=True)
        ):
            raise ValueError(
                "write an independent statement for assertion; preserve the user's exact words only in quote"
            )

        # A redelivery must preserve the original slot IDs and receipt order.
        key = json.dumps([caller, first.session_id, turn], ensure_ascii=False)
        slots = [str(uuid.uuid5(uuid.NAMESPACE_URL, f"octop:codex-facts:{key}:{i}")) for i in range(3)]

        def existing_batch() -> list[Candidate]:
            first_candidate = self.get_candidate(slots[0])
            if first_candidate is None:
                return []
            return [first_candidate, *(c for slot in slots[1:] if (c := self.get_candidate(slot)) is not None)]

        receipt = "codex.facts." + slots[0]
        with self._review_writer(caller):
            prior = self.get_meta(receipt)
            ids: list[str] = json.loads(prior) if prior is not None else []
            accepted = [c for cid in ids if (c := self.get_candidate(cid))]
            if prior is not None:
                # Empty, pruned or partially withdrawn receipts stay closed.
                # Never reuse a hidden slot or compare against its old labels.
                visible = self._checked_proposals(accepted, replay=first)
                if not ids or len(visible) != len(ids) or len(ids) >= len(slots):
                    return visible
            elif existing := existing_batch():
                return self._checked_proposals(existing, replay=first)  # turns before reconciliation receipts

            # An exception can leave a hole. A repeat consumes one receipt entry
            # even when it resolved to a candidate from another turn.
            for index, (fact, event) in enumerate(zip(facts, events, strict=True)):
                if fact.relation == "exception" or (fact.relation == "change" and not fact.value.strip()):
                    continue
                if ids and not codex_review.is_supplement(fact, event, accepted):
                    continue
                occupied = [row.id for row in accepted] if ids else []
                slot = next(s for s in slots if s not in occupied) if ids else slots[index]
                item = self._apply_codex_fact(fact, event, slot, caller, review_model, occupied)
                if item is None:
                    continue
                accepted.append(item)
                if len(accepted) == len(slots):
                    break
            if prior is not None and len(accepted) == len(ids):
                return accepted  # already checked before comparing supplemental facts
            self.set_meta(receipt, json.dumps([c.id for c in accepted]))
            return self._checked_proposals(accepted)

    def related_codex_facts(self, caller: str, texts: list[str]) -> list[dict[str, Any]]:
        return codex_review.related(self._codex_fact_targets(caller), texts)

    def _codex_fact_targets(self, caller: str) -> list[dict[str, Any]]:
        records = self._backend.codex_fact_targets(caller)
        # Filter before matching or applying a repeat/change. A later citation can
        # be withdrawn independently of the original quote, including on a draft.
        ids = list(dict.fromkeys(ref for r in records for ref in (*r["raw_event_ids"], r["quote_event_id"])))
        origins, withdrawn = citation_controls(self._backend, ids)
        visible = []
        for record in records:
            refs = record.pop("raw_event_ids")
            quote = record.pop("verbatim_quote")
            if not codex_review.permitted_proposal(
                record.pop("quote_event_id"), quote, record["assertion"], refs, origins, withdrawn, record
            ):
                continue
            if withdrawal_target(quote) or withdrawal_target(record["assertion"]):
                continue
            if record.pop("candidate_assertion") != record["assertion"]:
                # A dashboard edit may change even the subject of this atom.
                record.update(scope=None, aspect=None, value=None)
            visible.append(record)
        return visible

    def _apply_codex_fact(
        self,
        fact: CodexFact,
        event: RawEvent,
        slot: str,
        caller: str,
        review_model: str | None,
        occupied: list[str],
    ) -> Candidate | None:
        from octop_memory.pipeline.promotion.checks import check_entity

        candidate = self._quote_candidate(fact, event, slot, "host-facts/v2", review_model)
        fields = proposals.proposal_fields(
            scope=fact.scope, aspect=fact.aspect, value=fact.value, relation=fact.relation
        )
        candidate.payload.update(fields)

        def queue(reason: str = "", *, conflict: bool = False) -> Candidate:
            if reason:
                candidate.promotion_reason = reason
            if conflict:
                candidate.status = "conflict"
            self.add_candidate(candidate)
            return candidate

        if risk := evidence_risk(candidate, event):
            return queue(EVIDENCE_REVIEW_PREFIX + risk)
        owner = check_entity(candidate, resolver=self) if candidate.subject_is_owner else None
        if owner and owner.kind == "needs_review":
            return queue(owner.reason)

        records = self._codex_fact_targets(caller)
        key = proposals.property_key(fields)
        same = [r for r in records if key and proposals.property_key(r) == key]
        choices = codex_review.related(records, [event.content])
        norm = normalize_alias
        if fact.target_id:
            matches = [r for r in choices if r["target_id"] == fact.target_id]
        else:
            matches = same or [r for r in choices if norm(r["assertion"]) == norm(candidate.assertion)]
        if not matches and not fact.target_id and fact.relation == "new":
            return queue()
        review = "Review the possible change against the previous fact."
        if len(matches) != 1 or (same and same != matches):
            return queue(review, conflict=True)
        target = matches[0]
        original = self.get_candidate(target["candidate_id"])
        atom = self.get_atom(target["atom_id"]) if target["atom_id"] else None
        if not original or (target["atom_id"] and (not atom or atom.deprecated_at)):
            return queue(review, conflict=True)
        if candidate.subject_is_owner != original.subject_is_owner or (
            owner
            and (
                (atom and atom.entity_id != owner.entity_id)
                or (not atom and check_entity(original, resolver=self).kind == "needs_review")
            )
        ):
            return queue("ambiguous account: previous evidence has a different or unresolved owner")
        if proposals.property_key(target) and not same:
            return queue(review, conflict=True)

        identical = norm(target["assertion"]) == norm(candidate.assertion)
        if proposals.can_merge(fields, target, identical=identical, quote=fact.quote):
            # A dashboard edit can make a new assertion resolve back to a
            # receipted Candidate whose stored assertion has not changed.
            if original.id in occupied:
                return None
            if not identical and (risk := evidence_risk(replace(candidate, assertion=target["assertion"]), event)):
                return queue(EVIDENCE_REVIEW_PREFIX + risk)
            self._backend.append_codex_evidence(original, atom, event.id, fact.quote)
            updated = self.get_candidate(original.id)
            if updated is None:
                raise ValueError("candidate was reviewed concurrently")
            return updated

        # A proposal identifies a fact to review. Only approval retires it.
        if fact.relation in ("change", "conflict") and fact.target_id == target["target_id"] and same:
            candidate.payload["codex_target"] = target["target_id"]
        return queue(review, conflict=True)

    @staticmethod
    def _quote_candidate(
        fact: CodexFact, event: RawEvent, candidate_id: str, version: str, review_model: str | None
    ) -> Candidate:
        assertion = fact.assertion.strip()
        return Candidate(
            id=candidate_id,
            raw_event_ids=[event.id],
            candidate_type=fact.kind,
            status="needs_review",
            title=assertion[:80],
            assertion=assertion,
            verbatim_quote=fact.quote,
            quote_event_id=event.id,
            subject_name="User" if fact.kind == "Preference" else assertion[:80],
            subject_entity_type="Person" if fact.kind == "Preference" else fact.kind,
            subject_is_owner=fact.kind == "Preference",
            target_entity_id=None,
            confidence="medium",
            importance="medium",
            recommended_action="needs_review",
            promotion_reason="Proposed by the conversation model for human review",
            extractor_version=version,
            created_at=datetime.now(UTC),
            session_id=event.session_id,
            payload={
                "source_model": review_model
                if event.payload.get("octop_model_review")
                else event.payload.get("source_model")
            },
        )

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
        return self._backend.list_candidates(
            status=status,
            session_id=session_id,
            target_entity_id=target_entity_id,
            after=after,
            before=before,
            limit=limit,
        )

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
        return self._backend.update_candidate_status(
            candidate_id,
            status=status,
            decided_by=decided_by,
            decided_at=decided_at,
            target_entity_id=target_entity_id,
            promotion_reason=promotion_reason,
        )

    def search_candidates(self, query: str, *, limit: int = 10) -> list[Candidate]:
        """FTS over title + assertion + verbatim_quote."""
        return self._backend.search_candidates(query, limit=limit)

    # ------------------------------------------------------------------
    # M2 — Atoms (L2)
    # ------------------------------------------------------------------

    def add_atom(self, atom: AtomCard, *, parent_id: str | None = None) -> None:
        with self._backend.transaction():
            self._backend.save_atom(atom)
            if atom.deprecated_at is None:
                self._link_atom_to_tree(atom, parent_id=parent_id)
        if atom.deprecated_at is None:
            self._index_atom_vector(atom)

    def live_atoms_by_id(self, atom_ids: Sequence[str]) -> dict[str, AtomCard]:
        """Resolve derived or cached IDs against the current namespace."""
        if not atom_ids:
            return {}
        if isinstance(self._backend, RecallBatchBackend):
            return self._backend.live_atoms_by_id(atom_ids)
        return {k: a for k in atom_ids if (a := self.get_atom(k)) and a.deprecated_at is None}

    def get_atom(self, atom_id: str) -> AtomCard | None:
        return self._backend.get_atom(atom_id)

    def list_atoms(
        self,
        *,
        entity_id: str | None = None,
        importance: ImportanceLevel | None = None,
        include_deprecated: bool = False,
        limit: int = 100,
    ) -> list[AtomCard]:
        return self._backend.list_atoms(
            entity_id=entity_id,
            importance=importance,
            include_deprecated=include_deprecated,
            limit=limit,
        )

    def match_topic_ids(self, ids: Sequence[str]) -> dict[str, str]:
        """Resolve only active topic IDs in this namespace."""
        return self._backend.match_topic_ids(ids)

    def list_topics(self, *, limit: int = 100) -> list[Topic]:
        """List labels with live evidence, independent of entity names and pages."""
        return self._backend.list_topics(limit=limit)

    def atom_topic_names(self, atom_ids: Sequence[str]) -> dict[str, list[str]]:
        """Batch topic labels for a bounded set of evidence IDs."""
        return self._backend.atom_topic_names(atom_ids=atom_ids)

    def topics_for_atom(self, atom_id: str) -> list[Topic]:
        """Include historical links when inspecting a deprecated fact by ID."""
        return self._backend.topics_for_atom(atom_id)

    def atoms_for_topic(self, name: str, *, limit: int = 100) -> list[AtomCard]:
        """Look up active evidence across subjects by exact normalized topic."""
        return self._backend.atoms_for_topic(name, limit=limit)

    def set_atom_topics(self, atom_id: str, names: Sequence[str]) -> None:
        """Replace labels atomically. The old single-topic tree view shows the first."""
        topics = normalize_topics(names)
        with self._backend.transaction():
            self._backend.set_atom_topics(atom_id, topics)
            if leaf := self._backend.get_node_by_atom_id(atom_id):
                self._backend.update_node(leaf.id, topic=topics[0] if topics else None)

    def find_atom_by_signature(self, sig: str) -> AtomCard | None:
        """Find the first non-deprecated atom globally whose assertion signature matches ``sig``.

        This global lookup does not establish that two facts have the same owner.
        """
        return self._backend.find_atom_by_signature(sig)

    def supersede_atom(
        self,
        old_atom_id: str,
        *,
        new_atom_id: str,
        deprecated_at: datetime | None = None,
    ) -> bool:
        when = deprecated_at or datetime.now(UTC)
        with self._backend.transaction():
            if not self._backend.supersede_atom(old_atom_id, new_atom_id=new_atom_id, deprecated_at=when):
                return False
            if previous := self.topics_for_atom(old_atom_id):
                current = self.topics_for_atom(new_atom_id)
                self.set_atom_topics(new_atom_id, [topic.name for topic in current + previous])
            if node := self._backend.get_node_by_atom_id(old_atom_id):
                self._backend.delete_node(node.id)
            self._drop_atom_vector(old_atom_id)
        return True

    def deprecate_atom(
        self,
        atom_id: str,
        *,
        actor: Literal["user", "auto", "rule"] = "user",
        note: str = "",
        when: datetime | None = None,
    ) -> bool:
        """Soft-delete an atom without a replacement.

        Used by the dashboard "deprecate" action where the user judges
        the atom incorrect but has nothing better to put in its place.
        Differs from :meth:`supersede_atom` (which requires a successor)
        and from :meth:`delete` (which removes the tree node and emits
        an ``action="delete"`` journal entry).

        Side effects performed atomically with the backend update:

        * ``deprecated_at`` is set and the atom's tree leaf is removed.
        * The owning entity's ``atom_count`` is decremented by 1.
        * The owning entity page is marked dirty so the next regen
          picks up the loss of evidence.
        * One ``action="deprecate"`` journal entry is appended with
          the given ``actor`` and ``note``.

        Returns ``False`` (no journal write, no side effects) when
        ``atom_id`` is unknown or the row is already deprecated.
        """
        atom = self._backend.get_atom(atom_id)
        if atom is None:
            return False
        if atom.deprecated_at is not None:
            return False

        timestamp = when or datetime.now(UTC)
        with self._backend.transaction():
            updated = self._backend.deprecate_atom(atom_id, deprecated_at=timestamp)
            if not updated:
                return False

            self._backend.bump_entity_atom_count(atom.entity_id, delta=-1)
            self._backend.mark_entity_page_dirty(atom.entity_id, when=timestamp)
            self._backend.append_journal(
                JournalEntry(
                    id=str(uuid.uuid4()),
                    timestamp=timestamp,
                    action="deprecate",
                    actor=actor,
                    target_entity_id=atom.entity_id,
                    target_atom_id=atom.id,
                    target_candidate_id=atom.candidate_id,
                    before={"assertion": atom.assertion},
                    note=note or "Atom deprecated without replacement.",
                )
            )
        self._drop_atom_vector(atom_id)
        return True

    def create_atom(
        self,
        assertion: str,
        *,
        entity_id: str | None = None,
        entity_name: str | None = None,
        entity_type: EntityType = "Fact",
        is_owner: bool = False,
        topics: Sequence[str] = (),
        kind: CandidateType = "Fact",
        importance: ImportanceLevel = "medium",
        confidence: ConfidenceLevel = "high",
        verbatim_quote: str | None = None,
        actor: Literal["user", "auto", "rule"] = "user",
        note: str = "",
    ) -> tuple[AtomCard, Entity, bool]:
        """Manually create a canonical atom, optionally creating its entity.

        Dashboard / MCP "add a memory" path. Goes through the same
        ``RawEvent → Candidate → AtomCard → entity-branch leaf`` chain as
        promotion so recall, FTS, and the memory tree stay consistent.

        Pass ``entity_id`` to attach to an existing subject, or ``entity_name``
        (+ ``entity_type``) to resolve-or-create one. Pass an explicit ID
        if the stored account is ambiguous or its name conflicts.

        Returns ``(atom, entity, created_entity)``.
        """
        from octop_memory.domain.alias import normalize_alias

        text = assertion.strip()
        if not text:
            raise ValueError("assertion must be a non-empty string")
        if entity_type not in _ENTITY_TYPES:
            raise ValueError(f"entity_type must be one of {sorted(_ENTITY_TYPES)}")
        if type(is_owner) is not bool or (is_owner and entity_type not in ("User", "Person")):
            raise ValueError("is_owner must be boolean and only applies to a Person")
        is_owner = is_owner or entity_type == "User"
        if entity_type == "User":
            entity_type = "Person"
        labels = normalize_topics(topics)
        if kind not in _ATOM_KINDS:
            raise ValueError(f"kind must be one of {sorted(_ATOM_KINDS)}")
        if importance not in _LEVELS:
            raise ValueError(f"importance must be one of {sorted(_LEVELS)}")
        if confidence not in _LEVELS:
            raise ValueError(f"confidence must be one of {sorted(_LEVELS)}")

        now = datetime.now(UTC)
        quote = (verbatim_quote or text)[:200]
        atom: AtomCard
        entity: Entity
        created_entity = False
        with self._backend.transaction():
            entity, created_entity = self._resolve_manual_entity(
                entity_id=entity_id,
                entity_name=entity_name,
                entity_type=entity_type,
                is_owner=is_owner,
            )
            if self._find_live_duplicate(entity.id, text) is not None:
                raise ValueError("duplicate assertion under this entity")
            raw = self.add_raw(
                text,
                event_type="manual",
                host="manual",
                payload={"source": "user_create", "note": note} if note else {"source": "user_create"},
            )
            candidate = Candidate(
                id=str(uuid.uuid4()),
                raw_event_ids=[raw.id],
                candidate_type=kind,
                status="promoted",
                title=text[:80],
                assertion=text,
                verbatim_quote=quote,
                quote_event_id=raw.id,
                subject_name=entity.canonical_name,
                subject_entity_type=entity.entity_type,
                subject_is_owner=entity.is_owner,
                target_entity_id=entity.id,
                confidence=confidence,
                importance=importance,
                recommended_action="promote",
                promotion_reason="Manual Memory.create_atom() write",
                extractor_version="manual/v1",
                created_at=now,
                decided_at=now,
                decided_by=actor,
                payload={"topics": labels} if labels else {},
            )
            self.add_candidate(candidate)
            atom = AtomCard(
                id=str(uuid.uuid4()),
                entity_id=entity.id,
                candidate_id=candidate.id,
                raw_event_ids=[raw.id],
                assertion=text,
                verbatim_quote=quote,
                quote_event_id=raw.id,
                search_terms=[entity.canonical_name],
                occurred_at=raw.timestamp,
                confidence=confidence,
                importance=importance,
                created_at=now,
            )
            branch = self.get_or_create_entity_branch(entity.id)
            self._backend.save_atom(atom)
            self._link_atom_to_tree(atom, parent_id=branch.id)
            self.bump_entity_atom_count(entity.id, delta=1, last_promoted_at=now)
            self.mark_entity_page_dirty(entity.id, when=now)
            if created_entity:
                normalized = normalize_alias(entity.canonical_name)
                if normalized:
                    self.add_alias(
                        Alias(
                            alias=normalized,
                            entity_id=entity.id,
                            entity_type=entity.entity_type,
                            is_owner=entity.is_owner,
                            created_by=actor,
                            created_at=now,
                        )
                    )
            self.append_journal(
                JournalEntry(
                    id=str(uuid.uuid4()),
                    timestamp=now,
                    action="create",
                    actor=actor,
                    target_entity_id=entity.id,
                    target_atom_id=atom.id,
                    target_candidate_id=candidate.id,
                    after={"assertion": atom.assertion},
                    note=note or "Manual atom created through Memory.create_atom().",
                )
            )
        self._index_atom_vector(atom)
        refreshed = self.get_entity(entity.id) or entity
        logger.info(
            "memory.trigger create_atom ns=%s entity=%r atom=%s assertion=%r",
            self._namespace,
            refreshed.canonical_name,
            atom.id,
            text[:60],
        )
        return atom, refreshed, created_entity

    def replace_atom(
        self,
        atom_id: str,
        *,
        assertion: str,
        actor: Literal["user", "auto", "rule"] = "user",
        note: str = "",
    ) -> AtomCard | None:
        """Replace a live atom's assertion by creating a successor.

        ADR-010: atom text is append-only. The old row is superseded
        (``deprecated_at`` + ``superseded_by``), its tree leaf is removed,
        and a new leaf is linked under the same entity branch. ``atom_count``
        stays the same because this is a replacement, not an add.

        A correction is not a captured conversation or a new extraction, so
        it does not create a RawEvent or Candidate.  The successor retains the
        original lineage as historical context; the ``user_edit`` journal row
        is the authoritative record of who changed which assertion.

        Returns the new atom, the unchanged original when the assertion
        is identical, or ``None`` when ``atom_id`` is unknown / already
        deprecated.
        """
        from octop_memory.domain.alias import normalize_alias
        from octop_memory.domain.search_terms import search_phrases

        text = assertion.strip()
        if not text:
            raise ValueError("assertion must be a non-empty string")

        old = self._backend.get_atom(atom_id)
        if old is None or old.deprecated_at is not None:
            return None
        if normalize_alias(text) == normalize_alias(old.assertion):
            return old

        duplicate = self._find_live_duplicate(old.entity_id, text, exclude_id=old.id)
        if duplicate is not None:
            raise ValueError("duplicate assertion under this entity")

        now = datetime.now(UTC)
        new_atom: AtomCard
        with self._backend.transaction():
            # A correction can change the topic. Discard inferred phrases from the
            # previous assertion and retain its subject and imported index terms.
            source = self.get_candidate(old.candidate_id)
            inferred = (
                set(search_phrases(source.payload.get("search_phrases"), subject=source.subject_name))
                if source
                else set()
            )
            new_atom = AtomCard(
                id=str(uuid.uuid4()),
                entity_id=old.entity_id,
                candidate_id=old.candidate_id,
                raw_event_ids=list(old.raw_event_ids),
                assertion=text,
                verbatim_quote=old.verbatim_quote,
                quote_event_id=old.quote_event_id,
                search_terms=[term for term in old.search_terms if term not in inferred],
                occurred_at=old.occurred_at,
                confidence=old.confidence,
                importance=old.importance,
                created_at=now,
            )
            self._backend.save_atom(new_atom)
            # A corrected fact reuses its provenance, including possibly stale
            # extracted labels. Only the current links should survive an edit.
            self._backend.set_atom_topics(new_atom.id, [])
            if not self.supersede_atom(old.id, new_atom_id=new_atom.id, deprecated_at=now):
                raise ValueError(f"atom {old.id!r} was replaced concurrently")
            branch = self.get_or_create_entity_branch(old.entity_id)
            self._link_atom_to_tree(new_atom, parent_id=branch.id)
            self.mark_entity_page_dirty(old.entity_id, when=now)
            self.append_journal(
                JournalEntry(
                    id=str(uuid.uuid4()),
                    timestamp=now,
                    action="user_edit",
                    actor=actor,
                    target_entity_id=old.entity_id,
                    target_atom_id=new_atom.id,
                    before={"assertion": old.assertion, "atom_id": old.id},
                    after={"assertion": new_atom.assertion, "atom_id": new_atom.id},
                    note=note or "Atom replaced through Memory.replace_atom().",
                )
            )
        self._index_atom_vector(new_atom)
        logger.info(
            "memory.trigger replace_atom ns=%s old=%s new=%s",
            self._namespace,
            old.id,
            new_atom.id,
        )
        return new_atom

    def search_atoms(
        self,
        query: str,
        *,
        include_deprecated: bool = False,
        limit: int = 10,
    ) -> list[AtomCard]:
        return self._backend.search_atoms(query, include_deprecated=include_deprecated, limit=limit)

    def search_atom_terms(
        self,
        terms: Sequence[str],
        *,
        entity_ids: Sequence[str] = (),
        topic_ids: Sequence[str] = (),
        start: datetime | None = None,
        end: datetime | None = None,
        limit: int = 20,
    ) -> list[AtomCard]:
        return self._backend.search_atom_terms(
            terms, entity_ids=entity_ids, topic_ids=topic_ids, start=start, end=end, limit=limit
        )

    def search_atoms_by_time_range(
        self,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        entity_id: str | None = None,
        include_deprecated: bool = False,
        limit: int = 50,
    ) -> list[AtomCard]:
        """Time-bounded atom lookup; used by the recall router for time hints."""
        return self._backend.search_atoms_by_time_range(
            start=start,
            end=end,
            entity_id=entity_id,
            include_deprecated=include_deprecated,
            limit=limit,
        )

    # ------------------------------------------------------------------
    # M2 — Entities (L3 minimal — D28)
    # ------------------------------------------------------------------

    def add_entity(self, entity: Entity) -> None:
        self._backend.save_entity(entity)

    def get_entity(self, entity_id: str) -> Entity | None:
        return self._backend.get_entity(entity_id)

    def find_entity_by_name(
        self,
        canonical_name: str,
        *,
        entity_type: EntityType | None = None,
    ) -> Entity | None:
        return self._backend.find_entity_by_name(canonical_name, entity_type=entity_type)

    def list_entities(
        self,
        *,
        entity_type: EntityType | None = None,
        limit: int = 100,
    ) -> list[Entity]:
        return self._backend.list_entities(entity_type=entity_type, limit=limit)

    def bump_entity_atom_count(
        self,
        entity_id: str,
        *,
        delta: int,
        last_promoted_at: datetime | None = None,
    ) -> bool:
        return self._backend.bump_entity_atom_count(entity_id, delta=delta, last_promoted_at=last_promoted_at)

    def update_entity_canonical_name(self, entity_id: str, canonical_name: str) -> bool:
        """Update the canonical_name of an existing entity.

        Used by the User singleton upgrade path when the user reveals their
        real name after the entity was initially created with a generic
        placeholder (e.g. 'User').
        """
        if entity_id == UNASSIGNED_ENTITY_ID:
            raise ValueError("cannot rename unassigned facts")
        return self._backend.update_entity_canonical_name(entity_id, canonical_name)

    def merge_entity(self, source_id: str, target_id: str) -> int:
        """Move or deduplicate current facts in one transaction and refresh their projection.

        A self-merge is a no-op. Return the number of live facts actually
        moved, excluding duplicates superseded by a target fact.
        """
        if source_id == target_id:
            return 0
        if UNASSIGNED_ENTITY_ID in (source_id, target_id):
            raise ValueError("cannot merge unassigned facts")
        now = datetime.now(UTC)
        with self._backend.transaction():
            target = self._backend.get_entity(target_id)
            if target is None:
                raise ValueError("The merge target entity does not exist")
            source = self._backend.get_entity(source_id)
            if source is not None and source.is_owner != target.is_owner:
                raise ValueError("cannot merge the account owner with another subject")
            migrated = self._backend.migrate_atoms_to_entity(source_id, target_id)
            if migrated:
                self._backend.bump_entity_atom_count(target_id, delta=migrated, last_promoted_at=now)
            # All live source facts have either moved or become duplicates.
            if source is not None and source.atom_count > 0:
                self._backend.bump_entity_atom_count(source_id, delta=-source.atom_count)
            self._backend.append_journal(
                JournalEntry(
                    id=str(uuid.uuid4()),
                    timestamp=now,
                    action="entity_merge",
                    actor="rule",
                    target_entity_id=target_id,
                    note=f"entity_merge: source={source_id} target={target_id} migrated_atoms={migrated}",
                )
            )
            self._backend.mark_entity_page_dirty(target_id, when=now)
            if source is not None:
                self._backend.mark_entity_page_dirty(source_id, when=now)
            if projection := self.managed_embedding:
                self._after_vector_commit(lambda: projection.refresh_owner(source_id))
        return migrated

    # ------------------------------------------------------------------
    # M3 - Entity Pages (long-form summary; D32-D37)
    # ------------------------------------------------------------------

    def upsert_entity_page(self, page: EntityPage) -> None:
        """Insert or replace an EntityPage row keyed by ``entity_id``."""
        self._backend.upsert_entity_page(page)

    def get_entity_page(self, entity_id: str) -> EntityPage | None:
        return self._backend.get_entity_page(entity_id)

    def list_dirty_entity_pages(self, *, limit: int = 50) -> list[EntityPage]:
        return self._backend.list_dirty_entity_pages(limit=limit)

    def mark_entity_page_dirty(self, entity_id: str, *, when: datetime | None = None) -> None:
        """Mark the page for ``entity_id`` dirty (D33-B async cron trigger)."""
        self._backend.mark_entity_page_dirty(entity_id, when=when or datetime.now(UTC))

    def apply_entity_page_regen(
        self,
        entity_id: str,
        *,
        summary_markdown: str,
        headline: str,
        topics: list[str],
        when: datetime | None = None,
        expected_mutation_version: int | None = None,
    ) -> bool:
        """Apply regen, optionally refusing a stale page mutation version.

        Unconditional calls keep the legacy backend signature. Guarded
        calls require a backend that implements mutation revisions; a
        backend error must never fall back to an unconditional write.
        """
        if expected_mutation_version is None:
            return self._backend.apply_entity_page_regen(
                entity_id,
                summary_markdown=summary_markdown,
                headline=headline,
                topics=topics,
                when=when or datetime.now(UTC),
            )
        return self._backend.apply_entity_page_regen(
            entity_id,
            summary_markdown=summary_markdown,
            headline=headline,
            topics=topics,
            when=when or datetime.now(UTC),
            expected_mutation_version=expected_mutation_version,
        )

    def record_entity_page_regen_failure(
        self,
        entity_id: str,
        *,
        when: datetime | None = None,
        expected_mutation_version: int | None = None,
    ) -> bool:
        """Record failure, preserving a newer page when a revision is supplied."""
        if expected_mutation_version is None:
            return self._backend.record_entity_page_regen_failure(entity_id, when=when or datetime.now(UTC))
        return self._backend.record_entity_page_regen_failure(
            entity_id,
            when=when or datetime.now(UTC),
            expected_mutation_version=expected_mutation_version,
        )

    def apply_entity_page_user_edit(
        self,
        entity_id: str,
        *,
        summary_markdown: str,
        when: datetime | None = None,
    ) -> bool:
        return self._backend.apply_entity_page_user_edit(
            entity_id,
            summary_markdown=summary_markdown,
            when=when or datetime.now(UTC),
        )

    # ------------------------------------------------------------------
    # M4 — Thread Active-Entity Stack (D41a + D41b)
    # ------------------------------------------------------------------

    def upsert_active_entity(
        self,
        thread_id: str,
        entity_id: str,
        *,
        source: str = "recall_hit",
        when: datetime | None = None,
        keep: int = 5,
    ) -> None:
        """Push ``entity_id`` to the head of ``thread_id``'s LRU stack.

        Idempotent — re-pushing refreshes ``last_seen_at``. After every
        upsert we evict everything past the ``keep`` newest rows so the
        table never grows unbounded for long threads.
        """
        record = ActiveEntity(
            thread_id=thread_id,
            entity_id=entity_id,
            last_seen_at=when or datetime.now(UTC),
            source=source,  # type: ignore[arg-type]
        )
        self._backend.upsert_active_entity(record)
        self._backend.evict_active_entities(thread_id, keep=keep)

    def _clear_active_entities(self, thread_id: str) -> None:
        """Forget this thread's pronoun targets without touching any facts."""
        self._backend.evict_active_entities(thread_id, keep=0)

    def list_active_entities(
        self,
        thread_id: str,
        *,
        limit: int = 5,
    ) -> list[ActiveEntity]:
        return self._backend.list_active_entities(thread_id, limit=limit)

    # ------------------------------------------------------------------
    # M2 — Aliases
    # ------------------------------------------------------------------

    def add_alias(self, alias: Alias) -> None:
        if alias.entity_id == UNASSIGNED_ENTITY_ID:
            raise ValueError("cannot add an alias to unassigned facts")
        self._backend.save_alias(alias)

    def match_entity_names(self, names: Sequence[str]) -> dict[str, list[Entity]]:
        """Return every owner of each normalized name or alias within this namespace."""
        matches = self._backend.match_entity_names(names)
        # v3 used Fact aliases to implement store(topic=...). Preserve the
        # original records and hide only provable, topic-only anchors from routing.
        facts = [e.id for rows in matches.values() for e in rows if e.entity_type == "Fact"]
        excluded = self._backend.legacy_topic_anchors(facts) if facts else set()
        excluded.add(UNASSIGNED_ENTITY_ID)
        return {k: found for k, rows in matches.items() if (found := [e for e in rows if e.id not in excluded])}

    def find_entity_by_alias(self, alias: str) -> Entity | None:
        """Look up the entity that the given (already-normalized) alias resolves to."""
        return self._backend.find_entity_by_alias(alias)

    def list_aliases(
        self,
        *,
        entity_id: str | None = None,
        limit: int = 100,
    ) -> list[Alias]:
        return self._backend.list_aliases(entity_id=entity_id, limit=limit)

    # ------------------------------------------------------------------
    # M2 — Journal (L4)
    # ------------------------------------------------------------------

    LAST_EXTRACT_RUN_META_KEY = "last_extract_run"

    def append_journal(self, entry: JournalEntry) -> None:
        """Append a journal entry. Pipeline rows expire via :meth:`delete_journal`."""
        self._backend.append_journal(entry)

    def delete_journal(
        self,
        *,
        actions: Sequence[str],
        before: datetime,
        limit: int,
        dry_run: bool = False,
    ) -> int:
        """Delete expired pipeline journal rows. See ADR-028."""
        return self._backend.delete_journal(
            actions=actions,
            before=before,
            limit=limit,
            dry_run=dry_run,
        )

    def delete_rejected_candidates(
        self,
        *,
        before: datetime,
        limit: int,
        dry_run: bool = False,
    ) -> int:
        """Delete expired rejected candidates."""
        return self._backend.delete_rejected_candidates(
            before=before,
            limit=limit,
            dry_run=dry_run,
        )

    def delete_deprecated_atoms(
        self,
        *,
        before: datetime,
        limit: int,
        dry_run: bool = False,
    ) -> int:
        """Delete expired deprecated atoms."""
        return self._backend.delete_deprecated_atoms(
            before=before,
            limit=limit,
            dry_run=dry_run,
        )

    def delete_orphan_raw_events(
        self,
        *,
        before: datetime,
        limit: int,
        dry_run: bool = False,
    ) -> int:
        """Delete expired unreferenced raw events without hydrating payloads."""
        return self._backend.delete_orphan_raw_events(
            before=before,
            limit=limit,
            dry_run=dry_run,
        )

    def get_meta(self, key: str) -> str | None:
        return self._backend.get_meta(key)

    def legacy_schema_status(self) -> dict[str, Any]:
        """Memory of this namespace left in the pre-1.0 ``harness_memory`` schema.

        PostgreSQL only: SQLite never used that schema and reports
        ``{"supported": False, "pending": False}``. ``pending`` means old rows
        exist but were not copied, because this namespace already had new
        memory when it was opened; :meth:`merge_legacy_schema` merges them.
        """
        backend = self._postgres_backend()
        if backend is None:
            return {"supported": False, "pending": False}
        return backend.legacy_schema_status()

    def merge_legacy_schema(self, *, dry_run: bool = True) -> dict[str, Any]:
        """Merge this namespace's pre-1.0 PostgreSQL memory into the current tables.

        ``dry_run`` (the default) only reports per table how many rows would be
        inserted and how many skipped because a row with the same key exists.
        Otherwise copies in one transaction and records that the namespace is
        migrated. Similar entities or branches may then exist twice. Raises
        ``NotImplementedError`` on SQLite, which has nothing to merge.
        """
        backend = self._postgres_backend()
        if backend is None:
            raise NotImplementedError("merge_legacy_schema applies only to the PostgreSQL backend")
        return backend.merge_legacy_schema(dry_run=dry_run)

    def set_meta(self, key: str, value: str) -> None:
        self._backend.set_meta(key, value)

    def get_last_codex_review(self, caller: str | None = None) -> dict[str, Any] | None:
        """Project the last eligible turn, distinguishing delivery, completion and submission."""
        if not isinstance(self._backend, CodexReviewBackend):
            return None
        evidence = self._backend.latest_codex_review_evidence(caller)
        if evidence is None:
            return None
        status = "captured"
        key = json.dumps([evidence.caller, evidence.session_id, evidence.turn_id], ensure_ascii=False)
        first_slot = uuid.uuid5(uuid.NAMESPACE_URL, f"octop:codex-facts:{key}:0")
        reconciled = json.loads(self.get_meta("codex.facts." + str(first_slot)) or "[]")
        proposals = max(evidence.proposals, len(reconciled))
        if proposals:
            status = "proposed"
        elif self.get_meta("codex_review_finished") == evidence.cursor:
            status = "finished_without_proposal"
        return {
            "timestamp": evidence.timestamp.isoformat(),
            "model": evidence.model,
            "proposals": proposals,
            "status": status,
        }

    def get_codex_terminal_status(self, caller: str) -> dict[str, Any]:
        """Return only mode, model and time for one terminal credential."""
        observed = json.loads(self.get_meta(f"codex_terminal_mode.{caller}") or "null")
        last_run = json.loads(self.get_meta(f"codex_terminal_run.{caller}") or "null")
        historical = self.get_last_codex_review(caller=caller)
        if historical:
            local = {"mode": "codex", "timestamp": historical["timestamp"]}
            if observed is None:
                observed = local
            if historical["status"] in {"proposed", "finished_without_proposal"}:
                if not last_run or datetime.fromisoformat(local["timestamp"]) > datetime.fromisoformat(
                    last_run["timestamp"]
                ):
                    last_run = {**local, "model": historical["model"]}
            elif not last_run:
                # An older installation has one completion cursor per space. A newer
                # pending turn must not hide that receipt or attribute it to another token.
                cursor = self.get_meta("codex_review_finished")
                if cursor:
                    _, _, event_id = cursor.rpartition("/")
                    event = self.get_raw(event_id)
                    if (
                        event
                        and event.user == caller
                        and event.host == "codex"
                        and not event.payload.get("content_redacted")
                    ):
                        last_run = {
                            "mode": "codex",
                            "timestamp": event.timestamp.astimezone(UTC).isoformat(),
                            "model": event.payload.get("source_model"),
                        }
        return {"observed": observed, "last_run": last_run}

    def finish_codex_review(self, *, session_id: str, turn_id: str, caller: str) -> None:
        """A repeated or late Stop receipt must never mark a different turn complete."""
        if not caller or not isinstance(self._backend, CodexReviewBackend):
            return
        evidence = self._backend.latest_codex_review_evidence(caller)
        if evidence and (evidence.session_id, evidence.turn_id, evidence.caller) == (session_id, turn_id, caller):
            self._backend.advance_codex_review_cursor(evidence.cursor)
            # A repeated Stop from a local run may arrive after a newer server run.
            previous = json.loads(self.get_meta(f"codex_terminal_run.{caller}") or "null")
            if previous and datetime.fromisoformat(previous["timestamp"]) >= evidence.timestamp:
                return
            self.set_meta(
                f"codex_terminal_run.{caller}",
                json.dumps(
                    {
                        "mode": "codex",
                        "model": evidence.model,
                        "timestamp": evidence.timestamp.isoformat(),
                    }
                ),
            )

    def get_last_extract_run(self) -> dict[str, Any] | None:
        """Latest extract pass summary (meta, not journal). ``None`` if never run."""
        raw = self.get_meta(self.LAST_EXTRACT_RUN_META_KEY)
        if not raw:
            return None
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return payload if isinstance(payload, dict) else None

    def record_extract_run(self, stats: dict[str, Any], *, when: datetime | None = None) -> None:
        """Overwrite the latest extract summary in meta. Does not append journal."""
        payload = dict(stats)
        payload.setdefault("timestamp", (when or datetime.now(UTC)).isoformat())
        self.set_meta(self.LAST_EXTRACT_RUN_META_KEY, json.dumps(payload, ensure_ascii=False))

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
        return self._backend.list_journal(
            action=action,
            target_entity_id=target_entity_id,
            target_atom_id=target_atom_id,
            target_candidate_id=target_candidate_id,
            after=after,
            before=before,
            limit=limit,
        )

    # ------------------------------------------------------------------
    # M2 — Promotion (L1 → L2)
    # ------------------------------------------------------------------

    def promote_candidates(
        self,
        candidates: list[Candidate] | None = None,
        *,
        limit: int = 50,
        llm_hook: object | None = None,
    ) -> PromotionResult:
        """Run the 5-check promotion worker against a batch of candidates.

        Convenience wrapper around :class:`PromotionWorker`. When
        ``candidates`` is ``None`` the worker picks up all currently
        ``pending`` rows up to ``limit``.

        ``llm_hook`` (optional) is any object satisfying the
        :class:`LLMEscalationHook` protocol — typically a
        :class:`ModelEscalationHook` wrapping the host LLM client.
        When ``None`` the worker runs the pure-rule path. Hook is
        ``object`` typed here to avoid a circular import; the worker
        re-narrows the type internally.
        """
        from octop_memory.pipeline.promotion import PromotionWorker

        worker = PromotionWorker(self, llm_hook=llm_hook)  # type: ignore[arg-type]
        n_in = "pending" if candidates is None else len(candidates)
        logger.info("memory.trigger promote start ns=%s candidates=%s limit=%d", self._namespace, n_in, limit)
        result = worker.promote_pending(limit=limit) if candidates is None else worker.promote(candidates)
        logger.info(
            "memory.trigger promote done ns=%s promoted=%d merged=%d conflicts=%d "
            "needs_review=%d dropped=%d llm_calls=%d",
            self._namespace,
            result.promoted,
            result.merged,
            result.conflicts,
            result.needs_review,
            result.dropped,
            result.llm_calls,
        )
        return result

    # ------------------------------------------------------------------
    # M5 — Episodes (L2.5) and Digests
    # ------------------------------------------------------------------

    def add_episodes(self, episodes: list[Episode]) -> None:
        """Persist many episodes inside a single backend transaction."""
        if not episodes:
            return
        with self._backend.transaction():
            for ep in episodes:
                self._backend.save_episode(ep)

    def get_episode(self, episode_id: str) -> Episode | None:
        return self._backend.get_episode(episode_id)

    def list_episodes(
        self,
        *,
        session_id: str | None = None,
        emotion: str | None = None,
        after: datetime | None = None,
        before: datetime | None = None,
        limit: int = 100,
    ) -> list[Episode]:
        return self._backend.list_episodes(
            session_id=session_id,
            emotion=emotion,
            after=after,
            before=before,
            limit=limit,
        )

    def search_episodes(self, query: str, *, limit: int = 10) -> list[Episode]:
        return self._backend.search_episodes(query, limit=limit)

    def list_episodes_in_range(
        self,
        *,
        start: datetime,
        end: datetime,
        limit: int = 500,
    ) -> list[Episode]:
        return self._backend.list_episodes_in_range(start=start, end=end, limit=limit)

    def upsert_digest(self, digest: DigestRecord) -> None:
        self._backend.upsert_digest(digest)

    def get_digest(self, period_kind: DigestPeriod, period_key: str) -> DigestRecord | None:
        return self._backend.get_digest(period_kind, period_key)

    def list_digests(
        self,
        *,
        period_kind: DigestPeriod | None = None,
        limit: int = 50,
    ) -> list[DigestRecord]:
        return self._backend.list_digests(period_kind=period_kind, limit=limit)

    # ------------------------------------------------------------------
    # Memory tree
    # ------------------------------------------------------------------

    def get_tree(self) -> list[MemoryNode]:
        """Get the full memory tree."""
        return self._backend.get_tree()

    # ------------------------------------------------------------------
    # Checkpointer delegation (BaseCheckpointSaver protocol)
    # ------------------------------------------------------------------

    def get_next_version(self, current: Any, channel: Any) -> Any:
        """Use native branch-safe versions on PostgreSQL."""
        if self._checkpointer_pool is not None or self._is_postgres_backend():
            self._ensure_checkpointer()
            return self._checkpointer.get_next_version(current, channel)
        return super().get_next_version(current, channel)

    @contextmanager
    def checkpoint_activity(self, thread_id: str) -> Iterator[None]:
        """Protect a complete graph read/execute/update operation from PG pruning.

        Every host accessing a checkpoint thread must hold this guard from
        before its first read until its final write, including resume and
        historical forks. PostgreSQL uses an advisory lock. SQLite uses an
        in-process gate plus a sidecar file lock shared by every instance of
        the same file and by other processes running this module. Older hosts
        and raw saver calls do not take the lease; automatic pruning is not
        safe while those writers run. Async hosts must enter/exit off the
        event loop and finish exiting on cancellation. Neither the saver pool
        nor the SQLite connection is held across yield.
        """
        backend = self._postgres_backend()
        if backend is None:
            from octop_memory.storage.backends.sqlite_checkpoint_coordination import (
                acquire_shared,
                release_lease,
                sqlite_db_key,
            )

            db_key = sqlite_db_key(self)
            if db_key is None:
                yield
                return
            lease = acquire_shared(db_key, thread_id, id(self))
            try:
                yield
            finally:
                release_lease(lease)
            return
        self._ensure_checkpointer()
        from octop_memory.storage.backends.postgres_checkpoint_coordination import checkpoint_activity

        with checkpoint_activity(backend._dsn, backend._connect_kwargs, thread_id):
            yield

    @asynccontextmanager
    async def acheckpoint_activity(self, thread_id: str) -> AsyncIterator[None]:
        """Guard an async graph and its saver tasks, including cancellation.

        Child tasks inherit a scope token. Exit stops new I/O, drains accepted
        saver workers, then releases the PostgreSQL or SQLite guard. A late
        child cannot fall back to unguarded storage after its owner ends.
        SQLite's guard is the same shared lease as :meth:`checkpoint_activity`;
        it does not hold the database connection across the turn. Writers that
        skip the lease are not covered. Keep async generator pulls and close
        in the same execution context.
        """
        backend = self._postgres_backend()
        context = None
        sqlite_lease = None
        if backend is None:
            from octop_memory.storage.backends.sqlite_checkpoint_coordination import (
                acquire_shared,
                sqlite_db_key,
            )

            scope = ActivityScope((id(self), thread_id))
            db_key = sqlite_db_key(self)
            if db_key is not None:
                held: list[Any] = []

                def _acquire() -> Any:
                    lease = acquire_shared(db_key, thread_id, id(self))
                    held.append(lease)
                    return lease

                try:
                    sqlite_lease = await _run_checkpoint_io(_acquire)
                except asyncio.CancelledError:
                    if held:
                        from octop_memory.storage.backends.sqlite_checkpoint_coordination import release_lease

                        await _run_checkpoint_io(release_lease, held[0])
                    raise
                scope.session = sqlite_lease
        else:
            await _run_checkpoint_io(self._ensure_checkpointer)
            from octop_memory.storage.backends.postgres_checkpoint_coordination import checkpoint_activity

            context = checkpoint_activity(backend._dsn, backend._connect_kwargs, thread_id)
            try:
                scope = await _run_checkpoint_io(context.__enter__)
            except asyncio.CancelledError:
                await _run_checkpoint_io(context.__exit__, None, None, None)
                raise
        with scope.bind():
            try:
                yield
            finally:
                cancelled = await _drain_checkpoint_activity(scope)
                if context is not None:
                    try:
                        await _run_checkpoint_io(context.__exit__, None, None, None)
                    except asyncio.CancelledError:
                        cancelled = True
                elif sqlite_lease is not None:
                    from octop_memory.storage.backends.sqlite_checkpoint_coordination import release_lease

                    try:
                        await _run_checkpoint_io(release_lease, sqlite_lease)
                    except asyncio.CancelledError:
                        cancelled = True
                    scope.active = False
                else:
                    scope.active = False
                if cancelled:
                    raise asyncio.CancelledError

    def _checkpoint_activity_scope(self, config: Any) -> Any:
        backend = self._postgres_backend()
        thread_id = (config or {}).get("configurable", {}).get("thread_id")
        if backend is None:
            return current_scope((id(self), thread_id))
        from octop_memory.storage.backends.postgres_checkpoint_coordination import current_activity_scope

        return current_activity_scope(backend._dsn, backend._connect_kwargs, thread_id)

    @contextmanager
    def checkpoint_maintenance(self, thread_id: str) -> Iterator[bool]:
        """Try to reserve a caller-verified thread for backup and retention.

        PostgreSQL yields False when another activity/maintenance guard exists.
        SQLite does the same when this process, another instance of the same
        file, or another cooperating process holds the thread's activity lease.
        When True, keep this scope open across preview, backup and pruning.
        ``offline=True`` does not create the pause. Callers that cannot take
        the lease must not run automatic maintenance. Non-cooperating writers
        are not detected.

        Backup and pruning reuse the exclusive connection, so connection loss
        aborts maintenance instead of silently continuing without its lock.
        Offload the complete synchronous scope together from async hosts; do
        not enter it on one worker and call maintenance from unrelated contexts.
        """
        backend = self._postgres_backend()
        if backend is None:
            from octop_memory.storage.backends.sqlite_checkpoint_coordination import (
                release_lease,
                sqlite_db_key,
                try_acquire_exclusive,
            )

            db_key = sqlite_db_key(self)
            if db_key is None:
                yield False
                return
            lease, _created = try_acquire_exclusive(db_key, thread_id, id(self))
            if lease is None:
                yield False
                return
            try:
                yield True
            finally:
                release_lease(lease)
            return
        self._ensure_checkpointer()
        from octop_memory.storage.backends.postgres_checkpoint_coordination import checkpoint_maintenance

        with checkpoint_maintenance(backend._dsn, backend._connect_kwargs, thread_id) as acquired:
            yield acquired

    def get_tuple(self, config: Any) -> Any:
        """Get a checkpoint tuple by config. Delegates to internal checkpointer."""
        with self._checkpoint_operation(config) as saver:
            return saver.get_tuple(config)

    @contextmanager
    def _checkpoint_operation(self, config: Any, *, repeatable_read: bool = False) -> Iterator[Any]:
        """Use a short fenced transaction when a PG activity guard is active."""
        scope = self._checkpoint_activity_scope(config)
        if scope is not None:
            scope.assert_usable()
        self._ensure_checkpointer()
        backend = self._postgres_backend()
        thread_id = (config or {}).get("configurable", {}).get("thread_id")
        if backend is None or thread_id is None:
            yield self._checkpointer
            return
        from octop_memory.storage.backends.postgres_checkpoint import CompatiblePostgresSaver
        from octop_memory.storage.backends.postgres_checkpoint_coordination import guarded_connection

        assert self._checkpointer_pool is not None
        with guarded_connection(
            backend._dsn,
            backend._connect_kwargs,
            self._checkpointer_pool,
            thread_id,
            repeatable_read=repeatable_read,
        ) as conn:
            yield self._checkpointer if conn is None else CompatiblePostgresSaver(conn, serde=self._checkpointer.serde)

    def get_delta_channel_history(self, *, config: Any, channels: Sequence[str]) -> Any:
        """Replay PostgreSQL ancestry in one consistent read transaction."""
        if self._checkpointer_pool is None:
            return super().get_delta_channel_history(config=config, channels=channels)

        from octop_memory.storage.backends.postgres_checkpoint_retention import read_delta_history

        with self._checkpoint_operation(config, repeatable_read=True) as saver:
            return read_delta_history(saver, config, channels)

    async def aget_delta_channel_history(self, *, config: Any, channels: Sequence[str]) -> Any:
        """Use the same PostgreSQL replay view for async graph readers."""
        if self._checkpointer_pool is None:
            return await super().aget_delta_channel_history(config=config, channels=channels)
        return await _run_checkpoint_io(
            self.get_delta_channel_history,
            config=config,
            channels=channels,
            _activity=self._checkpoint_activity_scope(config),
        )

    def put(
        self,
        config: Any,
        checkpoint: Any,
        metadata: Any,
        new_versions: Any,
    ) -> Any:
        """Persist a checkpoint. Delegates to internal checkpointer."""
        with self._checkpoint_operation(config) as saver:
            return saver.put(config, checkpoint, metadata, new_versions)

    def put_writes(
        self,
        config: Any,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        """Persist intermediate writes. Delegates to internal checkpointer."""
        with self._checkpoint_operation(config) as saver:
            saver.put_writes(config, writes, task_id, task_path)

    def list(
        self,
        config: Any | None,
        *,
        filter: dict[str, Any] | None = None,  # name fixed by BaseCheckpointSaver protocol
        before: Any | None = None,
        limit: int | None = None,
    ) -> Iterator[Any]:
        """List checkpoints. Delegates to internal checkpointer."""
        with self._checkpoint_operation(config) as saver:
            yield from saver.list(config, filter=filter, before=before, limit=limit)

    # ------------------------------------------------------------------
    # Async checkpointer delegation
    # ------------------------------------------------------------------

    async def aget_tuple(self, config: Any) -> Any:
        """Async version of get_tuple. Wraps sync call via asyncio.to_thread."""
        return await _run_checkpoint_io(self.get_tuple, config, _activity=self._checkpoint_activity_scope(config))

    async def aput(
        self,
        config: Any,
        checkpoint: Any,
        metadata: Any,
        new_versions: Any,
    ) -> Any:
        """Async version of put. Wraps sync call via asyncio.to_thread."""
        return await _run_checkpoint_io(
            self.put, config, checkpoint, metadata, new_versions, _activity=self._checkpoint_activity_scope(config)
        )

    async def aput_writes(
        self,
        config: Any,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        """Async version of put_writes. Wraps sync call via asyncio.to_thread."""
        await _run_checkpoint_io(
            self.put_writes, config, writes, task_id, task_path, _activity=self._checkpoint_activity_scope(config)
        )

    async def alist(
        self,
        config: Any | None,
        *,
        filter: dict[str, Any] | None = None,  # name fixed by BaseCheckpointSaver protocol
        before: Any | None = None,
        limit: int | None = None,
    ) -> AsyncIterator[Any]:
        """Async version of list. Wraps sync iteration via asyncio.to_thread."""
        results = await _run_checkpoint_io(
            lambda: builtins.list(self.list(config, filter=filter, before=before, limit=limit)),
            _activity=self._checkpoint_activity_scope(config),
        )
        for item in results:
            yield item

    # ------------------------------------------------------------------
    # Thread management
    # ------------------------------------------------------------------

    def list_threads(self, *, limit: int | None = None) -> builtins.list[ThreadSummary]:
        """List all checkpointed threads.

        Args:
            limit: Maximum number of threads to return. If None, return all.
        """
        self._ensure_checkpointer()
        seen: dict[str, ThreadSummary] = {}
        for cp_tuple in self._checkpointer.list(None):
            thread_id = cp_tuple.config["configurable"]["thread_id"]
            if thread_id not in seen:
                ts = cp_tuple.checkpoint.get("ts")
                seen[thread_id] = ThreadSummary(
                    thread_id=thread_id,
                    checkpoint_id=cp_tuple.checkpoint["id"],
                    created_at=datetime.fromisoformat(ts) if ts else None,
                    updated_at=datetime.fromisoformat(ts) if ts else None,
                )
            if limit is not None and len(seen) >= limit:
                break
        return list(seen.values())

    def get_thread_state(self, thread_id: str) -> ThreadState | None:
        """Get the latest state for a thread."""
        config = {"configurable": {"thread_id": thread_id, "checkpoint_ns": ""}}
        result = self.get_tuple(config)
        if result is None:
            return None
        ts = result.checkpoint.get("ts")
        return ThreadState(
            thread_id=thread_id,
            checkpoint_id=result.checkpoint["id"],
            channel_values=result.checkpoint.get("channel_values", {}),
            metadata=result.metadata or {},
            created_at=datetime.fromisoformat(ts) if ts else None,
        )

    def delete_thread(self, thread_id: str) -> None:
        """Delete all checkpoints for a thread.

        Raises ``NotImplementedError`` when the underlying saver has no
        delete support — silently keeping data the caller asked to
        delete is not an acceptable fallback (privacy/retention).
        """
        with self._checkpoint_operation({"configurable": {"thread_id": thread_id}}) as saver:
            if not hasattr(saver, "delete_thread"):
                raise NotImplementedError(
                    f"checkpointer {type(saver).__name__!r} does not support "
                    f"delete_thread; thread {thread_id!r} was NOT deleted"
                )
            saver.delete_thread(thread_id)

    async def adelete_thread(self, thread_id: str) -> None:
        """Async version of delete_thread. Wraps sync call via asyncio.to_thread."""
        await _run_checkpoint_io(
            self.delete_thread,
            thread_id,
            _activity=self._checkpoint_activity_scope({"configurable": {"thread_id": thread_id}}),
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _store_manual_atom(
        self,
        content: str,
        *,
        topic: str | None,
        kind: CandidateType,
        parent_id: str | None,
        conversation_id: str | None,
        metadata: dict[str, Any] | None,
    ) -> MemoryNode:
        """Persist a manual fact through the same canonical pipeline as promotion.

        All writes are wrapped in a single backend transaction so that a
        mid-flight exception leaves no partial rows (RISK-013).
        """
        now = datetime.now(UTC)
        labels = normalize_topics([topic] if topic else [])
        topic = labels[0] if labels else None

        with self._backend.transaction():
            raw = self.add_raw(
                content,
                event_type="manual",
                host="manual",
                session_id=conversation_id,
                payload={"metadata": dict(metadata) if metadata else {}},
            )

            # A label says what this concerns, not who it belongs to. Keep
            # the required Atom FK on one neutral anchor without topic aliases.
            entity = self.get_entity(UNASSIGNED_ENTITY_ID)
            if entity is None:
                entity = Entity(
                    id=UNASSIGNED_ENTITY_ID,
                    entity_type="Fact",
                    canonical_name="General",
                    aliases=[],
                    atom_count=0,
                    created_at=now,
                )
                self.add_entity(entity)
            elif entity.entity_type != "Fact" or entity.canonical_name != "General":
                raise ValueError("reserved unassigned entity ID already in use")

            candidate = Candidate(
                id=str(uuid.uuid4()),
                raw_event_ids=[raw.id],
                candidate_type=kind,
                status="promoted",
                title=topic or content[:80],
                assertion=content,
                verbatim_quote=content[:200],
                quote_event_id=raw.id,
                subject_name=entity.canonical_name,
                subject_entity_type=entity.entity_type,
                subject_is_owner=entity.is_owner,
                target_entity_id=entity.id,
                confidence="high",
                importance="medium",
                recommended_action="promote",
                promotion_reason="Manual Memory.store() write",
                extractor_version="manual/v1",
                created_at=now,
                decided_at=now,
                decided_by="user",
                session_id=conversation_id,
                payload={"metadata": dict(metadata) if metadata else {}, "topics": labels},
            )
            self.add_candidate(candidate)

            atom = AtomCard(
                id=str(uuid.uuid4()),
                entity_id=entity.id,
                candidate_id=candidate.id,
                raw_event_ids=[raw.id],
                assertion=content,
                verbatim_quote=content[:200],
                quote_event_id=raw.id,
                search_terms=[],
                occurred_at=raw.timestamp,
                confidence="high",
                importance="medium",
                created_at=now,
            )
            self._backend.save_atom(atom)
            leaf = self._link_atom_to_tree(
                atom,
                parent_id=parent_id,
                topic=topic,
                conversation_id=conversation_id,
                metadata=metadata,
            )
            self.bump_entity_atom_count(entity.id, delta=1, last_promoted_at=now)
            self.mark_entity_page_dirty(entity.id, when=now)
            self.append_journal(
                JournalEntry(
                    id=str(uuid.uuid4()),
                    timestamp=now,
                    action="promote",
                    actor="user",
                    target_entity_id=entity.id,
                    target_atom_id=atom.id,
                    target_candidate_id=candidate.id,
                    after={"assertion": atom.assertion},
                    note="Manual Memory.store() write promoted directly to AtomCard.",
                )
            )
        # After the transaction commits, sync-write to the vector index (outside the
        # transaction; a failure here doesn't affect the relational data)
        self._index_atom_vector(atom)
        logger.info(
            "memory.trigger store->atom ns=%s entity=%r atom=%s assertion=%r",
            self._namespace,
            entity.canonical_name,
            atom.id,
            content[:60],
        )
        return leaf

    def _after_vector_commit(self, action: Callable[[], None]) -> None:
        after_commit = getattr(self._backend, "after_commit", None)
        if after_commit is None:
            action()
        else:
            after_commit(action)

    def _index_atom_vector(
        self,
        atom: AtomCard,
        *,
        embedding: builtins.list[float] | None = None,
    ) -> None:
        """Write an AtomCard into the vector index (if a vector_index is configured).

        Args:
            atom: The AtomCard to index.
            embedding: A precomputed vector. If ``None`` and an embedding_provider is
                       configured, the provider is called to generate one automatically.
                       If neither is available, this silently no-ops.
        """
        if self._vector_index is None:
            return

        def action() -> None:
            self._write_atom_vector(atom, embedding)

        self._after_vector_commit(action)

    def _write_atom_vector(self, atom: AtomCard, embedding: builtins.list[float] | None) -> None:
        if self._vector_index is None:
            return
        try:
            if atom.id not in eligible_origins(self._backend, [atom]):
                return
        except DRIVER_ERRORS:
            logger.warning("skipping vector export without source policy", exc_info=True)
            return
        vec = embedding
        if vec is None:
            if self._embedding_provider is None:
                return  # No vector source available, silently skip
            try:
                vec = self._embedding_provider.embed(atom.assertion)
            except vector_errors():
                # embedding_provider is a user-supplied plugin; its concrete exception
                # types are unknown. Degrade the vector index, not the caller's write.
                logger.warning("atom embedding failed for %s", atom.id, exc_info=True)
                return

        payload: dict[str, object] = {
            "revision": revision(atom.assertion),
            "entity_id": atom.entity_id or "",
            "occurred_at": atom.occurred_at.isoformat(),
            "importance": atom.importance,
            "confidence": atom.confidence,
        }
        try:
            if self.managed_embedding:
                self.managed_embedding.publish(atom, vec)
            else:
                self._vector_index.upsert(atom.id, vec, payload)
        except vector_errors():
            logger.warning("vector upsert failed for %s", atom.id, exc_info=True)

    def _drop_atom_vector(self, atom_id: str) -> None:
        """Remove an atom from the vector index when one is configured."""
        if self._vector_index is None:
            return

        def action() -> None:
            assert self._vector_index is not None
            try:
                self._vector_index.delete(atom_id)
            except vector_errors():
                logger.warning("vector delete failed for %s", atom_id, exc_info=True)

        self._after_vector_commit(action)

    def _find_live_duplicate(
        self,
        entity_id: str,
        assertion: str,
        *,
        exclude_id: str | None = None,
    ) -> AtomCard | None:
        from octop_memory.domain.alias import normalize_alias

        sig = normalize_alias(assertion)
        if not sig:
            return None
        for atom in self.list_atoms(entity_id=entity_id, include_deprecated=False, limit=200):
            if exclude_id is not None and atom.id == exclude_id:
                continue
            if normalize_alias(atom.assertion) == sig:
                return atom
        return None

    def _resolve_manual_entity(
        self,
        *,
        entity_id: str | None,
        entity_name: str | None,
        entity_type: EntityType,
        is_owner: bool,
    ) -> tuple[Entity, bool]:
        """Return ``(entity, created)`` for a manual atom write.

        ``entity_id`` wins when provided. Otherwise resolve by account role,
        alias, then canonical name; create a new entity when nothing matches.
        """
        from octop_memory.domain.alias import normalize_alias
        from octop_memory.domain.identity import account_owner

        if entity_id:
            entity = self.get_entity(entity_id)
            if entity is None:
                raise ValueError(f"entity {entity_id!r} not found")
            if is_owner and not entity.is_owner:
                raise ValueError("entity_id is not the account owner")
            return entity, False

        name = (entity_name or "").strip()
        if not name:
            raise ValueError("entity_id or entity_name is required")

        if is_owner and (account := account_owner(self, name, inferred=False)) is not None:
            return account, False

        normalized = normalize_alias(name)
        owners = [
            e
            for e in self.match_entity_names([normalized]).get(normalized, [])
            if e.entity_type == entity_type and e.is_owner == is_owner and e.id != UNASSIGNED_ENTITY_ID
        ]
        if len(owners) > 1:
            raise ValueError("ambiguous entity name; supply entity_id")
        if owners:
            return owners[0], False

        now = datetime.now(UTC)
        entity = Entity(
            id=str(uuid.uuid4()),
            entity_type=entity_type,
            is_owner=is_owner,
            canonical_name=name,
            aliases=[name],
            atom_count=0,
            created_at=now,
        )
        self.add_entity(entity)
        return entity, True

    @property
    def vector_index(self) -> VectorIndex | None:
        """The currently configured vector index (optional)."""
        return self._vector_index

    @property
    def embedding_provider(self) -> EmbeddingProvider | None:
        """The currently configured embedding provider (optional)."""
        return self._embedding_provider

    def get_or_create_entity_branch(self, entity_id: str) -> MemoryNode:
        """Return the branch node for ``entity_id``, creating it if absent.

        Promotion uses this to ensure every entity has a corresponding
        branch node so promoted leaves are organized under their entity
        rather than floating as top-level orphans.

        The branch ``content`` is set to the entity's ``canonical_name``
        at creation time; it is NOT updated on subsequent calls (the
        entity name is the stable organizational label).
        """
        # Check if a branch already exists for this entity via metadata.
        for node in self._backend.get_tree():
            if node.level == "branch" and node.metadata.get("entity_id") == entity_id:
                return node

        entity = self._backend.get_entity(entity_id)
        label = entity.canonical_name if entity else entity_id
        now = datetime.now(UTC)
        branch = MemoryNode(
            id=str(uuid.uuid4()),
            parent_id=None,
            level="branch",
            content=label,
            topic=None,
            conversation_id=None,
            created_at=now,
            updated_at=now,
            metadata={"entity_id": entity_id},
        )
        self._backend.save_node(branch)
        return branch

    def _link_atom_to_tree(
        self,
        atom: AtomCard,
        *,
        parent_id: str | None = None,
        topic: str | None = None,
        conversation_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> MemoryNode:
        """Create the unique organizational leaf that references ``atom``.

        Uses ``get_node_by_atom_id`` for O(1) duplicate detection instead
        of a full-tree scan.  ``content`` is intentionally left empty here
        because ``save_node`` enforces the ADR-010 rule (leaf content is
        always projected from ``AtomCard.assertion`` at read time).
        """
        existing = self._backend.get_node_by_atom_id(atom.id)
        if existing is not None:
            return existing

        if parent_id is not None:
            parent = self._backend.get_node(parent_id)
            if parent is None:
                raise ValueError(f"parent_id {parent_id!r} does not exist")
            if parent.level == "leaf":
                raise ValueError(
                    f"cannot attach 'leaf' under leaf parent {parent_id!r}; leaf nodes cannot have children"
                )

        if topic is None and (labels := self._backend.atom_topic_names(atom_ids=[atom.id]).get(atom.id)):
            topic = labels[0]
        now = datetime.now(UTC)
        node = MemoryNode(
            id=str(uuid.uuid4()),
            parent_id=parent_id,
            level="leaf",
            content=atom.assertion,  # projected value; save_node stores "" in DB per ADR-010
            topic=topic,
            conversation_id=conversation_id,
            created_at=now,
            updated_at=now,
            metadata=dict(metadata) if metadata else {},
            atom_id=atom.id,
        )
        self._backend.save_node(node)
        return node

    def _subtree_nodes(self, node_id: str) -> builtins.list[MemoryNode]:
        """Return a subtree snapshot before cascade deletion."""
        by_parent: dict[str | None, builtins.list[MemoryNode]] = {}
        by_id: dict[str, MemoryNode] = {}
        for node in self._backend.get_tree():
            by_id[node.id] = node
            by_parent.setdefault(node.parent_id, []).append(node)
        root = by_id.get(node_id)
        if root is None:
            return []
        out: builtins.list[MemoryNode] = []
        frontier = [root]
        while frontier:
            current = frontier.pop()
            out.append(current)
            frontier.extend(by_parent.get(current.id, []))
        return out

    def _is_postgres_backend(self) -> bool:
        try:
            from octop_memory.storage.backends.postgres import PostgresMemoryBackend
        except ImportError:
            return False
        return isinstance(self._backend, PostgresMemoryBackend)

    def _postgres_backend(self) -> PostgresMemoryBackend | None:
        try:
            from octop_memory.storage.backends.postgres import PostgresMemoryBackend
        except ImportError:
            return None
        return self._backend if isinstance(self._backend, PostgresMemoryBackend) else None

    def _ensure_checkpointer(self) -> None:
        """Resolve the checkpointer on first use, or raise a precise error.

        The Postgres saver is built here rather than in ``__init__`` because it
        owns a ``ConnectionPool``: consumers that only read memory (dashboard
        RPC, the bridge, CLI inspection) never checkpoint, and opening a pool
        per ``Memory`` there just burns Postgres connections.
        """
        if self._checkpointer is None:
            with self._checkpointer_lock:
                if self._checkpointer is None:
                    self._checkpointer = self._create_postgres_checkpointer()
        if self._checkpointer is not None:
            return

        from octop_memory.storage.backends.sqlite import SqliteMemoryBackend

        # Give a precise extras hint based on the backend type.
        if self._is_postgres_backend():
            raise ImportError(
                "Checkpointer with PostgreSQL backend requires "
                "'octop-memory[langgraph-postgres]'. "
                "Install with: pip install 'octop-memory[langgraph-postgres]'"
            )
        if not _LANGGRAPH_AVAILABLE:
            if isinstance(self._backend, SqliteMemoryBackend):
                raise ImportError(
                    "Checkpointer requires 'octop-memory[langgraph]'. "
                    "Install with: pip install 'octop-memory[langgraph]'"
                )
            raise ImportError(
                "Checkpointer requires 'octop-memory[langgraph]' (SQLite) or "
                "'octop-memory[langgraph-postgres]' (PostgreSQL). "
                "Install the appropriate extra for your backend."
            )
        raise ValueError(
            f"Backend {type(self._backend).__name__!r} does not support checkpointing. "
            "Supported backends: sqlite, postgres."
        )

    def _create_checkpointer(self) -> Any:
        """Create the saver eagerly, for backends whose handles are cheap.

        Only SQLite is built here — a local file handle. Postgres is deferred to
        :meth:`_ensure_checkpointer` because its saver owns a connection pool.
        """
        if not _LANGGRAPH_AVAILABLE:
            return None

        from octop_memory.storage.backends.sqlite import SqliteMemoryBackend

        if isinstance(self._backend, SqliteMemoryBackend):
            import sqlite3

            try:
                from octop_memory.storage.backends.sqlite_checkpoint import CompactSqliteSaver
            except ImportError:
                # Base `langgraph` is installed but the SQLite checkpoint
                # extra isn't — degrade gracefully like the `_LANGGRAPH_AVAILABLE`
                # False case. `_ensure_checkpointer` raises a precise, helpful
                # error only if/when a caller actually reaches for checkpointing;
                # consumers that never touch it (e.g. the OpenClaw bridge)
                # must not fail to construct `Memory` over this.
                return None

            # Use a separate connection for the checkpointer so its
            # transaction management doesn't conflict with the memory
            # backend's own writes (they may run concurrently from
            # different threads).
            from octop_memory.storage.backends.sqlite import SQLITE_BUSY_TIMEOUT_MS

            with ExitStack() as opening:
                conn = sqlite3.connect(str(self._backend._db_path), check_same_thread=False)
                opening.callback(conn.close)
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
                # The switch changes new writes only. Both formats remain readable.
                compact = os.environ.get("OCTOP_MEMORY_CHECKPOINT_DEDUP", "1") != "0"
                saver = CompactSqliteSaver(conn=conn, compact=compact)
                saver.setup()
                opening.pop_all()
                return saver

        return None

    def _create_postgres_checkpointer(self) -> Any:
        """Build the Postgres saver and its pool. Called on first checkpoint use.

        Returns ``None`` for non-Postgres backends and when
        ``langgraph-checkpoint-postgres`` is not installed; the caller turns
        that into a precise error only if checkpointing was actually needed.
        """
        if not _LANGGRAPH_AVAILABLE:
            return None

        try:
            from octop_memory.storage.backends.postgres import PostgresMemoryBackend
            from octop_memory.storage.backends.postgres_checkpoint import CompatiblePostgresSaver
            from octop_memory.storage.backends.postgres_pool import acquire_pool
        except ImportError:
            return None

        # Narrow rather than duck-type ``_dsn``: reading backend privates without
        # a type check is what let SQLite-only GC run against Postgres.
        backend = self._backend
        if not isinstance(backend, PostgresMemoryBackend):
            return None

        pool = acquire_pool(backend._dsn, purpose="checkpoint", connect_kwargs=backend._connect_kwargs)
        try:
            saver = CompatiblePostgresSaver(pool)

            def initialize() -> None:
                saver.setup()
                try:
                    from octop_memory.pipeline.lifecycle.vacuum import tune_checkpoint_autovacuum

                    with pool.connection() as conn:
                        tune_checkpoint_autovacuum(backend._dsn, connection=conn)
                except DRIVER_ERRORS:  # best-effort, never load-bearing
                    logger.warning("failed to tune checkpoint table autovacuum settings", exc_info=True)

            pool.initialize(initialize)
        except BaseException:
            pool.close()
            raise
        self._checkpointer_pool = pool
        return saver


# ---------------------------------------------------------------------------
# Backend factory
# ---------------------------------------------------------------------------


def _resolve_memory_backend(
    backend_type: str,
    namespace: str,
    config: dict[str, Any],
) -> MemoryBackend:
    """Resolve a backend type string to a MemoryBackend instance."""
    if backend_type == "sqlite":
        from octop_memory.storage.backends.namespace import sqlite_database_path
        from octop_memory.storage.backends.sqlite import SqliteMemoryBackend

        return SqliteMemoryBackend(
            namespace=namespace,
            db_path=sqlite_database_path(config),
        )
    if backend_type == "postgres":
        try:
            from octop_memory.storage.backends.postgres import PostgresMemoryBackend
        except ImportError as exc:
            raise ImportError(
                "PostgresMemoryBackend requires 'octop-memory[postgres]'. "
                "Install with: pip install 'octop-memory[postgres]'"
            ) from exc
        return PostgresMemoryBackend(namespace=namespace, **config)
    raise ValueError(f"Unknown memory backend type: {backend_type!r}. Supported: 'sqlite', 'postgres'")


__all__ = ["Memory"]
