"""Checkpoint retention for LangGraph's native PostgreSQL tables."""

from __future__ import annotations

import logging
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, nullcontext
from typing import TYPE_CHECKING, Any, BinaryIO

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg import sql
from psycopg.errors import LockNotAvailable
from psycopg.rows import tuple_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from octop_memory.storage.backends.checkpoint_retention import (
    CheckpointPrunePlan,
    checkpoint_has_pending_work,
    is_task_namespace,
    messages_end_with_final_reply,
    plan_checkpoint_dependencies,
    select_victim_ids,
    unwrap_messages_snapshot,
)
from octop_memory.storage.backends.postgres_checkpoint import CompatiblePostgresSaver
from octop_memory.storage.backends.postgres_pool import CHECKPOINT_TABLES, maintenance_connection, resolve_table
from octop_memory.storage.driver_errors import REPORTABLE_ERRORS

if TYPE_CHECKING:
    from langchain_core.runnables import RunnableConfig
    from langgraph.channels.delta import DeltaChannel
    from langgraph.checkpoint.base import CheckpointTuple, DeltaChannelHistory
    from psycopg import Connection, Cursor

    from octop_memory.storage.backends.postgres import PostgresMemoryBackend

_LOG = logging.getLogger(__name__)
_SNAPSHOT_MARKER = "_octop_memory_messages_snapshot"
type _Cursor = Cursor[tuple[Any, ...]]


class _UnsafeMessageSnapshot(ValueError):
    """A native blob version cannot be shared safely by retained branches."""


@contextmanager
def _connection(
    backend: PostgresMemoryBackend, *, thread_id: str | None = None
) -> Iterator[Connection[dict[str, Any]]]:
    if thread_id is not None:
        from octop_memory.storage.backends.postgres_checkpoint_coordination import maintenance_connection_for_thread

        reserved = maintenance_connection_for_thread(backend._dsn, backend._connect_kwargs, thread_id)
        if reserved is not None:
            yield reserved
            return
    # Share LangGraph's connection budget without initializing DDL or retaining
    # a new pool lease for every idle agent.
    with maintenance_connection(backend._dsn, connect_kwargs=backend._connect_kwargs) as conn:
        yield conn


def backup_checkpoint_tables(backend: PostgresMemoryBackend, output: BinaryIO, *, thread_id: str | None = None) -> None:
    """Write a transactional SQL backup, optionally restricted to one thread."""
    with _connection(backend, thread_id=thread_id) as conn, conn.transaction(), conn.cursor() as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        if thread_id is not None:
            cur.execute("SET LOCAL statement_timeout = '30s'")
        cur.execute("SET LOCAL client_encoding TO 'UTF8'")
        targets = []
        for name in CHECKPOINT_TABLES:
            relation = resolve_table(conn, name)
            if relation is None:
                raise ValueError(f"PostgreSQL checkpoint table {name} is missing")
            table = sql.Identifier(*relation)
            cur.execute(sql.SQL("SELECT * FROM {} LIMIT 0").format(table))
            columns = sql.SQL(", ").join(sql.Identifier(column.name) for column in cur.description or ())
            target = sql.SQL("{} ({})").format(table, columns)
            source = (
                sql.SQL("(SELECT {} FROM {} WHERE thread_id = {})").format(columns, table, sql.Literal(thread_id))
                if thread_id is not None
                else target
            )
            targets.append((target, source))
        output.write(b"\\set ON_ERROR_STOP on\nBEGIN;\nSET LOCAL client_encoding TO 'UTF8';\n")
        for target, source in targets:
            output.write(sql.SQL("COPY {} FROM stdin;\n").format(target).as_string(conn).encode())
            with cur.copy(sql.SQL("COPY {} TO STDOUT").format(source)) as copy:
                for block in copy:
                    output.write(block)
            output.write(b"\\.\n")
        output.write(b"COMMIT;\n")


def _config(thread: str, cid: str | None = None, *, checkpoint_ns: str = "") -> RunnableConfig:
    cfg = {"thread_id": thread, "checkpoint_ns": checkpoint_ns}
    if cid is not None:
        cfg["checkpoint_id"] = cid
    return {"configurable": cfg}


def _history(reader: PostgresSaver, config: RunnableConfig, channels: Sequence[str]) -> dict[str, DeltaChannelHistory]:
    # Memory's existing replay resolves native blobs via get_tuple, including
    # older blobs whose channel has no inline JSON marker.
    return dict(BaseCheckpointSaver.get_delta_channel_history(reader, config=config, channels=channels))


def read_delta_history(
    saver: PostgresSaver, config: RunnableConfig, channels: Sequence[str]
) -> dict[str, DeltaChannelHistory]:
    """Read the whole chain in one MVCC snapshot, including a concurrent cut."""
    pool = saver.conn
    pooled = isinstance(pool, ConnectionPool)
    connection = pool.connection() if isinstance(pool, ConnectionPool) else nullcontext(pool)
    with connection as conn, conn.transaction():
        if pooled:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        reader = CompatiblePostgresSaver(conn, serde=saver.serde)
        target = reader.get_tuple(config) if "messages" in channels else None
        if target and target.parent_config is None and target.checkpoint.get(_SNAPSHOT_MARKER):
            # A caller can read the boundary tuple just before it is detached
            # and ask for replay just after. The stored seed is its exact state.
            rest = [name for name in channels if name != "messages"]
            history = _history(reader, config, rest)
            history["messages"] = {"seed": target.checkpoint["channel_values"]["messages"], "writes": []}
            return history
        return _history(reader, config, channels)


def _has_pending(cur: _Cursor, thread: str, latest: CheckpointTuple) -> bool:
    return (
        checkpoint_has_pending_work(latest.checkpoint)
        or cur.execute(
            "SELECT 1 FROM checkpoint_writes WHERE thread_id = %s AND checkpoint_ns = '' "
            "AND checkpoint_id = %s LIMIT 1",
            (thread, latest.checkpoint["id"]),
        ).fetchone()
        is not None
    )


def _subgraph_head_unstable(cur: _Cursor, reader: PostgresSaver, thread: str, root_id: str) -> bool:
    """True when a child head is newer than the root or still has unconsumed writes."""
    cur.execute(
        "SELECT checkpoint_ns, max(checkpoint_id) FROM checkpoints "
        "WHERE thread_id = %s AND checkpoint_ns <> '' GROUP BY checkpoint_ns",
        (thread,),
    )
    heads = cur.fetchall()
    for namespace, checkpoint_id in heads:
        if checkpoint_id > root_id:
            return True
        current = reader.get_tuple(_config(thread, checkpoint_id, checkpoint_ns=namespace))
        if current is None or checkpoint_has_pending_work(current.checkpoint):
            return True
        if (
            cur.execute(
                "SELECT 1 FROM checkpoint_writes WHERE thread_id = %s AND checkpoint_ns = %s "
                "AND checkpoint_id = %s LIMIT 1",
                (thread, namespace, checkpoint_id),
            ).fetchone()
            is not None
        ):
            return True
    return False


def _plan(cur: _Cursor, thread: str, candidates: list[str], *, snapshot_messages: bool) -> CheckpointPrunePlan:
    if not candidates:
        return CheckpointPrunePlan([], [], [])
    writes = cur.execute(
        "SELECT DISTINCT checkpoint_id, channel FROM checkpoint_writes WHERE thread_id = %s AND checkpoint_ns = ''",
        (thread,),
    ).fetchall()
    # Native PostgresSaver joins by channel version, including old rows
    # without an inline marker. Read blob keys, never blob bodies, for planning.
    cur.execute(
        """
        SELECT c.checkpoint_id, c.parent_checkpoint_id, c.checkpoint,
               ARRAY(SELECT b.channel FROM jsonb_each_text(c.checkpoint->'channel_versions') v
                     JOIN checkpoint_blobs b ON b.thread_id = c.thread_id AND b.checkpoint_ns = c.checkpoint_ns
                       AND b.channel = v.key AND b.version = v.value WHERE b.type != 'empty')
        FROM checkpoints c
        WHERE c.thread_id = %s AND c.checkpoint_ns = '' ORDER BY c.checkpoint_id
        """,
        (thread,),
    )
    rows = (
        (cid, parent, cp["v"], set(cp.get("channel_values") or {}) | set(blobs), "messages" in cp["channel_versions"])
        for cid, parent, cp, blobs in cur
    )
    return plan_checkpoint_dependencies(rows, writes, candidates, snapshot_messages=snapshot_messages)


def _replay_messages(reader: PostgresSaver, thread: str, cid: str, channel: DeltaChannel[list[Any]]) -> Any:
    from langgraph._internal._typing import MISSING
    from langgraph.checkpoint.serde.types import _DeltaSnapshot

    config = _config(thread, cid)
    target = reader.get_tuple(config)
    if target is not None and isinstance(seed := target.checkpoint["channel_values"].get("messages"), _DeltaSnapshot):
        return seed
    history = _history(reader, config, ["messages"])["messages"]
    messages = channel.from_checkpoint(history.get("seed", MISSING))
    messages.replay_writes(history["writes"])
    return _DeltaSnapshot(messages.get())


def _prepare_snapshots(
    cur: _Cursor, reader: PostgresSaver, thread: str, plan: CheckpointPrunePlan, channel: DeltaChannel[list[Any]]
) -> list[tuple[str, str, bytes]]:
    retained = {
        cid: (version, inline)
        for cid, version, inline in cur.execute(
            "SELECT checkpoint_id, checkpoint->'channel_versions'->'messages', "
            "(checkpoint->'channel_values') ? 'messages' FROM checkpoints "
            "WHERE thread_id = %s AND checkpoint_ns = '' AND checkpoint_id <> ALL(%s)",
            (thread, plan.victims),
        ).fetchall()
    }
    snapshots = []
    for cid in plan.message_snapshot_ids:
        version = retained[cid][0]
        if version is None:
            raise ValueError("Missing PostgreSQL message snapshot version")
        if isinstance(version, int) and any(
            other is None or (isinstance(other, int) and other != version) for other, _ in retained.values()
        ):
            # An old writer could reuse a version when forking between retained
            # integer checkpoints. Preserve the history instead of seeding it.
            raise _UnsafeMessageSnapshot("Retained checkpoints can share a legacy integer version after a fork")
        if (
            isinstance(version, int)
            and cur.execute(
                "SELECT 1 FROM checkpoint_blobs WHERE thread_id = %s AND checkpoint_ns = '' AND channel = 'messages' "
                "AND CASE WHEN version ~ '^[0-9]+$' THEN version::numeric > %s ELSE false END LIMIT 1",
                (thread, version),
            ).fetchone()
        ):
            raise _UnsafeMessageSnapshot("A newer integer message blob belongs to this thread")
        seed = _replay_messages(reader, thread, cid, channel)
        # A native blob is shared by all rows with the same channel version.
        # Verify their state before filling that blob and preserve the version.
        for peer, (other, inline) in retained.items():
            if (
                peer != cid
                and str(other) == str(version)
                and (inline or _replay_messages(reader, thread, peer, channel) != seed)
            ):
                raise _UnsafeMessageSnapshot("PostgreSQL checkpoints share a message version with different states")
        kind, blob = reader.serde.dumps_typed(seed)
        snapshots.append((str(version), kind, blob))
    return snapshots


def _apply(cur: _Cursor, thread: str, plan: CheckpointPrunePlan, snapshots: list[tuple[str, str, bytes]]) -> int:
    for version, kind, blob in snapshots:
        cur.execute(
            "INSERT INTO checkpoint_blobs (thread_id, checkpoint_ns, channel, version, type, blob) "
            "VALUES (%s, '', 'messages', %s, %s, %s) "
            "ON CONFLICT (thread_id, checkpoint_ns, channel, version) DO UPDATE "
            "SET type = EXCLUDED.type, blob = EXCLUDED.blob "
            "WHERE checkpoint_blobs.type = 'empty' OR "
            "(checkpoint_blobs.type, checkpoint_blobs.blob) = (EXCLUDED.type, EXCLUDED.blob)",
            (thread, version, kind, blob),
        )
        if cur.rowcount != 1:
            raise ValueError("Refusing to overwrite a different PostgreSQL message snapshot")
        cur.execute(
            "UPDATE checkpoints SET checkpoint = checkpoint || %s "
            "|| jsonb_build_object('channel_values', COALESCE(checkpoint->'channel_values', '{}'::jsonb) "
            "|| '{\"messages\": true}'::jsonb) "
            "WHERE thread_id = %s AND checkpoint_ns = '' "
            "AND checkpoint->'channel_versions'->>'messages' = %s AND checkpoint_id <> ALL(%s)",
            (Jsonb({_SNAPSHOT_MARKER: True}), thread, version, plan.victims),
        )
    if not plan.victims:
        return 0
    cur.execute(
        "UPDATE checkpoints SET parent_checkpoint_id = NULL "
        "WHERE thread_id = %s AND checkpoint_ns = '' AND checkpoint_id = ANY(%s)",
        (thread, plan.detach),
    )
    cur.execute(
        "DELETE FROM checkpoint_writes WHERE thread_id = %s AND checkpoint_ns = '' AND checkpoint_id = ANY(%s)",
        (thread, plan.victims),
    )
    writes = cur.rowcount
    # Only consider versions referenced by the deleted rows. A surviving
    # checkpoint in this namespace can still refer to the same native blob.
    cur.execute(
        """
        WITH deleted AS (
            DELETE FROM checkpoints WHERE thread_id = %s AND checkpoint_ns = '' AND checkpoint_id = ANY(%s)
            RETURNING checkpoint
        ), versions AS (
            SELECT DISTINCT v.key AS channel, v.value AS version
            FROM deleted d CROSS JOIN LATERAL jsonb_each_text(d.checkpoint->'channel_versions') v
        )
        DELETE FROM checkpoint_blobs b USING versions v
        WHERE b.thread_id = %s AND b.checkpoint_ns = '' AND b.channel = v.channel AND b.version = v.version
          AND NOT EXISTS (
              SELECT 1 FROM checkpoints c WHERE c.thread_id = b.thread_id AND c.checkpoint_ns = b.checkpoint_ns
                AND c.checkpoint_id <> ALL(%s) AND c.checkpoint->'channel_versions'->>b.channel = b.version
          )
        """,
        (thread, plan.victims, thread, plan.victims),
    )
    return writes


def _prune_thread(
    cur: _Cursor,
    reader: PostgresSaver,
    thread: str,
    *,
    keep_last: int | None,
    cutoff_id: str | None,
    drop_subgraph_streams: bool,
    skip_pending: bool,
    dry_run: bool,
    messages_channel: DeltaChannel[list[Any]] | None,
) -> tuple[int, int, int, int, bool, str] | None:
    cur.execute("SELECT DISTINCT checkpoint_ns FROM checkpoints WHERE thread_id = %s", (thread,))
    namespaces = [ns for (ns,) in cur]
    if not namespaces:
        return None
    subgraphs = [ns for ns in namespaces if ns]

    def skipped(reason: str) -> tuple[int, int, int, int, bool, str]:
        return (len(namespaces), 0, 0, 0, True, reason)

    if subgraphs and (not drop_subgraph_streams or not all(is_task_namespace(ns) for ns in subgraphs)):
        return skipped("protected_subgraph")
    cur.execute(
        "SELECT checkpoint_id FROM checkpoints WHERE thread_id = %s AND checkpoint_ns = '' ORDER BY checkpoint_id DESC",
        (thread,),
    )
    roots = [cid for (cid,) in cur]
    candidates = select_victim_ids(roots, keep_last=keep_last, cutoff_id=cutoff_id)
    try:
        latest = reader.get_tuple(_config(thread)) if (skip_pending and candidates) or subgraphs else None
        pending = latest is not None and _has_pending(cur, thread, latest)
        if skip_pending and candidates and pending:
            return skipped("pending")
        if subgraphs:
            if latest is None or pending:
                return skipped("pending" if pending else "incomplete")
            if _subgraph_head_unstable(cur, reader, thread, latest.checkpoint["id"]):
                return skipped("subgraph_unstable")
            messages = unwrap_messages_snapshot(latest.checkpoint["channel_values"].get("messages"))
            if not isinstance(messages, list) and messages_channel is not None:
                messages = _replay_messages(reader, thread, latest.checkpoint["id"], messages_channel).value
            if not messages_end_with_final_reply(messages):
                return skipped("incomplete")
        plan = _plan(cur, thread, candidates, snapshot_messages=messages_channel is not None)
        snapshots = []
        if messages_channel is not None and plan.message_snapshot_ids:
            try:
                snapshots = _prepare_snapshots(cur, reader, thread, plan, messages_channel)
            except _UnsafeMessageSnapshot:
                # Preserve the ambiguous branch and still prune unrelated,
                # independently restorable ancestors of this thread.
                plan = _plan(cur, thread, candidates, snapshot_messages=False)
        if subgraphs and len(roots) - len(plan.victims) != 1:
            return skipped("retained_history")
    except REPORTABLE_ERRORS:
        _LOG.warning("prune_checkpoints: cannot verify ancestry for thread=%s", thread, exc_info=True)
        return skipped("ancestry_error")

    checkpoints = len(plan.victims)
    if dry_run:
        row = cur.execute(
            "SELECT count(*) FROM checkpoint_writes WHERE thread_id = %s AND checkpoint_ns = '' "
            "AND checkpoint_id = ANY(%s)",
            (thread, plan.victims),
        ).fetchone()
        writes = row[0] if row else 0
    else:
        writes = _apply(cur, thread, plan, snapshots)
    for ns in subgraphs:
        if dry_run:
            cp = cur.execute(
                "SELECT count(*) FROM checkpoints WHERE thread_id = %s AND checkpoint_ns = %s", (thread, ns)
            )
            cp_row = cp.fetchone()
            checkpoints += cp_row[0] if cp_row else 0
            wr = cur.execute(
                "SELECT count(*) FROM checkpoint_writes WHERE thread_id = %s AND checkpoint_ns = %s", (thread, ns)
            )
            wr_row = wr.fetchone()
            writes += wr_row[0] if wr_row else 0
        else:
            cur.execute("DELETE FROM checkpoint_writes WHERE thread_id = %s AND checkpoint_ns = %s", (thread, ns))
            writes += cur.rowcount
            cur.execute("DELETE FROM checkpoints WHERE thread_id = %s AND checkpoint_ns = %s", (thread, ns))
            checkpoints += cur.rowcount
            cur.execute("DELETE FROM checkpoint_blobs WHERE thread_id = %s AND checkpoint_ns = %s", (thread, ns))
    return len(namespaces), len(subgraphs), checkpoints, writes, False, ""


def prune_postgres(
    backend: PostgresMemoryBackend, *, thread_id: str, dry_run: bool, **options: Any
) -> tuple[int, int, int, int, bool, str] | None:
    with _connection(backend, thread_id=thread_id) as conn, conn.cursor(row_factory=tuple_row) as cur:
        tables = cur.execute(
            "SELECT to_regclass('checkpoints'), to_regclass('checkpoint_writes'), to_regclass('checkpoint_blobs')"
        ).fetchone()
        if not tables or not all(tables):
            return None
        reader = CompatiblePostgresSaver(conn)
        try:
            with conn.transaction():
                if dry_run:
                    cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                else:
                    # Lock only this thread's existing rows, then plan again
                    # inside the transaction. Unrelated threads keep writing.
                    # New rows cannot be fenced by these locks: the caller must
                    # still pause the thread (or hold its maintenance guard).
                    # Acquire the ordinary SELECT FOR UPDATE relation locks
                    # without waiting for schema changes; ROW SHARE permits DML.
                    cur.execute("LOCK TABLE checkpoints, checkpoint_blobs, checkpoint_writes IN ROW SHARE MODE NOWAIT")
                    for name in CHECKPOINT_TABLES:
                        cur.execute(
                            sql.SQL("SELECT 1 FROM {} WHERE thread_id = %s FOR UPDATE NOWAIT").format(
                                sql.Identifier(name)
                            ),
                            (thread_id,),
                        ).fetchall()
                return _prune_thread(cur, reader, thread_id, dry_run=dry_run, **options)
        except LockNotAvailable:
            _LOG.debug("prune_checkpoints: concurrent PostgreSQL writer for thread=%s", thread_id)
            return (0, 0, 0, 0, True, "lock_busy")
