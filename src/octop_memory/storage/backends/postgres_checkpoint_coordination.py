"""Cooperative PostgreSQL checkpoint guards spanning complete graph operations.

Activity sessions are separate from the saver pool: a turn must never occupy a
saver connection while waiting for another one to persist its checkpoint.
One session per connection configuration is shared by concurrent local scopes.
Session advisory locks are reference-counted by PostgreSQL, including nested
scopes for the same thread. Maintenance uses a different session so a local
activity lock cannot be upgraded accidentally.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

import psycopg
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import dict_row

from octop_memory.storage.backends.postgres_pool import PostgresPoolLease, resolve_table
from octop_memory.storage.checkpoint_activity import ActivityScope, current_scope

type _Connection = psycopg.Connection[dict[str, Any]]
type _Key = tuple[tuple[tuple[str, Any], ...], tuple[tuple[str, Any], ...]]
type _MaintenanceKey = tuple[_Key, str]


@dataclass
class _ActivitySession:
    connection: _Connection
    refs: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)
    threads: dict[str, tuple[int, int]] = field(default_factory=dict)


_sessions: dict[_Key, _ActivitySession] = {}
_sessions_lock = threading.Lock()
_maintenance_sessions: dict[_MaintenanceKey, _Connection] = {}
_maintenance_context: ContextVar[dict[_MaintenanceKey, _Connection] | None] = ContextVar(
    "checkpoint_maintenance", default=None
)


def _options(connect_kwargs: dict[str, Any]) -> dict[str, Any]:
    options = {**connect_kwargs, "autocommit": True, "row_factory": dict_row, "prepare_threshold": 0}
    options.setdefault("connect_timeout", 5)
    return options


def _session_key(dsn: str, options: dict[str, Any]) -> _Key:
    return (tuple(sorted(conninfo_to_dict(dsn).items())), tuple(sorted(options.items())))


def _connect(dsn: str, options: dict[str, Any]) -> _Connection:
    conn: _Connection = psycopg.connect(dsn, **options)
    try:
        # Activity admission may wait for an ongoing bounded maintenance job.
        # Bound that wait even when the host has no database timeout configured.
        conn.execute("SET statement_timeout = '30s'")
        return conn
    except BaseException:
        conn.close()
        raise


def _lock_key(conn: _Connection, thread_id: str) -> int:
    if not isinstance(thread_id, str) or not thread_id:
        raise ValueError("checkpoint coordination requires a nonempty thread_id")
    relation = resolve_table(conn, "checkpoints")
    if relation is None:
        raise ValueError("checkpoint tables must be initialized before checkpoint coordination")
    identity = json.dumps(("octop-memory:checkpoint", *relation, thread_id), ensure_ascii=False)
    return int.from_bytes(hashlib.blake2b(identity.encode(), digest_size=8).digest(), signed=True)


@contextmanager
def checkpoint_activity(dsn: str, connect_kwargs: dict[str, Any], thread_id: str) -> Iterator[ActivityScope]:
    """Hold a shared thread guard until the entire graph operation finishes.

    No Python lock is held across yield, so asynchronous callers may enter and exit
    on different worker threads. If a coordination session fails, do not reconnect
    it while scopes still exist: a replacement cannot restore lost protection.
    """
    options = _options(connect_kwargs)
    key = _session_key(dsn, options)
    with _sessions_lock:
        session = _sessions.get(key)
        if session is None:
            session = _ActivitySession(_connect(dsn, options))
            _sessions[key] = session
        session.refs += 1
    acquired = False
    scope = None
    try:
        with session.lock:
            lock_key = _lock_key(session.connection, thread_id)
        deadline = time.monotonic() + 30
        while not acquired:
            with session.lock:
                result = session.connection.execute(
                    "SELECT pg_try_advisory_lock_shared(%s) AS acquired", (lock_key,)
                ).fetchone()
                acquired = bool(result and result["acquired"])
                if acquired:
                    _key, count = session.threads.get(thread_id, (lock_key, 0))
                    session.threads[thread_id] = (lock_key, count + 1)
            if not acquired:
                if time.monotonic() >= deadline:
                    raise TimeoutError("checkpoint maintenance did not finish within 30 seconds")
                # Do not hold the shared session mutex while waiting: unrelated
                # operations must still be able to enter or release their guards.
                time.sleep(0.05)
        scope = ActivityScope((key, thread_id), session, lock_key)
        yield scope
    finally:
        if scope is not None:
            scope.accepting = False
            scope.active = False
        try:
            if acquired:
                with session.lock:
                    try:
                        result = session.connection.execute(
                            "SELECT pg_advisory_unlock_shared(%s) AS released", (lock_key,)
                        ).fetchone()
                        if result is None or not result["released"]:
                            raise RuntimeError("checkpoint activity guard was lost")
                    finally:
                        _key, count = session.threads[thread_id]
                        if count == 1:
                            del session.threads[thread_id]
                        else:
                            session.threads[thread_id] = (lock_key, count - 1)
        finally:
            with _sessions_lock:
                session.refs -= 1
                if session.refs == 0:
                    del _sessions[key]
                    session.connection.close()


def current_activity_scope(dsn: str, connect_kwargs: dict[str, Any], thread_id: str | None) -> ActivityScope | None:
    """Keep an ended inherited token visible, so late tasks fail closed."""
    if thread_id is None:
        return None
    key = (_session_key(dsn, _options(connect_kwargs)), thread_id)
    return current_scope(key)


@contextmanager
def guarded_connection(
    dsn: str,
    connect_kwargs: dict[str, Any],
    pool: PostgresPoolLease,
    thread_id: str,
    *,
    repeatable_read: bool = False,
) -> Iterator[_Connection | None]:
    """Fence each participating saver I/O against a lost activity connection.

    The short saver transaction holds its own shared lock before checking the
    long-lived activity session. If that session died and maintenance ran, the
    graph must fail before reading/writing stale state. If it dies after this
    check, the transaction lock still protects this I/O until commit.
    """
    options = _options(connect_kwargs)
    key = _session_key(dsn, options)
    scope = current_activity_scope(dsn, connect_kwargs, thread_id)
    session: _ActivitySession | None
    if scope is not None:
        scope.assert_usable()
        session = scope.session
        activity = (scope.lock_key, 1)
    else:
        with _sessions_lock:
            session = _sessions.get(key)
        activity = None
        if session is not None:
            with session.lock:
                activity = session.threads.get(thread_id)
    if session is None or activity is None:
        yield None
        return
    lock_key, _count = activity
    with pool.connection() as conn, conn.transaction():
        if repeatable_read:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        conn.execute("SET LOCAL lock_timeout = '30s'")
        conn.execute("SELECT pg_advisory_xact_lock_shared(%s)", (lock_key,)).fetchone()
        with session.lock:
            if scope is not None and not scope.active:
                raise RuntimeError("checkpoint activity scope has ended")
            if thread_id not in session.threads:
                raise RuntimeError("checkpoint activity guard ended before saver operation")
            session.connection.execute("SELECT 1").fetchone()
        yield conn


@contextmanager
def checkpoint_maintenance(dsn: str, connect_kwargs: dict[str, Any], thread_id: str) -> Iterator[bool]:
    """Try an exclusive thread guard and reuse its connection for maintenance SQL."""
    options = _options(connect_kwargs)
    key = (_session_key(dsn, options), thread_id)
    with _connect(dsn, options) as conn:
        lock_key = _lock_key(conn, thread_id)
        result = conn.execute("SELECT pg_try_advisory_lock(%s) AS acquired", (lock_key,)).fetchone()
        acquired = bool(result and result["acquired"])
        if not acquired:
            yield False
            return
        with _sessions_lock:
            _maintenance_sessions[key] = conn
        token = _maintenance_context.set({**(_maintenance_context.get() or {}), key: conn})
        try:
            yield True
        finally:
            try:
                _maintenance_context.reset(token)
            finally:
                with _sessions_lock:
                    del _maintenance_sessions[key]
                conn.execute("SELECT pg_advisory_unlock(%s)", (lock_key,))


def maintenance_connection_for_thread(dsn: str, connect_kwargs: dict[str, Any], thread_id: str) -> _Connection | None:
    """Return the owning scope's connection; never fall back after it disconnects.

    Reject a local scope used from an unrelated execution context. Async hosts
    should offload the whole maintenance action (guard, backup, prune) together;
    context-preserving to_thread calls from inside the scope also work.
    """
    key = (_session_key(dsn, _options(connect_kwargs)), thread_id)
    conn = (_maintenance_context.get() or {}).get(key)
    with _sessions_lock:
        active = _maintenance_sessions.get(key)
    if conn is not None:
        if active is not conn:
            raise RuntimeError("checkpoint maintenance scope has already ended")
        return conn
    if active is not None:
        raise RuntimeError("checkpoint maintenance must run in its owning execution context")
    return None
