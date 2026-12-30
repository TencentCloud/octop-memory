"""PostgreSQL-based memory backend with tsvector full-text search."""

from __future__ import annotations

import json
import logging
import re
import threading
from collections.abc import Callable, Generator, Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

from octop_memory.domain.datetime import as_utc
from octop_memory.domain.evidence import EVIDENCE_REVIEW_PREFIX
from octop_memory.domain.identity import legacy_type
from octop_memory.domain.raw_search import (
    IMAGE_BLOCK_TYPES,
    IMAGE_PAYLOAD_FIELDS,
    IMAGE_PLACEHOLDERS,
    WINDOW_CHARS,
    index_windows,
)
from octop_memory.domain.retention import OriginInput, RecallOrigin, withdrawal_receipts
from octop_memory.domain.topics import topic_id
from octop_memory.storage.backends import (
    _UNSET,
    LEGACY_BODY_LIMIT,
    RETENTION_PREFIXES,
    CodexReviewEvidence,
    SearchIndexUpgradeRequired,
    _Unset,
    prompt_exclusion_key,
    pruned_origin_key,
    purged_references,
    purged_withdrawals,
    recall_with_origins,
    reply_exclusions,
)
from octop_memory.storage.backends import topics as topic_store
from octop_memory.storage.backends.fts_text import segment_cjk
from octop_memory.storage.backends.namespace import normalize_namespace
from octop_memory.storage.backends.postgres_pool import acquire_pool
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

logger = logging.getLogger(__name__)

# All namespaces share one fixed set of tables inside this schema.
SHARED_SCHEMA = "octop_memory"

# Version the SQL projection and index together so existing indexes stay valid.
_RAW_SEARCH_FUNCTION = f"{SHARED_SCHEMA}.raw_search_text_v1"
_RAW_SEARCH_VECTOR = f"to_tsvector('simple', {_RAW_SEARCH_FUNCTION}(content))"
_RAW_SEARCH_INDEX = "raw_events_text_v1_fts"

# Version of the shared-table layout, stamped into ``meta``. Bump when the
# DDL below changes shape and add a corresponding migration.
SCHEMA_VERSION = "5"

# Arbitrary constant identifying "octop-memory DDL" for pg_advisory_xact_lock,
# so concurrent Memory instances (multiple agents / processes booting at once)
# serialize their CREATE-IF-NOT-EXISTS work instead of racing in pg_catalog.
_DDL_LOCK_KEY = 0x68_6D_65_6D  # "hmem"
_DDL_LOCK_TIMEOUT = "5s"

# Table, indexed vector, and base index name.
_FTS_INDEXES: tuple[tuple[str, str, str], ...] = (
    ("memory_nodes", "content_tsv", "memory_nodes_fts"),
    ("raw_windows", "terms", "raw_windows_fts"),
    ("candidates", "fts_tsv", "candidates_fts"),
    ("atoms", "fts_tsv", "atoms_fts"),
    ("episodes", "fts_tsv", "episodes_fts"),
)

# Parent-before-child for legacy copies. Purge explicitly deletes edges first.
_TABLES = (
    "raw_events",
    "candidates",
    "atoms",
    "atom_topics",
    "memory_nodes",
    "entities",
    "aliases",
    "entity_pages",
    "thread_active_entities",
    "journal",
    "episodes",
    "digests",
)


_INDEX_NAME = re.compile(r"CREATE INDEX IF NOT EXISTS (\w+)")


def _ensure_index(cur: Any, existing: set[str], ddl: str) -> None:
    """Run ``CREATE INDEX IF NOT EXISTS`` only for an index that is missing.

    The statement takes a SHARE lock on the table before it notices the index
    exists, so any uncommitted write there (a long merge, another agent's
    transaction) would stall every later startup past its lock timeout.
    A single-column FTS index already replaced by its namespace-scoped
    ``*_ns`` counterpart also counts as present; recreating it on every
    startup only for ``_scope_fts_indexes_by_namespace`` to drop it again
    was wasted work.
    """
    match = _INDEX_NAME.match(ddl)
    if match is not None and (match.group(1) in existing or f"{match.group(1)}_ns" in existing):
        return
    cur.execute(ddl)


def _rowcount(value: Any) -> int:
    """Normalize DB-API rowcount values for strict typing."""
    return int(value) if value is not None else 0


class PostgresMemoryBackend:
    """Memory backend using PostgreSQL + tsvector/GIN full-text search.

    Multi-agent isolation via a ``namespace`` column on a fixed set of shared
    tables (schema ``octop_memory``) — NOT one schema per agent. Every
    primary key and secondary index is namespace-first, so per-agent lookups
    stay index-driven regardless of how many agents share the database.
    FTS GIN indexes are single-column (tsvector); the planner combines them
    with the namespace-first btree indexes via bitmap-AND.

    Legacy layouts (one schema per namespace, from earlier builds) are
    migrated automatically on first open: rows are copied into the shared
    tables and the old schema is renamed to ``{ns}__old`` as a backup.

    Default DSN: ``postgresql://localhost/octop_memory``.
    """

    def __init__(
        self,
        namespace: str,
        dsn: str = "postgresql://localhost/octop_memory",
        **kwargs: Any,
    ) -> None:
        self._ns = normalize_namespace(namespace)
        self._dsn = dsn
        self._connect_kwargs = dict(kwargs)
        self._conn: Any = None  # only held while an operation/transaction owns it
        self._after_commit: list[Callable[[], None]] = []
        self._in_transaction = False
        self._closed = False
        self._conn_lock = threading.RLock()
        self._booting = True
        self._pool = acquire_pool(dsn, purpose="business", connect_kwargs=kwargs)
        try:
            with self._connection():
                self._init_schema()
                self._migrate_legacy_schema()
                self._migrate_atom_topics()
                self._migrate_pre_rename_schema()
        except BaseException:
            self.close()
            raise
        finally:
            self._booting = False

    def close(self) -> None:
        """Wait for this backend's operation, then release its pool reference."""
        with self._conn_lock:
            if not self._closed:
                self._closed = True
                self._pool.close()

    @contextmanager
    def _connection(self) -> Generator[Any, None, None]:
        """Borrow once per operation; nested calls retain the transaction."""
        with self._conn_lock:
            if self._closed:
                raise psycopg.OperationalError("the memory backend is closed")
            if self._conn is not None:
                yield self._conn
                return
            with self._pool.connection() as conn:
                self._conn = conn
                try:
                    yield conn
                finally:
                    self._conn = None

    def after_commit(self, action: Callable[[], None]) -> None:
        """Run projection work outside the lock and only after an outer transaction commits."""
        with self._conn_lock:
            if self._in_transaction:
                self._after_commit.append(action)
                return
        action()

    @contextmanager
    def transaction(self) -> Generator[None, None, None]:
        """Hold one connection and lock for the complete atomic transaction."""
        with self._connection() as conn:
            if self._in_transaction:
                yield
                return
            with conn.transaction():
                self._in_transaction = True
                try:
                    yield
                finally:
                    self._in_transaction = False
                    actions, self._after_commit = self._after_commit, []
        for action in actions:
            action()

    @contextmanager
    def _cursor(self) -> Generator[Any, None, None]:
        """Finish standalone transactions before returning the connection."""
        with self._connection() as conn:
            if self._in_transaction or self._booting:
                with conn.cursor() as cur:
                    yield cur
            else:
                with conn.transaction(), conn.cursor() as cur:
                    yield cur

    # ------------------------------------------------------------------
    # Schema
    # ------------------------------------------------------------------

    def _init_schema(self) -> None:
        with self._cursor() as cur:
            # A stale reader must fail this bootstrap promptly instead of
            # leaving ``octop run`` apparently hung before uvicorn binds.
            cur.execute(f"SET LOCAL lock_timeout = '{_DDL_LOCK_TIMEOUT}'")
            # Serialize concurrent boot-time DDL across agents/processes.
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (_DDL_LOCK_KEY,))
            cur.execute(f"CREATE SCHEMA IF NOT EXISTS {SHARED_SCHEMA}")
            cur.execute(f"SET search_path TO {SHARED_SCHEMA}, public")
            cur.execute("SELECT indexname FROM pg_indexes WHERE schemaname = %s", (SHARED_SCHEMA,))
            indexes = {str(row["indexname"]) for row in cur.fetchall()}

            cur.execute("""
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                )
            """)
            cur.execute(
                """INSERT INTO meta (key, value) VALUES ('schema_version', %s)
                    ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""",
                (SCHEMA_VERSION,),
            )

            # NOTE: ``parent_id`` deliberately has NO ``ON DELETE CASCADE``.
            # Cascade deletion is implemented at the service layer
            # (``Memory.delete``) so that SQLite and Postgres behave
            # identically — SQLite has no FK cascade. If the reference
            # were CASCADE here, accidental raw DELETEs would silently
            # wipe entire subtrees on Postgres but raise on SQLite.
            # DEFERRABLE so legacy-schema migration can bulk-copy rows in
            # arbitrary order within one transaction.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS memory_nodes (
                    namespace TEXT NOT NULL,
                    id TEXT NOT NULL,
                    parent_id TEXT,
                    level TEXT NOT NULL CHECK (level IN ('root', 'branch', 'leaf')),
                    atom_id TEXT,
                    content TEXT NOT NULL,
                    topic TEXT,
                    conversation_id TEXT,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
                    content_tsv TSVECTOR GENERATED ALWAYS AS (
                        to_tsvector('simple', content) || to_tsvector('simple', COALESCE(topic, ''))
                    ) STORED,
                    PRIMARY KEY (namespace, id),
                    UNIQUE (namespace, atom_id),
                    FOREIGN KEY (namespace, parent_id)
                        REFERENCES memory_nodes (namespace, id)
                        DEFERRABLE INITIALLY IMMEDIATE
                )
            """)
            _ensure_index(
                cur, indexes, "CREATE INDEX IF NOT EXISTS memory_nodes_parent ON memory_nodes(namespace, parent_id)"
            )
            _ensure_index(
                cur, indexes, "CREATE INDEX IF NOT EXISTS memory_nodes_level ON memory_nodes(namespace, level)"
            )
            _ensure_index(
                cur, indexes, "CREATE INDEX IF NOT EXISTS memory_nodes_fts ON memory_nodes USING GIN(content_tsv)"
            )

            cur.execute("SELECT to_regclass(%s) IS NULL AS fresh", (f"{SHARED_SCHEMA}.raw_events",))
            fresh_raw_table = cur.fetchone()["fresh"]
            cur.execute("""
                CREATE TABLE IF NOT EXISTS raw_events (
                    namespace TEXT NOT NULL,
                    id TEXT NOT NULL,
                    host TEXT NOT NULL,
                    session_id TEXT,
                    thread_id TEXT,
                    "user" TEXT,
                    timestamp TIMESTAMPTZ NOT NULL,
                    event_type TEXT NOT NULL,
                    content TEXT NOT NULL,
                    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
                    content_tsv TSVECTOR GENERATED ALWAYS AS (to_tsvector('simple', content)) STORED,
                    PRIMARY KEY (namespace, id)
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS raw_capture_keys (
                    namespace TEXT NOT NULL,
                    capture_key TEXT NOT NULL,
                    raw_id TEXT NOT NULL,
                    policy TEXT,
                    PRIMARY KEY (namespace, capture_key)
                )
            """)
            _ensure_index(
                cur, indexes, "CREATE INDEX IF NOT EXISTS raw_events_time ON raw_events(namespace, timestamp)"
            )
            _ensure_index(
                cur, indexes, "CREATE INDEX IF NOT EXISTS raw_events_session ON raw_events(namespace, session_id)"
            )
            _ensure_index(
                cur, indexes, "CREATE INDEX IF NOT EXISTS raw_events_thread ON raw_events(namespace, thread_id)"
            )
            _ensure_index(cur, indexes, "CREATE INDEX IF NOT EXISTS raw_events_host ON raw_events(namespace, host)")
            _ensure_index(
                cur, indexes, "CREATE INDEX IF NOT EXISTS raw_events_type ON raw_events(namespace, event_type)"
            )
            if fresh_raw_table:
                self._build_raw_search_index(cur)

            # A derived index, never part of legacy data copies or purge counts.
            cur.execute("""
                CREATE TABLE IF NOT EXISTS raw_windows (
                    namespace TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    start_offset INTEGER NOT NULL,
                    span_length INTEGER NOT NULL,
                    terms TSVECTOR NOT NULL,
                    PRIMARY KEY (namespace, event_id, start_offset),
                    FOREIGN KEY (namespace, event_id) REFERENCES raw_events(namespace, id) ON DELETE CASCADE
                )
            """)
            _ensure_index(cur, indexes, "CREATE INDEX IF NOT EXISTS raw_windows_fts ON raw_windows USING GIN(terms)")

            # ----------------------------------------------------------
            # M2: L1 Candidates
            # ----------------------------------------------------------
            cur.execute("""
                CREATE TABLE IF NOT EXISTS candidates (
                    namespace TEXT NOT NULL,
                    id TEXT NOT NULL,
                    raw_event_ids JSONB NOT NULL,
                    candidate_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    title TEXT NOT NULL,
                    assertion TEXT NOT NULL,
                    verbatim_quote TEXT NOT NULL,
                    quote_event_id TEXT NOT NULL,
                    subject_name TEXT NOT NULL,
                    subject_entity_type TEXT NOT NULL,
                    target_entity_id TEXT,
                    confidence TEXT NOT NULL,
                    importance TEXT NOT NULL,
                    recommended_action TEXT NOT NULL,
                    promotion_reason TEXT NOT NULL,
                    extractor_version TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL,
                    decided_at TIMESTAMPTZ,
                    decided_by TEXT,
                    session_id TEXT,
                    payload JSONB NOT NULL DEFAULT '{}'::jsonb,
                    fts_tsv TSVECTOR GENERATED ALWAYS AS (
                        to_tsvector('simple', title || ' ' || assertion || ' ' || verbatim_quote)
                    ) STORED,
                    PRIMARY KEY (namespace, id)
                )
            """)
            _ensure_index(cur, indexes, "CREATE INDEX IF NOT EXISTS candidates_status ON candidates(namespace, status)")
            _ensure_index(
                cur, indexes, "CREATE INDEX IF NOT EXISTS candidates_session ON candidates(namespace, session_id)"
            )
            _ensure_index(
                cur,
                indexes,
                "CREATE INDEX IF NOT EXISTS candidates_target_entity ON candidates(namespace, target_entity_id)",
            )
            _ensure_index(
                cur, indexes, "CREATE INDEX IF NOT EXISTS candidates_created_at ON candidates(namespace, created_at)"
            )
            _ensure_index(cur, indexes, "CREATE INDEX IF NOT EXISTS candidates_fts ON candidates USING GIN(fts_tsv)")

            # ----------------------------------------------------------
            # M2: L2 Atoms
            # ----------------------------------------------------------
            cur.execute("""
                CREATE TABLE IF NOT EXISTS atoms (
                    namespace TEXT NOT NULL,
                    id TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    candidate_id TEXT NOT NULL,
                    raw_event_ids JSONB NOT NULL,
                    assertion TEXT NOT NULL,
                    verbatim_quote TEXT NOT NULL,
                    quote_event_id TEXT NOT NULL,
                    search_terms JSONB NOT NULL,
                    occurred_at TIMESTAMPTZ NOT NULL,
                    confidence TEXT NOT NULL,
                    importance TEXT NOT NULL,
                    superseded_by TEXT,
                    deprecated_at TIMESTAMPTZ,
                    created_at TIMESTAMPTZ NOT NULL,
                    fts_tsv TSVECTOR GENERATED ALWAYS AS (
                        to_tsvector(
                            'simple',
                            assertion || ' ' || verbatim_quote || ' ' ||
                            COALESCE(jsonb_path_query_array(search_terms, '$[*]')::text, '')
                        )
                    ) STORED,
                    PRIMARY KEY (namespace, id)
                )
            """)
            _ensure_index(cur, indexes, "CREATE INDEX IF NOT EXISTS atoms_entity ON atoms(namespace, entity_id)")
            _ensure_index(cur, indexes, "CREATE INDEX IF NOT EXISTS atoms_importance ON atoms(namespace, importance)")
            _ensure_index(cur, indexes, "CREATE INDEX IF NOT EXISTS atoms_created_at ON atoms(namespace, created_at)")
            _ensure_index(cur, indexes, "CREATE INDEX IF NOT EXISTS atoms_occurred_at ON atoms(namespace, occurred_at)")
            _ensure_index(
                cur, indexes, "CREATE INDEX IF NOT EXISTS atoms_superseded ON atoms(namespace, superseded_by)"
            )
            _ensure_index(cur, indexes, "CREATE INDEX IF NOT EXISTS atoms_fts ON atoms USING GIN(fts_tsv)")
            cur.execute("""
                CREATE TABLE IF NOT EXISTS atom_topics (
                    namespace TEXT NOT NULL,
                    atom_id TEXT NOT NULL,
                    topic_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    position INTEGER NOT NULL,
                    PRIMARY KEY (namespace, atom_id, topic_id),
                    FOREIGN KEY (namespace, atom_id) REFERENCES atoms(namespace, id) ON DELETE CASCADE
                )
            """)
            _ensure_index(
                cur,
                indexes,
                "CREATE INDEX IF NOT EXISTS atom_topics_topic ON atom_topics(namespace, topic_id, atom_id)",
            )

            # ----------------------------------------------------------
            # M2: L3 Entities (minimal — no summary; D28)
            # ----------------------------------------------------------
            cur.execute("""
                CREATE TABLE IF NOT EXISTS entities (
                    namespace TEXT NOT NULL,
                    id TEXT NOT NULL,
                    entity_type TEXT NOT NULL,
                    canonical_name TEXT NOT NULL,
                    aliases JSONB NOT NULL DEFAULT '[]'::jsonb,
                    atom_count INTEGER NOT NULL DEFAULT 0,
                    last_promoted_at TIMESTAMPTZ,
                    created_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (namespace, id)
                )
            """)
            _ensure_index(cur, indexes, "CREATE INDEX IF NOT EXISTS entities_type ON entities(namespace, entity_type)")
            _ensure_index(
                cur, indexes, "CREATE INDEX IF NOT EXISTS entities_name ON entities(namespace, LOWER(canonical_name))"
            )

            # ----------------------------------------------------------
            # M2: Aliases (string-normalized lookup)
            # ----------------------------------------------------------
            cur.execute("""
                CREATE TABLE IF NOT EXISTS aliases (
                    namespace TEXT NOT NULL,
                    alias TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    entity_type TEXT NOT NULL,
                    created_by TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (namespace, alias, entity_id)
                )
            """)
            _ensure_index(cur, indexes, "CREATE INDEX IF NOT EXISTS aliases_alias ON aliases(namespace, alias)")
            _ensure_index(cur, indexes, "CREATE INDEX IF NOT EXISTS aliases_entity ON aliases(namespace, entity_id)")

            # ----------------------------------------------------------
            # M3: L3 Entity Pages (long-form summary; D32-D37)
            # ----------------------------------------------------------
            cur.execute("""
                CREATE TABLE IF NOT EXISTS entity_pages (
                    namespace TEXT NOT NULL,
                    id TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    summary_markdown TEXT NOT NULL DEFAULT '',
                    headline TEXT NOT NULL DEFAULT '',
                    topics JSONB NOT NULL DEFAULT '[]'::jsonb,
                    dirty BOOLEAN NOT NULL DEFAULT TRUE,
                    regen_attempt_count INTEGER NOT NULL DEFAULT 0,
                    summary_version INTEGER NOT NULL DEFAULT 0,
                    mutation_version BIGINT NOT NULL DEFAULT 0,
                    last_regen_at TIMESTAMPTZ,
                    last_user_edit_at TIMESTAMPTZ,
                    created_at TIMESTAMPTZ NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (namespace, id),
                    UNIQUE (namespace, entity_id)
                )
            """)
            # Even a no-op ALTER requests ACCESS EXCLUSIVE. Under the
            # initialization advisory lock, only migrate an absent column
            # so an ordinary reader cannot block already-migrated stores.
            cur.execute(
                """SELECT 1 FROM information_schema.columns
                   WHERE table_schema = %s AND table_name = 'entity_pages'
                     AND column_name = 'mutation_version'""",
                (SHARED_SCHEMA,),
            )
            if cur.fetchone() is None:
                cur.execute(
                    "ALTER TABLE entity_pages ADD COLUMN IF NOT EXISTS mutation_version BIGINT NOT NULL DEFAULT 0"
                )
            _ensure_index(
                cur, indexes, "CREATE INDEX IF NOT EXISTS entity_pages_dirty ON entity_pages(namespace, dirty)"
            )
            _ensure_index(
                cur, indexes, "CREATE INDEX IF NOT EXISTS entity_pages_updated ON entity_pages(namespace, updated_at)"
            )
            _ensure_index(
                cur,
                indexes,
                "CREATE INDEX IF NOT EXISTS entity_pages_last_regen ON entity_pages(namespace, last_regen_at)",
            )

            # ----------------------------------------------------------
            # M4: thread active-entity LRU stack (D41a + D41b)
            # ----------------------------------------------------------
            cur.execute("""
                CREATE TABLE IF NOT EXISTS thread_active_entities (
                    namespace TEXT NOT NULL,
                    thread_id TEXT NOT NULL,
                    entity_id TEXT NOT NULL,
                    last_seen_at TIMESTAMPTZ NOT NULL,
                    source TEXT NOT NULL DEFAULT 'recall_hit',
                    PRIMARY KEY (namespace, thread_id, entity_id)
                )
            """)
            _ensure_index(
                cur,
                indexes,
                "CREATE INDEX IF NOT EXISTS thread_active_entities_seen "
                "ON thread_active_entities(namespace, thread_id, last_seen_at DESC)",
            )

            # ----------------------------------------------------------
            # M2: L4 Journal (append-only audit log)
            # ----------------------------------------------------------
            cur.execute("""
                CREATE TABLE IF NOT EXISTS journal (
                    namespace TEXT NOT NULL,
                    id TEXT NOT NULL,
                    timestamp TIMESTAMPTZ NOT NULL,
                    action TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    target_entity_id TEXT,
                    target_atom_id TEXT,
                    target_candidate_id TEXT,
                    before JSONB,
                    after JSONB,
                    note TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (namespace, id)
                )
            """)
            _ensure_index(cur, indexes, "CREATE INDEX IF NOT EXISTS journal_time ON journal(namespace, timestamp)")
            _ensure_index(cur, indexes, "CREATE INDEX IF NOT EXISTS journal_action ON journal(namespace, action)")
            _ensure_index(
                cur, indexes, "CREATE INDEX IF NOT EXISTS journal_target_entity ON journal(namespace, target_entity_id)"
            )
            _ensure_index(
                cur, indexes, "CREATE INDEX IF NOT EXISTS journal_target_atom ON journal(namespace, target_atom_id)"
            )
            _ensure_index(
                cur,
                indexes,
                "CREATE INDEX IF NOT EXISTS journal_target_candidate ON journal(namespace, target_candidate_id)",
            )
            # RISK-026 / ADR-025: journal is the highest-churn shared table
            # (every namespace's extract_run heartbeat + every real mutation
            # lands here); the default autovacuum_vacuum_scale_factor (0.2)
            # waits for dead tuples to reach 20% of table size, which is
            # conservative for a table this active. Loosening it here means
            # autovacuum reclaims journal space sooner on its own — no
            # scheduler needed, unlike the SQLite side of this story. See
            # pipeline/lifecycle/vacuum.py for the equivalent tuning of
            # LangGraph's checkpoint tables (those are third-party-owned,
            # so they can't be tuned from this DDL).
            cur.execute(
                "ALTER TABLE journal SET (autovacuum_vacuum_scale_factor = 0.05, autovacuum_vacuum_cost_delay = 2)"
            )

            # ----------------------------------------------------------
            # M5: L2.5 Episodes (situational/emotional diary layer)
            # ----------------------------------------------------------
            cur.execute("""
                CREATE TABLE IF NOT EXISTS episodes (
                    namespace TEXT NOT NULL,
                    id TEXT NOT NULL,
                    raw_event_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
                    occurred_at TIMESTAMPTZ NOT NULL,
                    summary TEXT NOT NULL,
                    verbatim_quote TEXT NOT NULL,
                    quote_event_id TEXT NOT NULL,
                    emotion TEXT NOT NULL DEFAULT 'neutral',
                    intensity INTEGER NOT NULL DEFAULT 1,
                    people JSONB NOT NULL DEFAULT '[]'::jsonb,
                    topics JSONB NOT NULL DEFAULT '[]'::jsonb,
                    extractor_version TEXT NOT NULL,
                    session_id TEXT,
                    digest_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
                    created_at TIMESTAMPTZ NOT NULL,
                    fts_tsv TSVECTOR GENERATED ALWAYS AS (
                        to_tsvector(
                            'simple',
                            summary || ' ' || verbatim_quote || ' ' ||
                            COALESCE(jsonb_path_query_array(people, '$[*]')::text, '') || ' ' ||
                            COALESCE(jsonb_path_query_array(topics, '$[*]')::text, '')
                        )
                    ) STORED,
                    PRIMARY KEY (namespace, id)
                )
            """)
            _ensure_index(
                cur, indexes, "CREATE INDEX IF NOT EXISTS episodes_occurred ON episodes(namespace, occurred_at)"
            )
            _ensure_index(
                cur, indexes, "CREATE INDEX IF NOT EXISTS episodes_session ON episodes(namespace, session_id)"
            )
            _ensure_index(cur, indexes, "CREATE INDEX IF NOT EXISTS episodes_emotion ON episodes(namespace, emotion)")
            _ensure_index(cur, indexes, "CREATE INDEX IF NOT EXISTS episodes_fts ON episodes USING GIN(fts_tsv)")

            # ----------------------------------------------------------
            # M5: Weekly/monthly digests of episodes
            # ----------------------------------------------------------
            cur.execute("""
                CREATE TABLE IF NOT EXISTS digests (
                    namespace TEXT NOT NULL,
                    id TEXT NOT NULL,
                    period_kind TEXT NOT NULL,
                    period_key TEXT NOT NULL,
                    period_start TIMESTAMPTZ NOT NULL,
                    period_end TIMESTAMPTZ NOT NULL,
                    markdown TEXT NOT NULL,
                    episode_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
                    llm_version TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL,
                    updated_at TIMESTAMPTZ NOT NULL,
                    PRIMARY KEY (namespace, id),
                    UNIQUE (namespace, period_kind, period_key)
                )
            """)
            _ensure_index(cur, indexes, "CREATE INDEX IF NOT EXISTS digests_start ON digests(namespace, period_start)")

            self._scope_fts_indexes_by_namespace(cur)

        self._conn.commit()
        # Session-level: subsequent unqualified table names resolve to the
        # shared schema for this connection's lifetime.
        self._conn.execute(f"SET search_path TO {SHARED_SCHEMA}, public")
        self._conn.commit()

    @staticmethod
    def _raw_search_indexes(cur: Any) -> dict[str, bool]:
        # The projection version is part of each physical index name. Check
        # validity as well so an interrupted external build cannot enable search.
        cur.execute(
            """SELECT c.relname AS name, i.indisvalid AND i.indisready AS ready
               FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
               WHERE i.indrelid = to_regclass(%s)
                 AND i.indexrelid IN (to_regclass(%s), to_regclass(%s))""",
            (
                f"{SHARED_SCHEMA}.raw_events",
                f"{SHARED_SCHEMA}.{_RAW_SEARCH_INDEX}",
                f"{SHARED_SCHEMA}.{_RAW_SEARCH_INDEX}_ns",
            ),
        )
        return {row["name"]: row["ready"] for row in cur.fetchall()}

    def raw_search_index_ready(self) -> bool:
        with self._cursor() as cur:
            return any(self._raw_search_indexes(cur).values())

    def _build_raw_search_index(self, cur: Any) -> None:
        self._ensure_raw_search_function(cur)
        scoped = self._enable_btree_gin()
        name = f"{_RAW_SEARCH_INDEX}_ns" if scoped else _RAW_SEARCH_INDEX
        columns = f"namespace, ({_RAW_SEARCH_VECTOR})" if scoped else f"({_RAW_SEARCH_VECTOR})"
        cur.execute(f"CREATE INDEX {name} ON {SHARED_SCHEMA}.raw_events USING GIN ({columns})")

    def upgrade_search_index(self) -> bool:
        """Build once for the shared raw_events table in a maintenance transaction."""
        with self._cursor() as cur:
            if self._in_transaction:
                raise RuntimeError("Run the index upgrade outside a business transaction")
            cur.execute(f"SET LOCAL lock_timeout = '{_DDL_LOCK_TIMEOUT}'")
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (_DDL_LOCK_KEY,))
            indexes = self._raw_search_indexes(cur)
            if any(indexes.values()):
                return self._backfill_raw_windows(cur)
            for name in indexes:
                cur.execute(sql.SQL("DROP INDEX {}").format(sql.Identifier(SHARED_SCHEMA, name)))
            self._build_raw_search_index(cur)
            self._backfill_raw_windows(cur)
        return True

    @staticmethod
    def _ensure_raw_search_function(cur: Any) -> None:
        """Install the SQL equivalent of raw_search_text for indexed writes."""
        cur.execute("SELECT to_regprocedure(%s) AS projection", (f"{_RAW_SEARCH_FUNCTION}(text)",))
        if cur.fetchone()["projection"] is not None:
            return
        cur.execute(
            sql.SQL(r"""
                CREATE FUNCTION {function_name}(transcript text) RETURNS text
                LANGUAGE plpgsql IMMUTABLE STRICT PARALLEL SAFE SET search_path TO pg_catalog
                AS $raw_search$
                DECLARE
                    line text;
                    trimmed text;
                    block jsonb;
                    kept text[] := ARRAY[]::text[];
                    projected text := btrim(transcript, E' \t\r\n\f\013');
                BEGIN
                    IF strpos(transcript, '{{') <> 0 OR strpos(transcript, chr(10)) <> 0 THEN
                        FOREACH line IN ARRAY string_to_array(transcript, chr(10)) LOOP
                            trimmed := btrim(line, E' \t\r\n\f\013');
                            IF trimmed = ANY({placeholders}::text[]) THEN
                                CONTINUE;
                            END IF;
                            IF left(trimmed, 1) = '{{' AND right(trimmed, 1) = '}}' THEN
                                BEGIN
                                    block := trimmed::jsonb;
                                    IF block->>'type' = ANY({block_types}::text[])
                                        AND block ?| {payload_fields}::text[] THEN
                                        CONTINUE;
                                    END IF;
                                EXCEPTION WHEN data_exception THEN
                                    NULL;  -- Ordinary text can also start and end with braces.
                                END;
                            END IF;
                            kept := array_append(kept, line);
                        END LOOP;
                        projected := btrim(array_to_string(kept, chr(10)), E' \t\r\n\f\013');
                    END IF;
                    IF projected = ANY({placeholders}::text[]) THEN
                        RETURN '';
                    END IF;
                    RETURN projected;
                END;
                $raw_search$
            """).format(
                function_name=sql.Identifier(*_RAW_SEARCH_FUNCTION.split(".")),
                block_types=sql.Literal(list(IMAGE_BLOCK_TYPES)),
                payload_fields=sql.Literal(list(IMAGE_PAYLOAD_FIELDS)),
                placeholders=sql.Literal(list(IMAGE_PLACEHOLDERS)),
            )
        )

    def _scope_fts_indexes_by_namespace(self, cur: Any) -> None:
        """Replace single-column FTS indexes with ``(namespace, tsv)`` ones.

        All namespaces live in one set of tables, and every FTS query filters
        ``namespace = %s``. With a plain ``GIN(tsv)`` index Postgres matches the
        search term across *every* namespace first and only then intersects with
        the namespace filter, so one agent's recall cost grows with the whole
        install's corpus rather than its own.

        A composite ``GIN (namespace, tsv)`` needs the ``btree_gin`` extension.
        It is trusted since PG13, so a database owner can install it without
        superuser; where that still fails (locked-down role, extension not
        shipped) the single-column indexes are left in place and recall keeps
        working — just without namespace scoping.

        Runs under the caller's advisory lock, so concurrent instances cannot
        race the swap.
        """
        legacy_names = {index for _table, _column, index in _FTS_INDEXES}
        scoped_names = {f"{index}_ns" for index in legacy_names}
        cur.execute(
            "SELECT indexname FROM pg_indexes WHERE schemaname = %s AND indexname = ANY(%s)",
            (SHARED_SCHEMA, list(scoped_names | legacy_names)),
        )
        existing = {str(row["indexname"]) for row in cur.fetchall()}
        missing_scoped = scoped_names - existing
        existing_legacy = legacy_names & existing
        if not missing_scoped and not existing_legacy:
            return
        if not self._enable_btree_gin():
            return
        for table, column, legacy_name in _FTS_INDEXES:
            scoped_name = f"{legacy_name}_ns"
            if scoped_name not in existing:
                cur.execute(f"CREATE INDEX IF NOT EXISTS {scoped_name} ON {table} USING GIN (namespace, {column})")
            # Redundant now: every FTS query is namespace-scoped.
            if legacy_name in existing:
                cur.execute(f"DROP INDEX IF EXISTS {legacy_name}")

    def _enable_btree_gin(self) -> bool:
        """Install ``btree_gin``, reporting whether it is usable.

        Wrapped in a savepoint: a privilege error must not abort the schema
        transaction that created the tables.
        """
        try:
            with self._conn.transaction(), self._conn.cursor() as cur:
                cur.execute("CREATE EXTENSION IF NOT EXISTS btree_gin")
        except psycopg.Error:
            logger.info(
                "btree_gin unavailable; keeping namespace-agnostic FTS indexes. "
                "Recall will match search terms across every namespace before "
                "filtering, which costs more as the install grows.",
                exc_info=True,
            )
            return False
        return True

    # ------------------------------------------------------------------
    # Legacy migration (one-schema-per-namespace → shared tables)
    # ------------------------------------------------------------------

    def _legacy_schema_exists(self, cur: Any) -> bool:
        """A per-namespace schema: ``raw_events`` without a ``namespace`` column.

        A table with that column belongs to a shared layout, never to one namespace.
        """
        cur.execute(
            "SELECT 1 FROM information_schema.tables WHERE table_schema = %s AND table_name = 'raw_events'",
            (self._ns,),
        )
        if cur.fetchone() is None:
            return False
        cur.execute(
            """SELECT 1 FROM information_schema.columns
               WHERE table_schema = %s AND table_name = 'raw_events' AND column_name = 'namespace'""",
            (self._ns,),
        )
        return cur.fetchone() is None

    def _legacy_has_uuid_ids(self, cur: Any) -> bool:
        """True when the legacy schema predates TEXT ids (data unusable)."""
        cur.execute(
            """
            SELECT data_type FROM information_schema.columns
            WHERE table_schema = %s AND table_name = 'raw_events' AND column_name = 'id'
            """,
            (self._ns,),
        )
        row = cur.fetchone()
        if row is None:
            return False
        data_type = row["data_type"] if isinstance(row, dict) else row[0]
        return str(data_type).lower() == "uuid"

    def _copyable_columns(self, cur: Any, table: str) -> list[str]:
        """Columns present in BOTH legacy and shared table, minus generated/namespace."""
        cur.execute(
            """
            SELECT column_name FROM information_schema.columns
            WHERE table_schema = %s AND table_name = %s AND is_generated = 'NEVER'
            """,
            (self._ns, table),
        )
        legacy = {r["column_name"] for r in cur.fetchall()}
        cur.execute(
            """
            SELECT column_name FROM information_schema.columns
            WHERE table_schema = %s AND table_name = %s AND is_generated = 'NEVER'
              AND column_name <> 'namespace'
            """,
            (SHARED_SCHEMA, table),
        )
        shared = [r["column_name"] for r in cur.fetchall()]
        return [c for c in shared if c in legacy]

    def _migrate_legacy_schema(self) -> None:
        """Copy rows from a legacy per-namespace schema into the shared tables.

        Runs once: skipped when no legacy schema exists, when the legacy
        layout predates TEXT ids (nothing usable to copy), or when the shared
        tables already hold rows for this namespace. After a successful copy
        the legacy schema is renamed to ``{ns}__old`` as a backup — data is
        never dropped here.
        """
        from octop_memory.storage.backends.postgres_legacy import LEGACY_SCHEMA

        ns = self._ns
        if ns in {SHARED_SCHEMA, LEGACY_SCHEMA}:
            # A namespace named like a shared schema (current or pre-1.0) would
            # make the legacy probe match shared tables themselves — never migrate.
            self._conn.commit()
            return
        with self._cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (_DDL_LOCK_KEY,))
            if not self._legacy_schema_exists(cur):
                self._conn.commit()
                return
            if self._legacy_has_uuid_ids(cur):
                logger.warning(
                    "legacy memory schema %r uses UUID ids (pre-TEXT layout); "
                    "skipping data copy and renaming it out of the way",
                    ns,
                )
                self._rename_legacy_schema(cur)
                self._conn.commit()
                return
            cur.execute("SELECT 1 FROM raw_events WHERE namespace = %s LIMIT 1", (ns,))
            already = cur.fetchone() is not None
            if not already:
                cur.execute("SELECT 1 FROM memory_nodes WHERE namespace = %s LIMIT 1", (ns,))
                already = cur.fetchone() is not None
            if already:
                logger.warning(
                    "shared memory tables already contain rows for namespace %r; "
                    "leaving legacy schema %r untouched (manual reconciliation needed)",
                    ns,
                    ns,
                )
                self._conn.commit()
                return

            cur.execute("SET CONSTRAINTS ALL DEFERRED")
            copied = 0
            for table in _TABLES:
                cur.execute(
                    "SELECT 1 FROM information_schema.tables WHERE table_schema = %s AND table_name = %s",
                    (ns, table),
                )
                if cur.fetchone() is None:
                    continue
                cols = self._copyable_columns(cur, table)
                if not cols:
                    continue
                col_list = ", ".join(f'"{c}"' for c in cols)
                cur.execute(
                    f"INSERT INTO {SHARED_SCHEMA}.{table} (namespace, {col_list}) "
                    f"SELECT %s, {col_list} FROM {ns}.{table}",
                    (ns,),
                )
                copied += _rowcount(cur.rowcount)
            self._rename_legacy_schema(cur)
        self._conn.commit()
        logger.info("migrated legacy memory schema %r into shared tables (%d rows)", ns, copied)

    def _migrate_pre_rename_schema(self) -> None:
        """Copy this namespace from the pre-1.0 ``harness_memory`` schema if still empty.

        Databases without that schema pay one catalog lookup. The copy holds
        only this namespace's lock, and every lock wait in it is bounded, so
        neither other agents nor this one wait indefinitely; a timed-out copy
        is retried on the next open. A failure is logged and rolled back rather than raised: the
        rows stay in the old schema, and the store must still open.
        """
        from octop_memory.storage.backends import postgres_legacy

        with self._cursor() as cur:
            # Rows are filtered by ``namespace``, so namespaces named like either
            # schema are safe here (unlike the per-namespace-schema migration).
            present = postgres_legacy.legacy_present(cur)
        self._conn.commit()
        if not present:
            return
        try:
            # Explicit: with ``autocommit=True`` an implicit transaction would
            # commit each table on its own and release the lock immediately.
            with self._conn.transaction(), self._conn.cursor() as cur:
                postgres_legacy.lock_namespace(cur, self._ns)
                # Our own transaction: bound every lock wait in it (e.g. on a
                # legacy table someone holds), then give up and open anyway.
                cur.execute(f"SET LOCAL lock_timeout = '{postgres_legacy.LOCK_TIMEOUT}'")
                postgres_legacy.auto_migrate(cur, self._ns, _TABLES)
        except psycopg.Error:
            logger.exception("could not migrate namespace %r from the pre-1.0 schema", self._ns)

    def _migrate_atom_topics(self) -> None:
        """Claim just this namespace, streaming explicit leaf links in the same transaction."""
        with self._conn.transaction(), self._conn.cursor() as cur:
            cur.execute(f"SET LOCAL lock_timeout = '{_DDL_LOCK_TIMEOUT}'")
            cur.execute(
                "INSERT INTO meta(key, value) VALUES (%s, '1') ON CONFLICT DO NOTHING RETURNING key",
                (self._meta_key(topic_store.TOPIC_MIGRATION),),
            )
            if cur.fetchone() is None:
                return
            with self._conn.cursor(name="topic_backfill") as leaves:
                leaves.execute(
                    """SELECT n.atom_id, n.topic FROM memory_nodes n
                       JOIN atoms a ON a.namespace = n.namespace AND a.id = n.atom_id
                       WHERE n.namespace = %s AND n.level = 'leaf' AND n.topic IS NOT NULL
                         AND NOT EXISTS (SELECT 1 FROM atom_topics t
                                         WHERE t.namespace = n.namespace AND t.atom_id = n.atom_id)""",
                    (self._ns,),
                )
                while batch := leaves.fetchmany(500):
                    self._insert_atom_topics(
                        cur, [edge for row in batch for edge in topic_store.topic_rows(row["atom_id"], [row["topic"]])]
                    )

    def legacy_schema_status(self) -> dict[str, Any]:
        """Rows of this namespace in the pre-1.0 schema. See :mod:`postgres_legacy`."""
        from octop_memory.storage.backends import postgres_legacy

        with self._cursor() as cur:
            return postgres_legacy.status(cur, self._ns, _TABLES)

    def merge_legacy_schema(self, *, dry_run: bool) -> dict[str, Any]:
        """Merge this namespace's pre-1.0 rows into its current tables in one transaction.

        A dry run only reads and takes no lock.
        """
        from octop_memory.storage.backends import postgres_legacy

        with self.transaction(), self._cursor() as cur:
            if not dry_run:
                postgres_legacy.lock_namespace(cur, self._ns)
            return postgres_legacy.merge(cur, self._ns, _TABLES, dry_run=dry_run)

    def _rename_legacy_schema(self, cur: Any) -> None:
        # PG identifiers cap at 63 bytes; keep room for the suffix.
        backup = f"{self._ns[:56]}__old"
        cur.execute("SELECT 1 FROM information_schema.schemata WHERE schema_name = %s", (backup,))
        if cur.fetchone() is not None:
            logger.warning(
                "backup schema %r already exists; leaving legacy schema %r in place",
                backup,
                self._ns,
            )
            return
        cur.execute(f"ALTER SCHEMA {self._ns} RENAME TO {backup}")

    # ------------------------------------------------------------------
    # Namespace lifecycle
    # ------------------------------------------------------------------

    def purge_namespace(self) -> int:
        """Delete every row belonging to this namespace across all tables.

        Returns the total number of rows deleted. The shared tables and
        other namespaces are untouched.
        """
        from octop_memory.storage.backends import postgres_legacy

        total = 0
        with self.transaction(), self._cursor() as cur:
            # Purging is a decision to discard this namespace's memory, including
            # anything in the pre-1.0 schema: record it so that memory is never
            # copied back on a later open. Recorded even when this role cannot
            # see that schema, since access may be granted later.
            postgres_legacy.lock_namespace(cur, self._ns)
            postgres_legacy.mark_purged(cur, self._ns)
            for prefix in RETENTION_PREFIXES:
                cur.execute("DELETE FROM meta WHERE starts_with(key, %s)", (self._meta_key(prefix),))
                total += _rowcount(cur.rowcount)
            # Delete children first so the return value also counts cascaded links.
            cur.execute("SET CONSTRAINTS ALL DEFERRED")
            for table in ("raw_capture_keys", *reversed(_TABLES)):
                cur.execute(f"DELETE FROM {table} WHERE namespace = %s", (self._ns,))
                total += _rowcount(cur.rowcount)
        return total

    # ------------------------------------------------------------------
    # Memory tree
    # ------------------------------------------------------------------

    def save_node(self, node: MemoryNode) -> None:
        """Strict insert. Re-inserting same id raises ``psycopg.errors.UniqueViolation``."""
        if node.level == "leaf" and node.atom_id is None:
            raise ValueError("leaf nodes must reference an AtomCard via atom_id")
        if node.level != "leaf" and node.atom_id is not None:
            raise ValueError("root and branch nodes cannot reference an AtomCard")
        stored_content = "" if node.level == "leaf" and node.atom_id is not None else node.content
        with self._cursor() as cur:
            cur.execute(
                """INSERT INTO memory_nodes
                    (namespace, id, parent_id, level, atom_id, content, topic, conversation_id,
                     created_at, updated_at, metadata)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    self._ns,
                    node.id,
                    node.parent_id,
                    node.level,
                    node.atom_id,
                    stored_content,
                    node.topic,
                    node.conversation_id,
                    node.created_at,
                    node.updated_at,
                    Jsonb(node.metadata),
                ),
            )

    def get_node(self, node_id: str) -> MemoryNode | None:
        with self._cursor() as cur:
            cur.execute(
                """SELECT n.*, a.assertion AS atom_content
                    FROM memory_nodes n
                    LEFT JOIN atoms a ON a.namespace = n.namespace AND a.id = n.atom_id
                    WHERE n.namespace = %s AND n.id = %s""",
                (self._ns, node_id),
            )
            row = cur.fetchone()
        return self._row_to_node(row) if row else None

    def get_node_by_atom_id(self, atom_id: str) -> MemoryNode | None:
        """Fetch the leaf node that references ``atom_id``, or ``None``."""
        with self._cursor() as cur:
            cur.execute(
                """SELECT n.*, a.assertion AS atom_content
                    FROM memory_nodes n
                    LEFT JOIN atoms a ON a.namespace = n.namespace AND a.id = n.atom_id
                    WHERE n.namespace = %s AND n.atom_id = %s""",
                (self._ns, atom_id),
            )
            row = cur.fetchone()
        return self._row_to_node(row) if row else None

    def get_children(self, parent_id: str | None) -> list[MemoryNode]:
        with self._cursor() as cur:
            if parent_id is None:
                cur.execute(
                    """SELECT n.*, a.assertion AS atom_content
                        FROM memory_nodes n
                        LEFT JOIN atoms a ON a.namespace = n.namespace AND a.id = n.atom_id
                        WHERE n.namespace = %s AND n.parent_id IS NULL""",
                    (self._ns,),
                )
            else:
                cur.execute(
                    """SELECT n.*, a.assertion AS atom_content
                        FROM memory_nodes n
                        LEFT JOIN atoms a ON a.namespace = n.namespace AND a.id = n.atom_id
                        WHERE n.namespace = %s AND n.parent_id = %s""",
                    (self._ns, parent_id),
                )
            rows = cur.fetchall()
        return [self._row_to_node(r) for r in rows]

    def update_node(
        self,
        node_id: str,
        *,
        content: str | None = None,
        topic: str | _Unset | None = _UNSET,
        metadata: dict[str, Any] | _Unset | None = _UNSET,
    ) -> bool:
        """Update mutable fields. ``parent_id`` / ``level`` are immutable here.

        ``metadata`` semantics is **replace** (whole-dict overwrite).
        Returns ``True`` if the node existed and was updated.
        """
        sets: list[str] = []
        params: list[Any] = []
        if content is not None:
            sets.append("content = %s")
            params.append(content)
        if not isinstance(topic, _Unset):
            sets.append("topic = %s")
            params.append(topic)
        if not isinstance(metadata, _Unset):
            sets.append("metadata = %s")
            params.append(Jsonb(metadata or {}))

        with self._cursor() as cur:
            if not sets:
                cur.execute(
                    "SELECT 1 FROM memory_nodes WHERE namespace = %s AND id = %s",
                    (self._ns, node_id),
                )
                return cur.fetchone() is not None

            sets.append("updated_at = %s")
            params.append(datetime.now(UTC))
            params.append(self._ns)
            params.append(node_id)
            cur.execute(
                f"UPDATE memory_nodes SET {', '.join(sets)} WHERE namespace = %s AND id = %s",
                params,
            )
            updated = _rowcount(cur.rowcount) > 0
        return updated

    def delete_node(self, node_id: str, *, cascade: bool = False) -> bool:
        """Delete node. Without ``cascade`` and with children → raises ValueError.

        Cascade is implemented in the service layer here (not via FK
        ``ON DELETE CASCADE``) for parity with SQLite.
        """
        with self._cursor() as cur:
            cur.execute(
                "SELECT 1 FROM memory_nodes WHERE namespace = %s AND id = %s",
                (self._ns, node_id),
            )
            if cur.fetchone() is None:
                return False

            if cascade:
                # Walk subtree iteratively (BFS).
                to_delete: list[str] = []
                frontier: list[str] = [node_id]
                while frontier:
                    cur.execute(
                        "SELECT id FROM memory_nodes WHERE namespace = %s AND parent_id = ANY(%s)",
                        (self._ns, frontier),
                    )
                    child_rows = cur.fetchall()
                    to_delete.extend(frontier)
                    frontier = [str(r["id"]) for r in child_rows]
                cur.execute(
                    "DELETE FROM memory_nodes WHERE namespace = %s AND id = ANY(%s)",
                    (self._ns, to_delete),
                )
            else:
                cur.execute(
                    "SELECT COUNT(*) AS c FROM memory_nodes WHERE namespace = %s AND parent_id = %s",
                    (self._ns, node_id),
                )
                count_row = cur.fetchone()
                child_count = int(count_row["c"]) if count_row is not None else 0
                if child_count > 0:
                    raise ValueError(
                        f"Node {node_id!r} has {child_count} child(ren); pass cascade=True to delete subtree."
                    )
                cur.execute(
                    "DELETE FROM memory_nodes WHERE namespace = %s AND id = %s",
                    (self._ns, node_id),
                )
        return True

    def search_memories(self, query: str, limit: int = 5) -> list[MemoryNode]:
        with self._cursor() as cur:
            cur.execute(
                """SELECT n.*, a.assertion AS atom_content
                    FROM atoms a
                    JOIN memory_nodes n ON n.namespace = a.namespace AND n.atom_id = a.id
                    WHERE a.namespace = %s
                      AND a.fts_tsv @@ plainto_tsquery('simple', %s)
                      AND a.deprecated_at IS NULL
                    ORDER BY ts_rank(a.fts_tsv, plainto_tsquery('simple', %s)) DESC
                    LIMIT %s""",
                (self._ns, query, query, limit),
            )
            rows = cur.fetchall()
        return [self._row_to_node(r) for r in rows]

    def get_tree(self) -> list[MemoryNode]:
        with self._cursor() as cur:
            cur.execute(
                """SELECT n.*, a.assertion AS atom_content
                    FROM memory_nodes n
                    LEFT JOIN atoms a ON a.namespace = n.namespace AND a.id = n.atom_id
                    WHERE n.namespace = %s""",
                (self._ns,),
            )
            rows = cur.fetchall()
        return [self._row_to_node(r) for r in rows]

    # ------------------------------------------------------------------
    # L0 Raw events (M1)
    # ------------------------------------------------------------------

    def save_raw(self, event: RawEvent) -> None:
        """Append a raw event. Strict insert; duplicate id → UniqueViolation."""
        self.save_raw_batch([event])

    def save_raw_batch(self, events: list[RawEvent]) -> None:
        if not events:
            return
        rows = [
            (
                self._ns,
                e.id,
                e.host,
                e.session_id,
                e.thread_id,
                e.user,
                e.timestamp,
                e.event_type,
                e.content,
                Jsonb(e.payload),
            )
            for e in events
        ]
        with self._cursor() as cur:
            cur.executemany(
                """INSERT INTO raw_events
                    (namespace, id, host, session_id, thread_id, "user", timestamp,
                     event_type, content, payload)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                rows,
            )
            self._insert_raw_windows(cur, ((self._ns, e.id, e.content) for e in events))
            self._save_withdrawals(cur, events)

    @staticmethod
    def _insert_raw_windows(cur: Any, rows: Iterator[tuple[str, str, str]]) -> bool:
        records = (
            (namespace, eid, start, len(part), segment_cjk(part))
            for namespace, eid, content in rows
            for start, part in index_windows(content)
        )
        cur.executemany(
            """INSERT INTO raw_windows(namespace, event_id, start_offset, span_length, terms)
               VALUES (%s, %s, %s, %s, to_tsvector('simple', %s))""",
            records,
        )
        return bool(cur.rowcount > 0)

    def _backfill_raw_windows(self, cur: Any) -> bool:
        """Bound memory usage even when upgrading many namespaces in one transaction."""
        updated = False
        cur.execute("LOCK TABLE raw_events IN SHARE MODE")
        with cur.connection.cursor(name="raw_window_backfill") as reader:
            reader.execute(
                """SELECT namespace, id, content FROM raw_events e
                   WHERE length(content) > %s AND NOT EXISTS
                   (SELECT 1 FROM raw_windows w WHERE w.namespace=e.namespace AND w.event_id=e.id)""",
                (WINDOW_CHARS,),
            )
            while batch := reader.fetchmany(64):
                if self._insert_raw_windows(cur, ((r["namespace"], r["id"], r["content"]) for r in batch)):
                    updated = True
        return updated

    def search_raw_windows(self, terms: Sequence[str], *, limit: int) -> list[tuple[str, int, int]]:
        """Use the namespace-scoped GIN index and return projected text offsets."""
        if not terms:
            return []
        with self._cursor() as cur:
            if not any(self._raw_search_indexes(cur).values()):
                return []
            query = " || ".join("phraseto_tsquery('simple', %s)" for _ in terms)
            cur.execute(
                f"""SELECT event_id, start_offset, span_length
                    FROM raw_windows CROSS JOIN (SELECT {query} AS q) AS search
                    WHERE namespace=%s AND terms @@ q
                    ORDER BY ts_rank(terms, q) DESC, event_id, start_offset LIMIT %s""",
                (*map(segment_cjk, terms), self._ns, limit),
            )
            ranked = [(r["event_id"], r["start_offset"], r["span_length"]) for r in cur.fetchall()]
            if ranked:
                cur.execute(
                    f"""SELECT e.id FROM raw_events e CROSS JOIN (SELECT {query} AS q) AS search
                        WHERE e.namespace=%s AND NOT EXISTS
                          (SELECT 1 FROM raw_windows w WHERE w.namespace=e.namespace AND w.event_id=e.id)
                        AND {_RAW_SEARCH_VECTOR} @@ q ORDER BY ts_rank({_RAW_SEARCH_VECTOR}, q) DESC LIMIT %s""",
                    (*terms, self._ns, limit),
                )
                ranked.extend((r["id"], 0, 0) for r in cur.fetchall())
            return ranked

    def _save_withdrawals(self, cur: Any, events: Sequence[RawEvent]) -> None:
        if receipts := withdrawal_receipts(events):
            self._advance_restrictions(cur, receipts)

    def advance_restrictions(self, receipts: list[tuple[str, str]]) -> None:
        with self._cursor() as cur:
            self._advance_restrictions(cur, receipts)

    def _advance_restrictions(self, cur: Any, receipts: list[tuple[str, str]]) -> None:
        cur.executemany(
            "INSERT INTO meta(key,value) VALUES (%s,%s) "
            "ON CONFLICT(key) DO UPDATE SET value=GREATEST(meta.value,EXCLUDED.value)",
            [(self._meta_key(key), stamp) for key, stamp in receipts],
        )

    def claim_capture_keys(
        self, entries: dict[str, str], policy: str | None = None
    ) -> dict[str, tuple[str, str | None]]:
        if not entries:
            return {}
        with self._cursor() as cur:
            cur.execute(
                """INSERT INTO raw_capture_keys (namespace, capture_key, raw_id, policy)
                   SELECT %s, k, v, %s FROM unnest(%s::text[], %s::text[]) AS t(k,v) ORDER BY k
                   ON CONFLICT (namespace, capture_key) DO NOTHING RETURNING capture_key""",
                (self._ns, policy, list(entries), list(entries.values())),
            )
            conflicts = entries.keys() - {row["capture_key"] for row in cur.fetchall()}
            if not conflicts:
                return {}
            cur.execute(
                "SELECT capture_key, raw_id, policy FROM raw_capture_keys "
                "WHERE namespace = %s AND capture_key = ANY(%s)",
                (self._ns, list(conflicts)),
            )
            return {row["capture_key"]: (row["raw_id"], row["policy"]) for row in cur.fetchall()}

    def capture_history_pages(self, user: str, session: str) -> Iterator[list[RawEvent]]:
        with self.transaction(), self._connection() as conn, conn.cursor(name="raw_capture_backfill") as cur:
            cur.execute(
                'SELECT * FROM raw_events WHERE namespace = %s AND "user" = %s AND session_id = %s ORDER BY id',
                (self._ns, user, session),
            )
            while rows := cur.fetchmany(200):
                yield [self._row_to_raw(row) for row in rows]

    def get_raw(self, event_id: str) -> RawEvent | None:
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM raw_events WHERE namespace = %s AND id = %s",
                (self._ns, event_id),
            )
            row = cur.fetchone()
        return self._row_to_raw(row) if row else None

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
        conditions: list[str] = ["namespace = %s"]
        params: list[Any] = [self._ns]
        if host is not None:
            conditions.append("host = %s")
            params.append(host)
        if session_id is not None:
            conditions.append("session_id = %s")
            params.append(session_id)
        if thread_id is not None:
            conditions.append("thread_id = %s")
            params.append(thread_id)
        if user is not None:
            conditions.append('"user" = %s')
            params.append(user)
        if event_type is not None:
            conditions.append("event_type = %s")
            params.append(event_type)
        if after is not None:
            conditions.append("timestamp >= %s")
            params.append(after)
        if before is not None:
            conditions.append("timestamp <= %s")
            params.append(before)

        where = f"WHERE {' AND '.join(conditions)}"
        params.append(limit)

        with self._cursor() as cur:
            cur.execute(
                f"""SELECT * FROM raw_events
                    {where}
                    ORDER BY timestamp DESC
                    LIMIT %s""",
                params,
            )
            rows = cur.fetchall()
        return [self._row_to_raw(r) for r in rows]

    def search_raw(self, query: str, *, limit: int = 10) -> list[RawEvent]:
        """Match and rank projected raw text, returning the original events."""
        with self._cursor() as cur:
            if not any(self._raw_search_indexes(cur).values()):
                raise SearchIndexUpgradeRequired()
            # The simple dictionary keeps continuous Han text as one lexeme.
            # For literal Han phrases, check the same projection as the index.
            # The cheap prefilter avoids decoding unrelated image payloads.
            if re.fullmatch(r"[㐀-鿿]{2,}", query):
                cur.execute(
                    f"""SELECT * FROM raw_events
                        WHERE namespace = %s AND strpos(content, %s) > 0
                          AND strpos({_RAW_SEARCH_FUNCTION}(content), %s) > 0
                        ORDER BY timestamp DESC, id DESC LIMIT %s""",
                    (self._ns, query, query, limit),
                )
            else:
                cur.execute(
                    f"""SELECT * FROM raw_events
                        WHERE namespace = %s
                          AND {_RAW_SEARCH_VECTOR} @@ plainto_tsquery('simple', %s)
                        ORDER BY ts_rank({_RAW_SEARCH_VECTOR}, plainto_tsquery('simple', %s)) DESC
                        LIMIT %s""",
                    (self._ns, query, query, limit),
                )
            rows = cur.fetchall()
        return [self._row_to_raw(r) for r in rows]

    def delete_raw_before(self, before: datetime) -> int:
        with self._cursor() as cur:
            return self._delete_raw_rows(
                cur,
                "WITH victims AS (SELECT namespace,id,event_type FROM raw_events WHERE namespace=%s AND timestamp<%s)",
                (self._ns, before),
            )

    def _delete_raw_rows(self, cur: Any, cte: str, params: Sequence[Any], *, orphan: bool = False) -> int:
        """Preserve reply restrictions before deleting their source user turns."""

        def turns(ids: list[str]) -> Iterator[Any]:
            # Match reply_parent_ids: the largest user ID wins a timestamp tie.
            cur.execute(
                """WITH scopes AS (
                       SELECT DISTINCT host, session_id, thread_id FROM raw_events WHERE namespace=%s AND id=ANY(%s)
                         AND (coalesce(session_id,'') <> '' OR coalesce(thread_id,'') <> '')
                   )
                   SELECT r.id, r.host, r.session_id, r.thread_id, r.event_type, r."user" AS actor,
                          CASE WHEN jsonb_typeof(r.payload->'turn_id')='string'
                               THEN trim(r.payload->>'turn_id') END AS turn_id
                   FROM scopes p JOIN raw_events r
                     ON p.host=r.host AND p.session_id IS NOT DISTINCT FROM r.session_id
                     AND p.thread_id IS NOT DISTINCT FROM r.thread_id
                   WHERE r.namespace=%s AND r.event_type IN ('user_message','assistant_message')
                   ORDER BY r.timestamp, r.event_type DESC, r.id""",
                (self._ns, ids, self._ns),
            )
            yield from cur

        def links(keys: list[str]) -> dict[str, str]:
            names = {self._meta_key(key): key for key in keys}
            cur.execute("SELECT key,value FROM meta WHERE key=ANY(%s)", (list(names),))
            return {names[row["key"]]: row["value"] for row in cur.fetchall()}

        cur.execute(f"{cte} SELECT id,event_type FROM victims", params)
        victims = {row["id"]: row["event_type"] for row in cur.fetchall()}
        cited: set[str] = set()
        if victims and not orphan:
            cur.execute(
                """SELECT quote_event_id,raw_event_ids FROM atoms WHERE namespace=%s
                   UNION ALL SELECT quote_event_id,raw_event_ids FROM candidates WHERE namespace=%s
                   UNION ALL SELECT quote_event_id,raw_event_ids FROM episodes WHERE namespace=%s""",
                (self._ns, self._ns, self._ns),
            )
            cited = purged_references(cur).intersection(victims)
        exclusions = reply_exclusions(self, victims, cited, turns, self.get_raw_events_by_ids, links)
        if exclusions:
            cur.execute(
                """INSERT INTO meta(key,value) SELECT * FROM unnest(%s::text[],%s::text[])
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value WHERE excluded.value = 'withdrawn'""",
                ([self._meta_key(key) for key in exclusions], list(exclusions.values())),
            )
        # Recheck references in the deletion statement. A concurrent writer
        # may have changed the batch; never delete an unchecked user turn.
        cur.execute(
            f"""{cte} DELETE FROM raw_events WHERE (namespace, id) IN
                (SELECT namespace, id FROM victims WHERE id=ANY(%s)) RETURNING id""",
            (*params, list(victims)),
        )
        deleted = _rowcount(cur.rowcount)
        with cur.connection.cursor() as cleanup:
            while batch := cur.fetchmany(512):
                keys = [self._meta_key(prompt_exclusion_key(r["id"])) for r in batch]
                keys.extend(self._meta_key(pruned_origin_key(r["id"])) for r in batch if r["id"] not in cited)
                cleanup.execute("DELETE FROM meta WHERE key=ANY(%s) RETURNING key,value", (keys,))
                if markers := purged_withdrawals(cleanup):
                    cleanup.executemany("INSERT INTO meta(key,value) VALUES (%s,%s) ON CONFLICT DO NOTHING", markers)
        return deleted

    def get_raw_events_by_ids(self, event_ids: list[str]) -> list[RawEvent]:
        """Batch-fetch raw events by a list of IDs (used to obtain occurred_at)."""
        if not event_ids:
            return []
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM raw_events WHERE namespace = %s AND id = ANY(%s)",
                (self._ns, list(event_ids)),
            )
            rows = cur.fetchall()
        return [self._row_to_raw(r) for r in rows]

    # ------------------------------------------------------------------
    # M2 — Candidates
    # ------------------------------------------------------------------

    def find_duplicate_candidate(
        self,
        assertion: str,
        raw_event_ids: list[str],
        subject_name: str | None = None,
        *,
        subject_type: EntityType | None = None,
    ) -> bool:
        """True when a ``promoted`` candidate with identical assertion + subject_name + raw_event_ids already exists.

        Mirrors the SQLite backend: only ``promoted`` rows are considered so
        still-``pending`` duplicates (test scenarios) are not skipped. The
        raw_event_ids set is compared in Python to stay order-insensitive.
        """
        if not raw_event_ids:
            return False
        target_ids = frozenset(raw_event_ids)
        with self._cursor() as cur:
            cur.execute(
                """SELECT raw_event_ids, subject_entity_type FROM candidates
                    WHERE namespace = %s AND assertion = %s AND subject_name = %s
                      AND status = 'promoted'""",
                (self._ns, assertion, subject_name),
            )
            rows = cur.fetchall()
        for row in rows:
            if subject_type is not None and row["subject_entity_type"] != subject_type:
                continue
            existing = self._coerce_jsonb(row["raw_event_ids"])
            if existing and frozenset(existing) == target_ids:
                return True
        return False

    def codex_fact_targets(self, caller: str) -> list[dict[str, Any]]:
        with self._cursor() as cur:
            cur.execute(
                """SELECT c.id AS candidate_id, coalesce(a.id,c.id) AS target_id,
                   c.assertion AS candidate_assertion, coalesce(a.assertion,c.assertion) AS assertion,
                   coalesce(a.raw_event_ids,c.raw_event_ids) AS raw_event_ids,
                   coalesce(a.quote_event_id,c.quote_event_id) AS quote_event_id,
                   coalesce(a.verbatim_quote,c.verbatim_quote) AS verbatim_quote,
               c.payload->>'scope' AS scope,
                   c.payload->>'aspect' AS aspect, c.payload->>'value' AS value, c.status, a.id AS atom_id
            FROM candidates c JOIN raw_events r ON r.id=c.quote_event_id AND r.namespace=c.namespace
            LEFT JOIN atoms a ON a.candidate_id=c.id AND a.namespace=c.namespace
            WHERE c.namespace = %s AND ((r."user"=%s AND r.host='codex') OR (r.host='manual'
                 AND r."user" IS NULL AND r.event_type='manual' AND r.payload->'metadata'->>'caller'=%s))
              AND ((a.id IS NULL AND c.status IN ('pending','needs_review') AND c.promotion_reason NOT LIKE %s)
                OR (a.id IS NOT NULL AND a.deprecated_at IS NULL))
            ORDER BY c.created_at DESC""",
                (self._ns, caller, caller, EVIDENCE_REVIEW_PREFIX + "%"),
            )
            return [dict(row) for row in cur.fetchall()]

    def append_codex_evidence(self, candidate: Candidate, atom: AtomCard | None, event_id: str, quote: str) -> None:
        with self._cursor() as cur:
            if event_id in candidate.raw_event_ids:
                return
            refs = [*candidate.raw_event_ids, event_id]
            quotes = dict(candidate.payload.get("evidence_quotes") or {})
            quotes.setdefault(candidate.quote_event_id, candidate.verbatim_quote)
            quotes[event_id] = quote
            payload = {**candidate.payload, "evidence_quotes": quotes}
            cur.execute(
                "UPDATE candidates SET raw_event_ids=%s, payload=%s WHERE namespace = %s AND id=%s AND status=%s",
                (Jsonb(refs), Jsonb(payload), self._ns, candidate.id, candidate.status),
            )
            if cur.rowcount != 1:
                raise ValueError("candidate was reviewed concurrently")
            if atom is not None:
                atom_refs = list(dict.fromkeys([*atom.raw_event_ids, event_id]))
                cur.execute(
                    "UPDATE atoms SET raw_event_ids=%s WHERE namespace = %s AND id=%s AND deprecated_at IS NULL",
                    (Jsonb(atom_refs), self._ns, atom.id),
                )
                if cur.rowcount != 1:
                    raise ValueError("memory was updated concurrently")

    def pending_codex_targets(self) -> set[str]:
        with self._cursor() as cur:
            cur.execute(
                """SELECT payload->>'codex_target' AS target FROM candidates
                   WHERE namespace=%s AND status='conflict' AND payload->>'codex_target' IS NOT NULL""",
                (self._ns,),
            )
            return {row["target"] for row in cur.fetchall()}

    def retire_codex_draft(self, candidate_id: str, successor: str) -> bool:
        with self._cursor() as cur:
            cur.execute(
                "UPDATE candidates SET status='rejected', promotion_reason=%s, decided_by='rule', decided_at=%s"
                " WHERE namespace = %s AND id=%s AND status IN ('needs_review','pending','conflict')",
                (f"superseded by {successor}", datetime.now(UTC), self._ns, candidate_id),
            )
            return bool(cur.rowcount == 1)

    def save_candidate(self, candidate: Candidate) -> None:
        """Insert a new candidate. Strict insert; duplicate id → UniqueViolation."""
        with self._cursor() as cur:
            cur.execute(
                """INSERT INTO candidates
                    (namespace, id, raw_event_ids, candidate_type, status, title,
                     assertion, verbatim_quote, quote_event_id,
                     subject_name, subject_entity_type, target_entity_id,
                     confidence, importance, recommended_action,
                     promotion_reason, extractor_version,
                     created_at, decided_at, decided_by, session_id, payload)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                            %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (
                    self._ns,
                    candidate.id,
                    Jsonb(candidate.raw_event_ids),
                    candidate.candidate_type,
                    candidate.status,
                    candidate.title,
                    candidate.assertion,
                    candidate.verbatim_quote,
                    candidate.quote_event_id,
                    candidate.subject_name,
                    legacy_type(candidate.subject_entity_type, candidate.subject_is_owner),
                    candidate.target_entity_id,
                    candidate.confidence,
                    candidate.importance,
                    candidate.recommended_action,
                    candidate.promotion_reason,
                    candidate.extractor_version,
                    candidate.created_at,
                    candidate.decided_at,
                    candidate.decided_by,
                    candidate.session_id,
                    Jsonb(candidate.payload),
                ),
            )

    def get_candidate(self, candidate_id: str) -> Candidate | None:
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM candidates WHERE namespace = %s AND id = %s",
                (self._ns, candidate_id),
            )
            row = cur.fetchone()
        return self._row_to_candidate(row) if row else None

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
        conditions: list[str] = ["namespace = %s"]
        params: list[Any] = [self._ns]
        if status is not None:
            conditions.append("status = %s")
            params.append(status)
        if session_id is not None:
            conditions.append("session_id = %s")
            params.append(session_id)
        if target_entity_id is not None:
            conditions.append("target_entity_id = %s")
            params.append(target_entity_id)
        if after is not None:
            conditions.append("created_at >= %s")
            params.append(after)
        if before is not None:
            conditions.append("created_at <= %s")
            params.append(before)

        where = f"WHERE {' AND '.join(conditions)}"
        params.append(limit)

        with self._cursor() as cur:
            cur.execute(
                f"""SELECT * FROM candidates
                    {where}
                    ORDER BY created_at DESC
                    LIMIT %s""",
                params,
            )
            rows = cur.fetchall()
        return [self._row_to_candidate(r) for r in rows]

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
        sets: list[str] = ["status = %s"]
        params: list[Any] = [status]

        if decided_by is not None:
            sets.append("decided_by = %s")
            params.append(decided_by)
        if decided_at is not None:
            sets.append("decided_at = %s")
            params.append(decided_at)
        if not isinstance(target_entity_id, _Unset):
            sets.append("target_entity_id = %s")
            params.append(target_entity_id)
        if promotion_reason is not None:
            sets.append("promotion_reason = %s")
            params.append(promotion_reason)

        params.append(self._ns)
        params.append(candidate_id)

        with self._cursor() as cur:
            cur.execute(
                f"UPDATE candidates SET {', '.join(sets)} WHERE namespace = %s AND id = %s",
                params,
            )
            count = _rowcount(cur.rowcount)
        return count > 0

    def search_candidates(self, query: str, *, limit: int = 10) -> list[Candidate]:
        with self._cursor() as cur:
            cur.execute(
                """SELECT * FROM candidates
                    WHERE namespace = %s
                      AND fts_tsv @@ plainto_tsquery('simple', %s)
                    ORDER BY ts_rank(fts_tsv, plainto_tsquery('simple', %s)) DESC
                    LIMIT %s""",
                (self._ns, query, query, limit),
            )
            rows = cur.fetchall()
        return [self._row_to_candidate(r) for r in rows]

    # ------------------------------------------------------------------
    # M2 — Atoms
    # ------------------------------------------------------------------

    def save_atom(self, atom: AtomCard) -> None:
        with self._cursor() as cur:
            cur.execute(
                """INSERT INTO atoms
                    (namespace, id, entity_id, candidate_id, raw_event_ids,
                     assertion, verbatim_quote, quote_event_id, search_terms,
                     occurred_at, confidence, importance,
                     superseded_by, deprecated_at, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING (
                        SELECT jsonb_build_object(
                            'title', c.title, 'extractor_version', c.extractor_version,
                            'promotion_reason', c.promotion_reason,
                            'topics', CASE WHEN c.payload->'topics' IS NULL THEN NULL
                                           WHEN jsonb_typeof(c.payload->'topics') = 'array' THEN c.payload->'topics'
                                           ELSE '[]'::jsonb END
                        ) FROM candidates c WHERE c.namespace = atoms.namespace AND c.id = atoms.candidate_id
                    ) AS candidate""",
                (
                    self._ns,
                    atom.id,
                    atom.entity_id,
                    atom.candidate_id,
                    Jsonb(atom.raw_event_ids),
                    atom.assertion,
                    atom.verbatim_quote,
                    atom.quote_event_id,
                    Jsonb(atom.search_terms),
                    atom.occurred_at,
                    atom.confidence,
                    atom.importance,
                    atom.superseded_by,
                    atom.deprecated_at,
                    atom.created_at,
                ),
            )
            names = topic_store.candidate_topics(atom, cur.fetchone()["candidate"])
            self._insert_atom_topics(cur, topic_store.topic_rows(atom.id, names))

    def _insert_atom_topics(self, cur: Any, rows: Sequence[tuple[str, str, str, int]]) -> None:
        if rows:
            cur.executemany(
                """INSERT INTO atom_topics(namespace, atom_id, topic_id, name, position)
                   VALUES (%s, %s, %s, %s, %s)""",
                [(self._ns, *row) for row in rows],
            )

    def set_atom_topics(self, atom_id: str, names: Sequence[str]) -> None:
        rows = topic_store.topic_rows(atom_id, names)
        with self._cursor() as cur:
            cur.execute("SELECT 1 FROM atoms WHERE namespace = %s AND id = %s FOR UPDATE", (self._ns, atom_id))
            if not cur.fetchone():
                raise ValueError(f"unknown atom_id {atom_id!r}")
            cur.execute("DELETE FROM atom_topics WHERE namespace = %s AND atom_id = %s", (self._ns, atom_id))
            self._insert_atom_topics(cur, rows)

    def list_topics(self, *, limit: int = 100) -> list[Topic]:
        with self._cursor() as cur:
            cur.execute(
                """SELECT t.topic_id, MIN(t.name COLLATE "C") AS name, COUNT(*) AS atom_count
                   FROM atom_topics t JOIN atoms a ON a.namespace = t.namespace AND a.id = t.atom_id
                   WHERE t.namespace = %s AND a.deprecated_at IS NULL GROUP BY t.topic_id
                   ORDER BY atom_count DESC, name, t.topic_id LIMIT %s""",
                (self._ns, max(0, limit)),
            )
            return topic_store.read_topics(cur)

    def legacy_topic_anchors(self, entity_ids: Sequence[str]) -> set[str]:
        if not entity_ids:
            return set()
        with self._cursor() as cur:
            cur.execute(
                """SELECT DISTINCT e.id AS entity_id, e.canonical_name,
                   CASE WHEN c.extractor_version = 'manual/v1' AND c.promotion_reason = 'Manual Memory.store() write'
                             AND c.subject_entity_type = 'Fact' AND c.target_entity_id = e.id
                             AND c.subject_name = e.canonical_name
                             AND a.search_terms = jsonb_build_array(e.canonical_name, c.title)
                        THEN c.title END AS label
                   FROM entities e JOIN atoms a ON a.namespace = e.namespace AND a.entity_id = e.id
                   LEFT JOIN candidates c ON c.namespace = a.namespace AND c.id = a.candidate_id
                   WHERE e.namespace = %s AND e.entity_type = 'Fact' AND e.id = ANY(%s)""",
                (self._ns, list(entity_ids)),
            )
            return topic_store.legacy_anchors(cur)

    def match_topic_ids(self, ids: Sequence[str]) -> dict[str, str]:
        if not ids:
            return {}
        with self._cursor() as cur:
            cur.execute(
                """SELECT k.topic_id, (
                        SELECT t.name FROM atom_topics t JOIN atoms a ON a.namespace = t.namespace AND a.id = t.atom_id
                        WHERE t.namespace = %s AND t.topic_id = k.topic_id AND a.deprecated_at IS NULL
                        ORDER BY t.atom_id LIMIT 1
                    ) AS name FROM unnest(%s::text[]) AS k(topic_id)""",
                (self._ns, list(dict.fromkeys(ids))),
            )
            return {row["topic_id"]: row["name"] for row in cur if row["name"] is not None}

    def topics_for_atom(self, atom_id: str) -> list[Topic]:
        with self._cursor() as cur:
            cur.execute(
                """SELECT t.topic_id, t.name, COUNT(a.id) AS atom_count
                   FROM atom_topics t
                   JOIN atom_topics s ON s.namespace = t.namespace AND s.topic_id = t.topic_id
                   LEFT JOIN atoms a ON a.namespace = s.namespace AND a.id = s.atom_id AND a.deprecated_at IS NULL
                   WHERE t.namespace = %s AND t.atom_id = %s GROUP BY t.topic_id, t.name, t.position
                   ORDER BY t.position""",
                (self._ns, atom_id),
            )
            return topic_store.read_topics(cur)

    def atom_topic_names(self, *, atom_ids: Sequence[str] | None = None) -> dict[str, list[str]]:
        if atom_ids is not None and not atom_ids:
            return {}
        with self._cursor() as cur:
            where = "AND atom_id = ANY(%s)" if atom_ids is not None else ""
            cur.execute(
                f"SELECT atom_id, name FROM atom_topics WHERE namespace = %s {where} ORDER BY atom_id, position",
                (self._ns, list(atom_ids)) if atom_ids is not None else (self._ns,),
            )
            return topic_store.group_topic_names(cur)

    def atoms_for_topic(self, name: str, *, limit: int = 100) -> list[AtomCard]:
        with self._cursor() as cur:
            cur.execute(
                """SELECT a.* FROM atom_topics t JOIN atoms a ON a.namespace = t.namespace AND a.id = t.atom_id
                   WHERE t.namespace = %s AND t.topic_id = %s AND a.deprecated_at IS NULL
                   ORDER BY a.created_at DESC, a.id DESC LIMIT %s""",
                (self._ns, topic_id(name), max(0, limit)),
            )
            return [self._row_to_atom(row) for row in cur]

    def property_atoms(self, entity_id: str) -> list[tuple[AtomCard, dict[str, Any]]]:
        with self._cursor() as cur:
            cur.execute(
                """SELECT a.*, c.payload AS labels FROM atoms a
                   JOIN candidates c ON c.namespace=a.namespace AND c.id=a.candidate_id AND a.assertion=c.assertion
                   WHERE a.namespace=%s AND a.entity_id=%s AND a.deprecated_at IS NULL
                     AND c.payload->>'scope' IS NOT NULL""",
                (self._ns, entity_id),
            )
            return [(self._row_to_atom(row), row["labels"]) for row in cur.fetchall()]

    def get_atom(self, atom_id: str) -> AtomCard | None:
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM atoms WHERE namespace = %s AND id = %s",
                (self._ns, atom_id),
            )
            row = cur.fetchone()
        return self._row_to_atom(row) if row else None

    def live_atoms_by_id(self, atom_ids: Sequence[str]) -> dict[str, AtomCard]:
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM atoms WHERE namespace = %s AND deprecated_at IS NULL AND id = ANY(%s)",
                (self._ns, list(atom_ids)),
            )
            return {row["id"]: self._row_to_atom(row) for row in cur.fetchall()}

    def uncontested_sources(self, events: list[str], candidates: list[str]) -> bool:
        """A source used by any other draft or retained hold needs review."""
        with self._cursor() as cur:
            cur.execute(
                """SELECT 1 FROM candidates
                   WHERE namespace=%s AND id<>ALL(%s)
                   AND (quote_event_id=ANY(%s) OR raw_event_ids ?| %s) LIMIT 1""",
                (self._ns, candidates, events, events),
            )
            found = cur.fetchone()
        return not found and not any(self.get_meta(prompt_exclusion_key(eid)) for eid in events)

    def blocked_evidence_ids(self, event_ids: Sequence[str]) -> set[str]:
        """Return only matching source IDs, including non-primary references."""
        with self._cursor() as cur:
            keys = [self._meta_key(prompt_exclusion_key(eid)) for eid in event_ids]
            cur.execute(
                """SELECT DISTINCT ref.id FROM (
                       SELECT raw_event_ids, quote_event_id FROM atoms WHERE namespace=%s AND deprecated_at IS NOT NULL
                       UNION ALL
                       SELECT raw_event_ids, quote_event_id FROM candidates WHERE namespace=%s AND status <> 'promoted'
                   ) AS held CROSS JOIN LATERAL
                       jsonb_array_elements_text(held.raw_event_ids || jsonb_build_array(held.quote_event_id)) ref(id)
                   WHERE ref.id=ANY(%s)
                   UNION SELECT req.id FROM unnest(%s::text[],%s::text[]) req(key,id)
                   JOIN meta m ON m.key=req.key""",
                (self._ns, self._ns, list(event_ids), keys, list(event_ids)),
            )
            return {row["id"] for row in cur.fetchall()}

    def reply_parent_ids(self, reply_ids: Sequence[str]) -> dict[str, str]:
        """Resolve the preceding user turn in the same conversation without retrieving text."""
        with self._cursor() as cur:
            cur.execute(
                """SELECT r.id, (SELECT id FROM (
                            SELECT p.id, p.timestamp AS stamp,
                                   CASE WHEN jsonb_typeof(p.payload->'turn_id')='string'
                                        THEN nullif(trim(p.payload->>'turn_id'),'') END AS parent_turn,
                                   CASE WHEN jsonb_typeof(r.payload->'turn_id')='string'
                                        THEN nullif(trim(r.payload->>'turn_id'),'') END AS reply_turn
                            FROM raw_events p
                            WHERE p.namespace=r.namespace AND p.host=r.host
                              AND p.session_id IS NOT DISTINCT FROM r.session_id
                              AND p.thread_id IS NOT DISTINCT FROM r.thread_id
                              AND (p."user"=r."user" OR nullif(p."user",'') IS NULL OR nullif(r."user",'') IS NULL)
                              AND p.event_type='user_message' AND p.timestamp <= r.timestamp
                        ) pairs ORDER BY coalesce(parent_turn=reply_turn,false) DESC,
                            stamp DESC, id DESC LIMIT 1) AS parent
                    FROM unnest(%s::text[], %s::text[]) AS req(id, marker)
                    JOIN raw_events r ON r.id=req.id WHERE r.namespace=%s
                        AND NOT EXISTS (SELECT 1 FROM meta m WHERE m.key=req.marker)
                        AND r.event_type='assistant_message'
                        AND (coalesce(r.session_id,'') <> '' OR coalesce(r.thread_id,'') <> '')""",
                (list(reply_ids), [self._meta_key(pruned_origin_key(eid)) for eid in reply_ids], self._ns),
            )
            return {r["id"]: r["parent"] for r in cur.fetchall() if r["parent"]}

    def recall_origins(self, event_ids: Sequence[str]) -> dict[str, RecallOrigin]:
        # Only inspect direct user controls on already-cited evidence. Never
        # search for raw matches or return bodies from the policy lookup.
        with self._cursor() as cur:

            def lookup(keys: list[str]) -> dict[str, str]:
                names = {self._meta_key(k): k for k in keys}
                cur.execute("SELECT key,value FROM meta WHERE key = ANY(%s)", (list(names),))
                return {names[r["key"]]: r["value"] for r in cur.fetchall()}

            def guarded_texts(ids: list[str], legacy: list[str]) -> dict[str, str]:
                cur.execute(
                    """SELECT id,left(content,%s) AS body FROM raw_events
                       WHERE namespace=%s AND event_type='user_message' AND id=ANY(%s)
                       AND ((id=ANY(%s) AND EXISTS (SELECT 1 FROM meta WHERE starts_with(key,%s)))
                            OR strpos(content,'私人原因')>0 OR strpos(content,'私密原因')>0
                            OR strpos(content,'隐私原因')>0 OR strpos(content,'保密原因')>0
                            OR content ILIKE '%%private reason%%')""",
                    (LEGACY_BODY_LIMIT + 1, self._ns, ids, legacy, self._meta_key("withdrawal/field/v1/")),
                )
                return {r["id"]: r["body"] for r in cur.fetchall()}

            cur.execute(
                'SELECT id,host,"user",session_id,thread_id,timestamp,event_type,'
                "CASE WHEN event_type='user_message' THEN left(content,513) ELSE '' END AS hint, "
                "payload->'speaker' AS speaker, "
                "coalesce(payload->'private_detail_omitted' = 'true'::jsonb, false) AS omitted "
                "FROM raw_events WHERE namespace = %s AND id = ANY(%s)",
                (self._ns, list(event_ids)),
            )
            return recall_with_origins(event_ids, (OriginInput(**row) for row in cur.fetchall()), lookup, guarded_texts)

    def embedding_store_id(self, proposed: str) -> str:
        key = self._meta_key("embedding.store_id")
        with self._cursor() as cur:
            cur.execute("INSERT INTO meta(key,value) VALUES (%s,%s) ON CONFLICT DO NOTHING", (key, proposed))
            cur.execute("SELECT value FROM meta WHERE key=%s", (key,))
            info = cur.connection.info
            return json.dumps([self._ns, info.host, info.port, info.dbname, str(cur.fetchone()["value"])])

    def list_atoms(
        self,
        *,
        entity_id: str | None = None,
        importance: ImportanceLevel | None = None,
        include_deprecated: bool = False,
        limit: int = 100,
    ) -> list[AtomCard]:
        conditions: list[str] = ["namespace = %s"]
        params: list[Any] = [self._ns]
        if entity_id is not None:
            conditions.append("entity_id = %s")
            params.append(entity_id)
        if importance is not None:
            conditions.append("importance = %s")
            params.append(importance)
        if not include_deprecated:
            conditions.append("deprecated_at IS NULL")

        where = f"WHERE {' AND '.join(conditions)}"
        params.append(limit)

        with self._cursor() as cur:
            cur.execute(
                f"""SELECT * FROM atoms
                    {where}
                    ORDER BY created_at DESC
                    LIMIT %s""",
                params,
            )
            rows = cur.fetchall()
        return [self._row_to_atom(r) for r in rows]

    def supersede_atom(
        self,
        old_atom_id: str,
        *,
        new_atom_id: str,
        deprecated_at: datetime,
    ) -> bool:
        with self._cursor() as cur:
            cur.execute(
                """UPDATE atoms
                    SET superseded_by = %s, deprecated_at = %s
                    WHERE namespace = %s AND id = %s AND deprecated_at IS NULL""",
                (new_atom_id, deprecated_at, self._ns, old_atom_id),
            )
            count = _rowcount(cur.rowcount)
        return count > 0

    def deprecate_atom(self, atom_id: str, *, deprecated_at: datetime) -> bool:
        with self._cursor() as cur:
            cur.execute(
                "UPDATE atoms SET deprecated_at = %s WHERE namespace = %s AND id = %s AND deprecated_at IS NULL",
                (deprecated_at, self._ns, atom_id),
            )
            if not cur.rowcount:
                return False
            cur.execute(
                "DELETE FROM memory_nodes WHERE namespace = %s AND level = 'leaf' AND atom_id = %s",
                (self._ns, atom_id),
            )
        return True

    def search_atoms(
        self,
        query: str,
        *,
        include_deprecated: bool = False,
        limit: int = 10,
    ) -> list[AtomCard]:
        deprecation_filter = "" if include_deprecated else "AND deprecated_at IS NULL"
        with self._cursor() as cur:
            cur.execute(
                f"""SELECT * FROM atoms
                    WHERE namespace = %s
                      AND fts_tsv @@ plainto_tsquery('simple', %s)
                      {deprecation_filter}
                    ORDER BY ts_rank(fts_tsv, plainto_tsquery('simple', %s)) DESC
                    LIMIT %s""",
                (self._ns, query, query, limit),
            )
            rows = cur.fetchall()
        return [self._row_to_atom(r) for r in rows]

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
        clauses = ["a.namespace = %s", "a.deprecated_at IS NULL"]
        args: list[object] = [self._ns]
        prepare = join = ""
        match = ""
        han = [term for term in terms if re.search(r"[㐀-鿿]", term)]
        latin = [term for term in terms if term not in han]
        scores: list[str] = []
        prefix: list[object] = []
        if latin:
            # A prepared plan can otherwise rebuild each phrase for every
            # candidate row. Keep the native GIN operator on the column.
            query = " || ".join("phraseto_tsquery('simple', %s)" for _ in latin)
            prepare = f"WITH lexical AS MATERIALIZED (SELECT {query} AS q) "
            join = "CROSS JOIN lexical"
            prefix.extend(latin)
            if not han:
                match = " AND a.fts_tsv @@ lexical.q"
                scores.append("ts_rank(a.fts_tsv, lexical.q)")
            else:
                scores.append("CASE WHEN a.fts_tsv @@ lexical.q THEN ts_rank(a.fts_tsv, lexical.q) ELSE 0 END")
        if han and not latin:
            # A Han match needs multibyte text. ASCII-only rows can skip
            # all literal comparisons, without excluding old or rare facts.
            clauses.append("""(octet_length(a.assertion) <> length(a.assertion)
                OR (a.verbatim_quote <> a.assertion AND octet_length(a.verbatim_quote) <> length(a.verbatim_quote))
                OR a.search_terms <> '[]'::jsonb)""")
        for term in han:
            # PostgreSQL's simple tokenizer retains unsegmented Han runs.
            # Alphanumeric phrases cannot cross JSON string delimiters or
            # escapes. Only complex literals require expanding the JSON array.
            auxiliary = (
                "strpos(a.search_terms::text,%s)>0"
                if term.isalnum()
                else "EXISTS (SELECT 1 FROM jsonb_array_elements_text(a.search_terms) item WHERE strpos(item,%s)>0)"
            )
            scores.append(f"""CASE WHEN strpos(a.assertion,%s)>0
                OR (a.verbatim_quote<>a.assertion AND strpos(a.verbatim_quote,%s)>0)
                OR (a.search_terms<>'[]'::jsonb AND {auxiliary}) THEN {len(term)} ELSE 0 END""")
            prefix.extend((term, term, term))
        if entity_ids:
            clauses.append("a.entity_id = ANY(%s)")
            args.append(list(entity_ids))
        if topic_ids:
            clauses.append("a.id IN (SELECT atom_id FROM atom_topics WHERE namespace = %s AND topic_id = ANY(%s))")
            args.extend((self._ns, list(topic_ids)))
        if start is not None:
            clauses.append("a.occurred_at >= %s")
            args.append(start)
        if end is not None:
            clauses.append("a.occurred_at < %s")
            args.append(end)
        score = " + ".join(scores) if scores else "a.occurred_at"
        select = (
            f"SELECT a.*, {score} AS relevance FROM atoms a {join} WHERE {' AND '.join(clauses)}{match} "
            "ORDER BY relevance DESC, a.id LIMIT %s"
        )
        if han:
            # All matches score above zero. Filtering after Top K avoids
            # evaluating every literal twice on the same row.
            select = f"SELECT * FROM ({select}) ranked WHERE relevance>0 ORDER BY relevance DESC,id"
        with self._cursor() as cur:
            cur.execute(prepare + select, [*prefix, *args, limit])
            rows = cur.fetchall()
            # simple can absorb surrounding Han or full-width punctuation
            # into an identifier. Only retry a missed literal-only probe.
            # Keep the indexed path for ordinary and successful lookups.
            if (
                not rows
                and match
                and len(latin) <= 16
                and all(len(t) <= 96 and re.fullmatch(r"[a-zA-Z0-9_.+-]+", t) and re.search(r"\d", t) for t in latin)
            ):
                values = "|".join(re.escape(t) for t in latin)
                pattern = rf"(?<![a-z0-9_-])(?:{values})(?![a-z0-9_-]|\.[0-9])"
                cur.execute(
                    f"SELECT a.* FROM atoms a WHERE {' AND '.join(clauses)} "
                    "AND octet_length(a.assertion) <> length(a.assertion) "
                    "AND a.assertion ~* %s ORDER BY a.occurred_at DESC, a.id LIMIT %s",
                    [*args, pattern, limit],
                )
                rows = cur.fetchall()
        return [self._row_to_atom(row) for row in rows]

    def search_atoms_by_time_range(
        self,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        entity_id: str | None = None,
        include_deprecated: bool = False,
        limit: int = 50,
    ) -> list[AtomCard]:
        clauses: list[str] = ["namespace = %s"]
        params: list[object] = [self._ns]
        if start is not None:
            clauses.append("occurred_at >= %s")
            params.append(start)
        if end is not None:
            clauses.append("occurred_at <= %s")
            params.append(end)
        if entity_id is not None:
            clauses.append("entity_id = %s")
            params.append(entity_id)
        if not include_deprecated:
            clauses.append("deprecated_at IS NULL")
        where = "WHERE " + " AND ".join(clauses)
        params.append(limit)
        with self._cursor() as cur:
            cur.execute(
                f"""SELECT * FROM atoms
                    {where}
                    ORDER BY occurred_at DESC
                    LIMIT %s""",
                params,
            )
            rows = cur.fetchall()
        return [self._row_to_atom(r) for r in rows]

    def find_atom_by_signature(self, signature: str) -> AtomCard | None:
        """Find the first non-deprecated atom whose assertion signature matches.

        Signatures are compared in Python (via ``normalize_alias``) rather than
        in SQL, mirroring the SQLite backend, so collation differences can't
        cause false mismatches. LIMIT 200 bounds the scan.
        """
        from octop_memory.domain.alias import normalize_alias

        with self._cursor() as cur:
            cur.execute(
                """SELECT * FROM atoms
                    WHERE namespace = %s AND deprecated_at IS NULL
                    ORDER BY created_at ASC
                    LIMIT 200""",
                (self._ns,),
            )
            rows = cur.fetchall()
        for r in rows:
            atom = self._row_to_atom(r)
            if normalize_alias(atom.assertion) == signature:
                return atom
        return None

    def migrate_atoms_to_entity(
        self,
        source_entity_id: str,
        target_entity_id: str,
    ) -> int:
        """Bulk-migrate every non-deprecated atom under the source entity to the target entity, in a single transaction.

        Any atom whose assertion signature collides with an existing keeper
        under the target entity is deprecated (``superseded_by`` -> keeper)
        instead of migrated. Returns the number of atoms actually migrated.
        """
        from octop_memory.domain.alias import normalize_alias

        now = datetime.now(UTC)
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM atoms WHERE namespace = %s AND entity_id = %s AND deprecated_at IS NULL",
                (self._ns, source_entity_id),
            )
            source_atoms = cur.fetchall()
            if not source_atoms:
                return 0
            cur.execute(
                "SELECT * FROM atoms WHERE namespace = %s AND entity_id = %s AND deprecated_at IS NULL",
                (self._ns, target_entity_id),
            )
            target_atoms = cur.fetchall()

        target_sig_map: dict[str, str] = {}
        for r in target_atoms:
            atom = self._row_to_atom(r)
            sig = normalize_alias(atom.assertion)
            if sig and sig not in target_sig_map:
                target_sig_map[sig] = atom.id

        migrated = 0
        with self.transaction(), self._conn.cursor() as cur:
            for r in source_atoms:
                atom = self._row_to_atom(r)
                sig = normalize_alias(atom.assertion)
                if sig and sig in target_sig_map:
                    keeper_id = target_sig_map[sig]
                    topic_store.merge_topics(self, keeper_id, atom.id)
                    cur.execute(
                        """UPDATE atoms SET superseded_by = %s, deprecated_at = %s
                            WHERE namespace = %s AND id = %s""",
                        (keeper_id, now, self._ns, atom.id),
                    )
                else:
                    cur.execute(
                        "UPDATE atoms SET entity_id = %s WHERE namespace = %s AND id = %s",
                        (target_entity_id, self._ns, atom.id),
                    )
                    if sig:
                        target_sig_map[sig] = atom.id
                    migrated += 1
        return migrated

    # ------------------------------------------------------------------
    # M2 — Entities
    # ------------------------------------------------------------------

    def save_entity(self, entity: Entity) -> None:
        with self._cursor() as cur:
            cur.execute(
                """INSERT INTO entities
                    (namespace, id, entity_type, canonical_name, aliases,
                     atom_count, last_promoted_at, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                (
                    self._ns,
                    entity.id,
                    legacy_type(entity.entity_type, entity.is_owner),
                    entity.canonical_name,
                    Jsonb(entity.aliases),
                    entity.atom_count,
                    entity.last_promoted_at,
                    entity.created_at,
                ),
            )

    def get_entity(self, entity_id: str) -> Entity | None:
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM entities WHERE namespace = %s AND id = %s",
                (self._ns, entity_id),
            )
            row = cur.fetchone()
        return self._row_to_entity(row) if row else None

    def find_entity_by_name(
        self,
        canonical_name: str,
        *,
        entity_type: EntityType | None = None,
    ) -> Entity | None:
        with self._cursor() as cur:
            if entity_type is not None:
                cur.execute(
                    """SELECT * FROM entities
                        WHERE namespace = %s
                          AND LOWER(canonical_name) = LOWER(%s) AND entity_type IN (%s, %s)
                        LIMIT 2""",
                    (self._ns, canonical_name, entity_type, legacy_type(entity_type, True)),
                )
            else:
                cur.execute(
                    """SELECT * FROM entities
                        WHERE namespace = %s
                          AND LOWER(canonical_name) = LOWER(%s)
                        LIMIT 2""",
                    (self._ns, canonical_name),
                )
            rows = cur.fetchall()
        return self._row_to_entity(rows[0]) if len(rows) == 1 else None

    def list_entities(
        self,
        *,
        entity_type: EntityType | None = None,
        limit: int = 100,
    ) -> list[Entity]:
        with self._cursor() as cur:
            if entity_type is not None:
                cur.execute(
                    """SELECT * FROM entities
                        WHERE namespace = %s AND entity_type IN (%s, %s)
                        ORDER BY canonical_name
                        LIMIT %s""",
                    (self._ns, entity_type, legacy_type(entity_type, True), limit),
                )
            else:
                cur.execute(
                    """SELECT * FROM entities
                        WHERE namespace = %s
                        ORDER BY canonical_name
                        LIMIT %s""",
                    (self._ns, limit),
                )
            rows = cur.fetchall()
        return [self._row_to_entity(r) for r in rows]

    def bump_entity_atom_count(
        self,
        entity_id: str,
        *,
        delta: int,
        last_promoted_at: datetime | None = None,
    ) -> bool:
        with self._cursor() as cur:
            if last_promoted_at is not None:
                cur.execute(
                    """UPDATE entities
                        SET atom_count = atom_count + %s,
                            last_promoted_at = %s
                        WHERE namespace = %s AND id = %s""",
                    (delta, last_promoted_at, self._ns, entity_id),
                )
            else:
                cur.execute(
                    """UPDATE entities
                        SET atom_count = atom_count + %s
                        WHERE namespace = %s AND id = %s""",
                    (delta, self._ns, entity_id),
                )
            count = _rowcount(cur.rowcount)
        return count > 0

    def update_entity_canonical_name(self, entity_id: str, canonical_name: str) -> bool:
        with self._cursor() as cur:
            cur.execute(
                "UPDATE entities SET canonical_name = %s WHERE namespace = %s AND id = %s",
                (canonical_name, self._ns, entity_id),
            )
            count = _rowcount(cur.rowcount)
        return count > 0

    # ------------------------------------------------------------------
    # M2 — Aliases
    # ------------------------------------------------------------------

    def save_alias(self, alias: Alias) -> None:
        with self._cursor() as cur:
            cur.execute(
                """INSERT INTO aliases
                    (namespace, alias, entity_id, entity_type, created_by, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (namespace, alias, entity_id) DO NOTHING""",
                (
                    self._ns,
                    alias.alias,
                    alias.entity_id,
                    legacy_type(alias.entity_type, alias.is_owner),
                    alias.created_by,
                    alias.created_at,
                ),
            )

    def scan_live_atoms(self, after_id: str, *, limit: int) -> list[AtomCard]:
        with self._cursor() as cur:
            cur.execute(
                """SELECT * FROM atoms WHERE namespace = %s AND id > %s AND deprecated_at IS NULL
                        ORDER BY id LIMIT %s""",
                (self._ns, after_id, limit),
            )
            rows = cur.fetchall()
        return [self._row_to_atom(row) for row in rows]

    def similar_name_candidates(self, entity: Entity, prefix: str, *, limit: int) -> list[Entity]:
        with self._cursor() as cur:
            cur.execute(
                """SELECT * FROM entities WHERE namespace = %s AND entity_type = %s AND id <> %s
                    AND starts_with(lower(canonical_name), %s)
                        ORDER BY lower(canonical_name), id LIMIT %s""",
                (self._ns, legacy_type(entity.entity_type, entity.is_owner), entity.id, prefix, limit),
            )
            rows = cur.fetchall()
        return [self._row_to_entity(row) for row in rows]

    def match_entity_names(self, names: Sequence[str]) -> dict[str, list[Entity]]:
        """Find all owners, including legacy canonical names without alias rows."""
        if not names:
            return {}
        with self._cursor() as cur:
            cur.execute(
                """SELECT a.alias AS matched_name, e.* FROM aliases a JOIN entities e
                       ON (e.namespace, e.id) = (a.namespace, a.entity_id)
                   WHERE a.namespace = %s AND a.alias = ANY(%s)
                   UNION ALL
                   SELECT lower(canonical_name) AS matched_name, e.* FROM entities e
                   WHERE namespace = %s AND lower(canonical_name) = ANY(%s)""",
                (self._ns, list(names), self._ns, list(names)),
            )
            rows = cur.fetchall()
        matches: dict[str, dict[str, Entity]] = {}
        for row in rows:
            entity = self._row_to_entity(row)
            matches.setdefault(row["matched_name"], {})[entity.id] = entity
        return {name: list(owners.values()) for name, owners in matches.items()}

    def find_entity_by_alias(self, alias: str) -> Entity | None:
        with self._cursor() as cur:
            cur.execute(
                """SELECT e.* FROM aliases a
                    JOIN entities e ON e.namespace = a.namespace AND e.id = a.entity_id
                    WHERE a.namespace = %s AND a.alias = %s
                    LIMIT 2""",
                (self._ns, alias),
            )
            rows = cur.fetchall()
        return self._row_to_entity(rows[0]) if len(rows) == 1 else None

    def list_aliases(
        self,
        *,
        entity_id: str | None = None,
        limit: int = 100,
    ) -> list[Alias]:
        with self._cursor() as cur:
            if entity_id is not None:
                cur.execute(
                    """SELECT * FROM aliases
                        WHERE namespace = %s AND entity_id = %s
                        ORDER BY created_at DESC
                        LIMIT %s""",
                    (self._ns, entity_id, limit),
                )
            else:
                cur.execute(
                    """SELECT * FROM aliases
                        WHERE namespace = %s
                        ORDER BY created_at DESC
                        LIMIT %s""",
                    (self._ns, limit),
                )
            rows = cur.fetchall()
        return [self._row_to_alias(r) for r in rows]

    # ------------------------------------------------------------------
    # M3 - Entity Pages (long-form summary; D32-D37)
    # ------------------------------------------------------------------

    def upsert_entity_page(self, page: EntityPage) -> None:
        with self._cursor() as cur:
            cur.execute(
                """INSERT INTO entity_pages
                    (namespace, id, entity_id, summary_markdown, headline, topics,
                     dirty, regen_attempt_count, summary_version,
                     last_regen_at, last_user_edit_at,
                     created_at, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (namespace, entity_id) DO UPDATE SET
                        summary_markdown = EXCLUDED.summary_markdown,
                        headline = EXCLUDED.headline,
                        topics = EXCLUDED.topics,
                        dirty = EXCLUDED.dirty,
                        regen_attempt_count = EXCLUDED.regen_attempt_count,
                        summary_version = EXCLUDED.summary_version,
                        mutation_version = entity_pages.mutation_version + 1,
                        last_regen_at = EXCLUDED.last_regen_at,
                        last_user_edit_at = EXCLUDED.last_user_edit_at,
                        updated_at = EXCLUDED.updated_at
                """,
                (
                    self._ns,
                    page.id,
                    page.entity_id,
                    page.summary_markdown,
                    page.headline,
                    Jsonb(page.topics),
                    page.dirty,
                    page.regen_attempt_count,
                    page.summary_version,
                    page.last_regen_at,
                    page.last_user_edit_at,
                    page.created_at,
                    page.updated_at,
                ),
            )

    def get_entity_page(self, entity_id: str) -> EntityPage | None:
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM entity_pages WHERE namespace = %s AND entity_id = %s",
                (self._ns, entity_id),
            )
            row = cur.fetchone()
        return self._row_to_entity_page(row) if row else None

    def latest_codex_review_evidence(self, caller: str | None = None) -> CodexReviewEvidence | None:
        with self._cursor() as cur:
            cur.execute(
                """
                WITH latest AS (
                    SELECT namespace, id AS event_id, timestamp, session_id, "user" AS caller,
                           payload->>'turn_id' AS turn_id, payload->>'source_model' AS model
                    FROM raw_events
                    WHERE namespace = %s AND host = 'codex' AND event_type = 'user_message'
                      AND (%s::text IS NULL OR "user" = %s)
                      AND session_id IS NOT NULL AND "user" IS NOT NULL AND payload->>'turn_id' != ''
                      AND (payload->>'codex_review' = 'true' OR payload->>'source_model' != '')
                      AND payload->>'content_redacted' IS DISTINCT FROM 'true'
                    ORDER BY timestamp DESC, id DESC LIMIT 1
                )
                SELECT event_id, timestamp, session_id, caller, turn_id, model, (
                    SELECT count(*) FROM candidates c JOIN raw_events r
                      ON r.namespace = c.namespace AND r.id = c.quote_event_id
                    WHERE c.namespace = latest.namespace AND c.extractor_version IN ('host-quote/v1', 'host-facts/v2')
                      AND c.session_id = latest.session_id AND r.session_id = latest.session_id
                      AND r."user" = latest.caller AND r.host = 'codex' AND r.payload->>'turn_id' = latest.turn_id
                ) AS proposals FROM latest
            """,
                (self._ns, caller, caller),
            )
            row = cur.fetchone()
        if row is None:
            return None
        return CodexReviewEvidence(**{**row, "timestamp": as_utc(row["timestamp"])})

    def advance_codex_review_cursor(self, cursor: str) -> None:
        with self._cursor() as cur:
            cur.execute(
                """INSERT INTO meta (key, value) VALUES (%s, %s)
                   ON CONFLICT(key) DO UPDATE SET value = EXCLUDED.value
                   WHERE EXCLUDED.value COLLATE "C" > meta.value COLLATE "C" """,
                (self._meta_key("codex_review_finished"), cursor),
            )

    def count_stats(self) -> dict[str, int]:
        out: dict[str, int] = {}
        with self._cursor() as cur:
            for key, sql in (
                ("raw_events", "SELECT COUNT(*) AS c FROM raw_events WHERE namespace = %s"),
                ("atoms", "SELECT COUNT(*) AS c FROM atoms WHERE namespace = %s"),
                ("entities", "SELECT COUNT(*) AS c FROM entities WHERE namespace = %s"),
                (
                    "dirty_pages",
                    "SELECT COUNT(*) AS c FROM entity_pages WHERE namespace = %s AND dirty = TRUE",
                ),
            ):
                cur.execute(sql, (self._ns,))
                row = cur.fetchone()
                # dict_row factory: COUNT comes back keyed, not positional.
                out[key] = int(row["c"]) if row else 0
        return out

    def list_dirty_entity_pages(self, *, limit: int = 50) -> list[EntityPage]:
        with self._cursor() as cur:
            cur.execute(
                """SELECT * FROM entity_pages
                    WHERE namespace = %s AND dirty = TRUE
                    ORDER BY (last_regen_at IS NULL) DESC,
                             last_regen_at ASC NULLS FIRST,
                             updated_at ASC
                    LIMIT %s""",
                (self._ns, limit),
            )
            rows = cur.fetchall()
        return [self._row_to_entity_page(r) for r in rows]

    def mark_entity_page_dirty(self, entity_id: str, *, when: datetime) -> None:
        with self._cursor() as cur:
            cur.execute(
                """INSERT INTO entity_pages
                        (namespace, id, entity_id, summary_markdown, headline, topics,
                         dirty, regen_attempt_count, summary_version,
                         last_regen_at, last_user_edit_at,
                         created_at, updated_at)
                        VALUES (%s, %s, %s, '', '', %s, TRUE, 0, 0, NULL, NULL, %s, %s)
                        ON CONFLICT (namespace, entity_id) DO UPDATE SET
                            dirty = TRUE,
                            mutation_version = entity_pages.mutation_version + 1,
                            updated_at = EXCLUDED.updated_at
                    """,
                (self._ns, f"page_{entity_id}", entity_id, Jsonb([]), when, when),
            )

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
        with self._cursor() as cur:
            cur.execute(
                """UPDATE entity_pages
                    SET summary_markdown = %s,
                        headline = %s,
                        topics = %s,
                        dirty = FALSE,
                        regen_attempt_count = 0,
                        summary_version = summary_version + 1,
                        mutation_version = mutation_version + 1,
                        last_regen_at = %s,
                        updated_at = %s
                    WHERE namespace = %s AND entity_id = %s
                      AND (%s::bigint IS NULL OR mutation_version = %s)""",
                (
                    summary_markdown,
                    headline,
                    Jsonb(topics),
                    when,
                    when,
                    self._ns,
                    entity_id,
                    expected_mutation_version,
                    expected_mutation_version,
                ),
            )
            count = _rowcount(cur.rowcount)
        return count > 0

    def record_entity_page_regen_failure(
        self,
        entity_id: str,
        *,
        when: datetime,
        expected_mutation_version: int | None = None,
    ) -> bool:
        with self._cursor() as cur:
            cur.execute(
                """UPDATE entity_pages
                    SET regen_attempt_count = regen_attempt_count + 1,
                        dirty = TRUE,
                        updated_at = %s
                    WHERE namespace = %s AND entity_id = %s
                      AND (%s::bigint IS NULL OR mutation_version = %s)""",
                (when, self._ns, entity_id, expected_mutation_version, expected_mutation_version),
            )
            count = _rowcount(cur.rowcount)
        return count > 0

    def apply_entity_page_user_edit(
        self,
        entity_id: str,
        *,
        summary_markdown: str,
        when: datetime,
    ) -> bool:
        with self._cursor() as cur:
            cur.execute(
                """UPDATE entity_pages
                    SET summary_markdown = %s,
                        summary_version = summary_version + 1,
                        mutation_version = mutation_version + 1,
                        last_user_edit_at = %s,
                        updated_at = %s
                    WHERE namespace = %s AND entity_id = %s""",
                (summary_markdown, when, when, self._ns, entity_id),
            )
            count = _rowcount(cur.rowcount)
        return count > 0

    # ------------------------------------------------------------------
    # M4 — Thread Active-Entity Stack (D41a + D41b)
    # ------------------------------------------------------------------

    def upsert_active_entity(self, record: ActiveEntity) -> None:
        with self._cursor() as cur:
            cur.execute(
                """INSERT INTO thread_active_entities
                    (namespace, thread_id, entity_id, last_seen_at, source)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (namespace, thread_id, entity_id) DO UPDATE SET
                        last_seen_at = EXCLUDED.last_seen_at,
                        source = EXCLUDED.source
                """,
                (
                    self._ns,
                    record.thread_id,
                    record.entity_id,
                    record.last_seen_at,
                    record.source,
                ),
            )

    def list_active_entities(
        self,
        thread_id: str,
        *,
        limit: int = 5,
    ) -> list[ActiveEntity]:
        with self._cursor() as cur:
            cur.execute(
                """SELECT thread_id, entity_id, last_seen_at, source
                    FROM thread_active_entities
                    WHERE namespace = %s AND thread_id = %s
                    ORDER BY last_seen_at DESC
                    LIMIT %s""",
                (self._ns, thread_id, limit),
            )
            rows = cur.fetchall()
        return [self._row_to_active_entity(r) for r in rows]

    def evict_active_entities(
        self,
        thread_id: str,
        *,
        keep: int = 5,
    ) -> int:
        with self._cursor() as cur:
            cur.execute(
                """DELETE FROM thread_active_entities
                    WHERE namespace = %s AND thread_id = %s
                      AND entity_id NOT IN (
                        SELECT entity_id FROM thread_active_entities
                        WHERE namespace = %s AND thread_id = %s
                        ORDER BY last_seen_at DESC
                        LIMIT %s
                      )""",
                (self._ns, thread_id, self._ns, thread_id, keep),
            )
            count = _rowcount(cur.rowcount)
        return count

    @staticmethod
    def _row_to_active_entity(row: dict[str, Any]) -> ActiveEntity:
        return ActiveEntity(
            thread_id=str(row["thread_id"]),
            entity_id=str(row["entity_id"]),
            last_seen_at=row["last_seen_at"],
            source=row.get("source") or "recall_hit",
        )

    # ------------------------------------------------------------------
    # M2 — Journal
    # ------------------------------------------------------------------

    def append_journal(self, entry: JournalEntry) -> None:
        duplicate = "ON CONFLICT (namespace,id) DO NOTHING" if entry.action == "entity_review" else ""
        with self._cursor() as cur:
            cur.execute(
                f"""INSERT INTO journal
                    (namespace, id, timestamp, action, actor,
                     target_entity_id, target_atom_id, target_candidate_id,
                     before, after, note)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) {duplicate}""",
                (
                    self._ns,
                    entry.id,
                    entry.timestamp,
                    entry.action,
                    entry.actor,
                    entry.target_entity_id,
                    entry.target_atom_id,
                    entry.target_candidate_id,
                    Jsonb(entry.before) if entry.before is not None else None,
                    Jsonb(entry.after) if entry.after is not None else None,
                    entry.note,
                ),
            )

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
        conditions: list[str] = ["namespace = %s"]
        params: list[Any] = [self._ns]
        if action is not None:
            conditions.append("action = %s")
            params.append(action)
        if target_entity_id is not None:
            conditions.append("target_entity_id = %s")
            params.append(target_entity_id)
        if target_atom_id is not None:
            conditions.append("target_atom_id = %s")
            params.append(target_atom_id)
        if target_candidate_id is not None:
            conditions.append("target_candidate_id = %s")
            params.append(target_candidate_id)
        if after is not None:
            conditions.append("timestamp >= %s")
            params.append(after)
        if before is not None:
            conditions.append("timestamp <= %s")
            params.append(before)

        where = f"WHERE {' AND '.join(conditions)}"
        params.append(limit)

        with self._cursor() as cur:
            cur.execute(
                f"""SELECT * FROM journal
                    {where}
                    ORDER BY timestamp DESC
                    LIMIT %s""",
                params,
            )
            rows = cur.fetchall()
        return [self._row_to_journal(r) for r in rows]

    def delete_journal(
        self,
        *,
        actions: Sequence[str],
        before: datetime,
        limit: int,
        dry_run: bool = False,
    ) -> int:
        if not actions or limit < 1:
            return 0
        params = (self._ns, as_utc(before), list(actions), limit)
        subquery = """
            SELECT namespace, id FROM journal
            WHERE namespace = %s AND timestamp < %s AND action = ANY(%s)
            ORDER BY timestamp ASC
            LIMIT %s
        """
        with self._cursor() as cur:
            if dry_run:
                cur.execute(f"SELECT COUNT(*) AS n FROM ({subquery}) sub", params)
                row = cur.fetchone()
                return int(row["n"]) if row else 0
            cur.execute(
                f"DELETE FROM journal WHERE (namespace, id) IN ({subquery})",
                params,
            )
            deleted = int(cur.rowcount)
        return deleted

    def delete_rejected_candidates(
        self,
        *,
        before: datetime,
        limit: int,
        dry_run: bool = False,
    ) -> int:
        if limit < 1:
            return 0
        params = (self._ns, as_utc(before), limit)
        subquery = """
            SELECT namespace, id FROM candidates
            WHERE namespace = %s
              AND status = 'rejected'
              AND decided_at IS NOT NULL
              AND decided_at < %s
            ORDER BY decided_at ASC, id ASC
            LIMIT %s
        """
        with self._cursor() as cur:
            if dry_run:
                cur.execute(f"SELECT COUNT(*) AS n FROM ({subquery}) sub", params)
                row = cur.fetchone()
                return int(row["n"]) if row else 0
            cur.execute(
                f"DELETE FROM candidates WHERE (namespace, id) IN ({subquery}) RETURNING raw_event_ids, quote_event_id",
                params,
            )
            return self._preserve_prompt_exclusions(cur)

    def _preserve_prompt_exclusions(self, cur: Any) -> int:
        """A purged rejection or retirement must not accidentally enable a raw quotation."""
        deleted = _rowcount(cur.rowcount)
        refs = sorted(purged_references(cur))
        if refs:
            keys = [self._meta_key(prompt_exclusion_key(eid)) for eid in refs]
            cur.execute(
                """INSERT INTO meta(key, value)
                   SELECT req.key, '1' FROM unnest(%s::text[],%s::text[]) req(key,id)
                   JOIN raw_events r ON r.id=req.id AND r.namespace=%s ON CONFLICT DO NOTHING""",
                (keys, refs, self._ns),
            )
        return deleted

    def delete_deprecated_atoms(
        self,
        *,
        before: datetime,
        limit: int,
        dry_run: bool = False,
    ) -> int:
        if limit < 1:
            return 0
        params = (self._ns, as_utc(before), limit)
        subquery = """
            SELECT namespace, id FROM atoms
            WHERE namespace = %s
              AND deprecated_at IS NOT NULL
              AND deprecated_at < %s
            ORDER BY deprecated_at ASC, id ASC
            LIMIT %s
        """
        with self._cursor() as cur:
            if dry_run:
                cur.execute(f"SELECT COUNT(*) AS n FROM ({subquery}) sub", params)
                row = cur.fetchone()
                return int(row["n"]) if row else 0
            cur.execute(
                f"""WITH purged AS (
                        DELETE FROM atoms WHERE (namespace, id) IN ({subquery})
                        RETURNING namespace, id, entity_id, raw_event_ids, quote_event_id
                    ), unlinked AS (
                        DELETE FROM memory_nodes n USING purged p
                        WHERE n.namespace = p.namespace AND n.level = 'leaf' AND n.atom_id = p.id
                    ), stale_pages AS (
                        UPDATE entity_pages p SET dirty=TRUE, mutation_version=p.mutation_version+1,
                                                  updated_at=CURRENT_TIMESTAMP
                        WHERE (p.namespace, p.entity_id) IN (SELECT namespace, entity_id FROM purged)
                          AND NOT EXISTS (SELECT 1 FROM meta WHERE key=%s || p.entity_id AND value <> '')
                    )
                    SELECT raw_event_ids, quote_event_id FROM purged""",
                (*params, self._meta_key("page_sources/v1/")),
            )
            return self._preserve_prompt_exclusions(cur)

    def delete_stale_atom_leaves(self, *, limit: int, dry_run: bool = False) -> int:
        victims = """
            SELECT n.namespace, n.id FROM memory_nodes n
            WHERE n.namespace = %s AND n.level = 'leaf' AND n.atom_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM atoms a
                WHERE a.namespace = n.namespace AND a.id = n.atom_id AND a.deprecated_at IS NULL
            ) ORDER BY n.id LIMIT %s
        """
        params = (self._ns, max(0, limit))
        with self._cursor() as cur:
            if dry_run:
                cur.execute(f"SELECT COUNT(*) AS n FROM ({victims}) victims", params)
                return int(cur.fetchone()["n"])
            cur.execute(f"DELETE FROM memory_nodes WHERE (namespace, id) IN ({victims})", params)
            return int(cur.rowcount)

    def delete_orphan_raw_events(
        self,
        *,
        before: datetime,
        limit: int,
        dry_run: bool = False,
    ) -> int:
        if limit < 1:
            return 0
        cutoff = as_utc(before)
        params = (self._ns, self._ns, self._ns, self._ns, cutoff, limit)
        cte = """
            WITH citations AS (
                SELECT quote_event_id, raw_event_ids FROM atoms WHERE namespace = %s
                UNION ALL SELECT quote_event_id, raw_event_ids FROM candidates WHERE namespace = %s
                UNION ALL SELECT quote_event_id, raw_event_ids FROM episodes WHERE namespace = %s
            ), referenced AS (
                SELECT quote_event_id AS raw_id FROM citations WHERE quote_event_id IS NOT NULL
                UNION SELECT elem FROM citations, LATERAL jsonb_array_elements_text(
                    CASE WHEN jsonb_typeof(raw_event_ids) = 'array' THEN raw_event_ids ELSE '[]'::jsonb END
                ) AS elem
            ),
            victims AS (
                SELECT r.namespace, r.id, r.event_type
                FROM raw_events r
                WHERE r.namespace = %s
                  AND r.timestamp < %s
                  AND NOT EXISTS (SELECT 1 FROM referenced ref WHERE ref.raw_id = r.id)
                ORDER BY r.timestamp ASC, r.id ASC
                LIMIT %s
            )
        """
        with self._cursor() as cur:
            cur.execute(
                "SELECT 1 FROM raw_events WHERE namespace = %s AND timestamp < %s LIMIT 1",
                (self._ns, cutoff),
            )
            if cur.fetchone() is None:
                return 0
            if dry_run:
                cur.execute(f"{cte} SELECT COUNT(*) AS n FROM victims", params)
                row = cur.fetchone()
                return int(row["n"]) if row else 0
            return self._delete_raw_rows(cur, cte, params, orphan=True)

    def _meta_key(self, key: str) -> str:
        return f"{self._ns}:{key}"

    def role_cutoffs(self, keys: list[str]) -> dict[str, str]:
        names = {self._meta_key(k): k for k in keys}
        with self._cursor() as cur:
            cur.execute("SELECT key,value FROM meta WHERE key = ANY(%s)", (list(names),))
            return {names[r["key"]]: r["value"] for r in cur.fetchall()}

    def migration_receipts(self) -> dict[str, str]:
        """Strip this namespace's prefix before exporting portable opaque receipts."""
        with self._cursor() as cur:
            cur.execute(
                "SELECT key,value FROM meta WHERE starts_with(key, %s) AND ("
                + " OR ".join("starts_with(key, %s)" for _ in RETENTION_PREFIXES)
                + ")",
                (self._meta_key(""), *(self._meta_key(prefix) for prefix in RETENTION_PREFIXES)),
            )
            return {row["key"].removeprefix(self._meta_key("")): row["value"] for row in cur.fetchall()}

    def get_meta(self, key: str) -> str | None:
        with self._cursor() as cur:
            cur.execute("SELECT value FROM meta WHERE key = %s", (self._meta_key(key),))
            row = cur.fetchone()
        return str(row["value"]) if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._cursor() as cur:
            cur.execute(
                """INSERT INTO meta (key, value) VALUES (%s, %s)
                   ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value""",
                (self._meta_key(key), value),
            )

    # ------------------------------------------------------------------
    # M5 — Episodes (L2.5 diary layer)
    # ------------------------------------------------------------------

    def save_episode(self, episode: Episode) -> None:
        with self._cursor() as cur:
            cur.execute(
                """INSERT INTO episodes
                    (namespace, id, raw_event_ids, occurred_at, summary, verbatim_quote,
                     quote_event_id, emotion, intensity, people, topics,
                     extractor_version, session_id, digest_ids, created_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (
                    self._ns,
                    episode.id,
                    Jsonb(episode.raw_event_ids),
                    as_utc(episode.occurred_at),
                    episode.summary,
                    episode.verbatim_quote,
                    episode.quote_event_id,
                    episode.emotion,
                    int(episode.intensity),
                    Jsonb(episode.people),
                    Jsonb(episode.topics),
                    episode.extractor_version,
                    episode.session_id,
                    Jsonb(episode.digest_ids),
                    as_utc(episode.created_at),
                ),
            )

    def get_episode(self, episode_id: str) -> Episode | None:
        with self._cursor() as cur:
            cur.execute(
                "SELECT * FROM episodes WHERE namespace = %s AND id = %s",
                (self._ns, episode_id),
            )
            row = cur.fetchone()
        return self._row_to_episode(row) if row else None

    def list_episodes(
        self,
        *,
        session_id: str | None = None,
        emotion: str | None = None,
        after: datetime | None = None,
        before: datetime | None = None,
        limit: int = 100,
    ) -> list[Episode]:
        conditions: list[str] = ["namespace = %s"]
        params: list[Any] = [self._ns]
        if session_id is not None:
            conditions.append("session_id = %s")
            params.append(session_id)
        if emotion is not None:
            conditions.append("emotion = %s")
            params.append(emotion)
        if after is not None:
            conditions.append("occurred_at >= %s")
            params.append(as_utc(after))
        if before is not None:
            conditions.append("occurred_at < %s")
            params.append(as_utc(before))

        where = f"WHERE {' AND '.join(conditions)}"
        params.append(limit)

        with self._cursor() as cur:
            cur.execute(
                f"""SELECT * FROM episodes
                    {where}
                    ORDER BY occurred_at DESC
                    LIMIT %s""",
                params,
            )
            rows = cur.fetchall()
        return [self._row_to_episode(r) for r in rows]

    def search_episodes(self, query: str, *, limit: int = 10) -> list[Episode]:
        """FTS over summary + verbatim_quote + people + topics."""
        with self._cursor() as cur:
            # The simple dictionary keeps a whole unspaced Han sentence as one
            # lexeme. Match individual Han search terms literally, as for atoms.
            if re.fullmatch(r"[㐀-鿿]+", query):
                cur.execute(
                    """SELECT * FROM episodes
                        WHERE namespace = %s AND (
                            strpos(summary, %s) > 0 OR strpos(verbatim_quote, %s) > 0
                            OR strpos(people::text, %s) > 0 OR strpos(topics::text, %s) > 0
                        )
                        ORDER BY occurred_at DESC, id LIMIT %s""",
                    (self._ns, query, query, query, query, limit),
                )
                return [self._row_to_episode(r) for r in cur.fetchall()]
            cur.execute(
                """SELECT * FROM episodes
                    WHERE namespace = %s
                      AND fts_tsv @@ plainto_tsquery('simple', %s)
                    ORDER BY ts_rank(fts_tsv, plainto_tsquery('simple', %s)) DESC
                    LIMIT %s""",
                (self._ns, query, query, limit),
            )
            rows = cur.fetchall()
        return [self._row_to_episode(r) for r in rows]

    def list_episodes_in_range(
        self,
        *,
        start: datetime,
        end: datetime,
        limit: int = 500,
    ) -> list[Episode]:
        """List episodes whose ``occurred_at`` falls in ``[start, end)``, ASC."""
        with self._cursor() as cur:
            cur.execute(
                """SELECT * FROM episodes
                    WHERE namespace = %s AND occurred_at >= %s AND occurred_at < %s
                    ORDER BY occurred_at ASC
                    LIMIT %s""",
                (self._ns, as_utc(start), as_utc(end), limit),
            )
            rows = cur.fetchall()
        return [self._row_to_episode(r) for r in rows]

    # ------------------------------------------------------------------
    # M5 — Digests (weekly/monthly aggregates over episodes)
    # ------------------------------------------------------------------

    def upsert_digest(self, digest: DigestRecord) -> None:
        """Insert or replace a digest row keyed by ``(period_kind, period_key)``.

        On conflict the original ``id`` / ``created_at`` are preserved
        (matching the SQLite backend) while the aggregated fields are
        overwritten.
        """
        with self._cursor() as cur:
            cur.execute(
                """INSERT INTO digests
                    (namespace, id, period_kind, period_key, period_start, period_end,
                     markdown, episode_ids, llm_version, created_at, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (namespace, period_kind, period_key) DO UPDATE SET
                        period_start = EXCLUDED.period_start,
                        period_end = EXCLUDED.period_end,
                        markdown = EXCLUDED.markdown,
                        episode_ids = EXCLUDED.episode_ids,
                        llm_version = EXCLUDED.llm_version,
                        updated_at = EXCLUDED.updated_at""",
                (
                    self._ns,
                    digest.id,
                    digest.period_kind,
                    digest.period_key,
                    digest.period_start,
                    digest.period_end,
                    digest.markdown,
                    Jsonb(digest.episode_ids),
                    digest.llm_version,
                    digest.created_at,
                    digest.updated_at,
                ),
            )

    def get_digest(self, period_kind: DigestPeriod, period_key: str) -> DigestRecord | None:
        with self._cursor() as cur:
            cur.execute(
                """SELECT * FROM digests
                    WHERE namespace = %s AND period_kind = %s AND period_key = %s""",
                (self._ns, period_kind, period_key),
            )
            row = cur.fetchone()
        return self._row_to_digest(row) if row else None

    def list_digests(
        self,
        *,
        period_kind: DigestPeriod | None = None,
        limit: int = 50,
    ) -> list[DigestRecord]:
        conditions: list[str] = ["namespace = %s"]
        params: list[Any] = [self._ns]
        if period_kind is not None:
            conditions.append("period_kind = %s")
            params.append(period_kind)
        where = f"WHERE {' AND '.join(conditions)}"
        params.append(limit)
        with self._cursor() as cur:
            cur.execute(
                f"""SELECT * FROM digests
                    {where}
                    ORDER BY period_start DESC
                    LIMIT %s""",
                params,
            )
            rows = cur.fetchall()
        return [self._row_to_digest(r) for r in rows]

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_node(row: dict[str, Any]) -> MemoryNode:
        raw_metadata = row.get("metadata")
        if raw_metadata is None:
            metadata: dict[str, Any] = {}
        elif isinstance(raw_metadata, str):
            metadata = json.loads(raw_metadata)
        else:
            metadata = dict(raw_metadata)
        atom_id = str(row["atom_id"]) if row.get("atom_id") else None
        atom_content = row.get("atom_content")
        return MemoryNode(
            id=str(row["id"]),
            parent_id=str(row["parent_id"]) if row["parent_id"] else None,
            level=row["level"],
            content=atom_content if atom_id is not None and atom_content is not None else row["content"],
            topic=row["topic"],
            conversation_id=str(row["conversation_id"]) if row["conversation_id"] else None,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            metadata=metadata,
            atom_id=atom_id,
        )

    @staticmethod
    def _row_to_raw(row: dict[str, Any]) -> RawEvent:
        raw_payload = row.get("payload")
        if raw_payload is None:
            payload: dict[str, Any] = {}
        elif isinstance(raw_payload, str):
            payload = json.loads(raw_payload)
        else:
            payload = dict(raw_payload)
        return RawEvent(
            id=str(row["id"]),
            host=row["host"],
            session_id=str(row["session_id"]) if row["session_id"] else None,
            thread_id=str(row["thread_id"]) if row["thread_id"] else None,
            user=row["user"],
            timestamp=row["timestamp"],
            event_type=row["event_type"],
            content=row["content"],
            payload=payload,
        )

    @staticmethod
    def _coerce_jsonb(value: Any) -> Any:
        """Normalize a psycopg JSONB value to a Python object.

        psycopg returns JSONB columns either as already-decoded objects
        or as JSON strings depending on adapter setup. Normalise both.
        """
        if value is None:
            return None
        if isinstance(value, str):
            return json.loads(value)
        return value

    @staticmethod
    def _row_to_candidate(row: dict[str, Any]) -> Candidate:
        return Candidate(
            id=str(row["id"]),
            raw_event_ids=PostgresMemoryBackend._coerce_jsonb(row["raw_event_ids"]) or [],
            candidate_type=row["candidate_type"],
            status=row["status"],
            title=row["title"],
            assertion=row["assertion"],
            verbatim_quote=row["verbatim_quote"],
            quote_event_id=str(row["quote_event_id"]),
            subject_name=row["subject_name"],
            subject_entity_type=row["subject_entity_type"],
            target_entity_id=str(row["target_entity_id"]) if row["target_entity_id"] else None,
            confidence=row["confidence"],
            importance=row["importance"],
            recommended_action=row["recommended_action"],
            promotion_reason=row["promotion_reason"],
            extractor_version=row["extractor_version"],
            created_at=row["created_at"],
            decided_at=row.get("decided_at"),
            decided_by=row.get("decided_by"),
            session_id=row.get("session_id"),
            payload=PostgresMemoryBackend._coerce_jsonb(row.get("payload")) or {},
        )

    @staticmethod
    def _row_to_atom(row: dict[str, Any]) -> AtomCard:
        return AtomCard(
            id=str(row["id"]),
            entity_id=str(row["entity_id"]),
            candidate_id=str(row["candidate_id"]),
            raw_event_ids=PostgresMemoryBackend._coerce_jsonb(row["raw_event_ids"]) or [],
            assertion=row["assertion"],
            verbatim_quote=row["verbatim_quote"],
            quote_event_id=str(row["quote_event_id"]),
            search_terms=PostgresMemoryBackend._coerce_jsonb(row["search_terms"]) or [],
            occurred_at=row["occurred_at"],
            confidence=row["confidence"],
            importance=row["importance"],
            superseded_by=str(row["superseded_by"]) if row.get("superseded_by") else None,
            deprecated_at=row.get("deprecated_at"),
            created_at=row["created_at"],
        )

    @staticmethod
    def _row_to_entity(row: dict[str, Any]) -> Entity:
        return Entity(
            id=str(row["id"]),
            entity_type=row["entity_type"],
            canonical_name=row["canonical_name"],
            aliases=PostgresMemoryBackend._coerce_jsonb(row.get("aliases")) or [],
            atom_count=int(row["atom_count"]),
            last_promoted_at=row.get("last_promoted_at"),
            created_at=row["created_at"],
        )

    @staticmethod
    def _row_to_entity_page(row: dict[str, Any]) -> EntityPage:
        return EntityPage(
            id=str(row["id"]),
            entity_id=str(row["entity_id"]),
            summary_markdown=row.get("summary_markdown") or "",
            headline=row.get("headline") or "",
            topics=PostgresMemoryBackend._coerce_jsonb(row.get("topics")) or [],
            dirty=bool(row["dirty"]),
            regen_attempt_count=int(row.get("regen_attempt_count") or 0),
            summary_version=int(row.get("summary_version") or 0),
            mutation_version=int(row["mutation_version"]),
            last_regen_at=row.get("last_regen_at"),
            last_user_edit_at=row.get("last_user_edit_at"),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _row_to_alias(row: dict[str, Any]) -> Alias:
        return Alias(
            alias=row["alias"],
            entity_id=str(row["entity_id"]),
            entity_type=row["entity_type"],
            created_by=row["created_by"],
            created_at=row["created_at"],
        )

    @staticmethod
    def _row_to_journal(row: dict[str, Any]) -> JournalEntry:
        return JournalEntry(
            id=str(row["id"]),
            timestamp=row["timestamp"],
            action=row["action"],
            actor=row["actor"],
            target_entity_id=str(row["target_entity_id"]) if row.get("target_entity_id") else None,
            target_atom_id=str(row["target_atom_id"]) if row.get("target_atom_id") else None,
            target_candidate_id=str(row["target_candidate_id"]) if row.get("target_candidate_id") else None,
            before=PostgresMemoryBackend._coerce_jsonb(row.get("before")),
            after=PostgresMemoryBackend._coerce_jsonb(row.get("after")),
            note=row.get("note") or "",
        )

    @staticmethod
    def _row_to_episode(row: dict[str, Any]) -> Episode:
        return Episode(
            id=str(row["id"]),
            raw_event_ids=PostgresMemoryBackend._coerce_jsonb(row.get("raw_event_ids")) or [],
            occurred_at=as_utc(row["occurred_at"]),
            summary=row["summary"],
            verbatim_quote=row["verbatim_quote"],
            quote_event_id=str(row["quote_event_id"]),
            emotion=row["emotion"],
            intensity=int(row["intensity"]),
            people=PostgresMemoryBackend._coerce_jsonb(row.get("people")) or [],
            topics=PostgresMemoryBackend._coerce_jsonb(row.get("topics")) or [],
            extractor_version=row["extractor_version"],
            session_id=str(row["session_id"]) if row.get("session_id") else None,
            digest_ids=PostgresMemoryBackend._coerce_jsonb(row.get("digest_ids")) or [],
            created_at=as_utc(row["created_at"]),
        )

    @staticmethod
    def _row_to_digest(row: dict[str, Any]) -> DigestRecord:
        return DigestRecord(
            id=str(row["id"]),
            period_kind=row["period_kind"],
            period_key=row["period_key"],
            period_start=row["period_start"],
            period_end=row["period_end"],
            markdown=row.get("markdown") or "",
            episode_ids=PostgresMemoryBackend._coerce_jsonb(row.get("episode_ids")) or [],
            llm_version=row["llm_version"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )
