"""Whole-operation guards cooperate across independent PostgreSQL sessions."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, nullcontext
from io import BytesIO
from threading import Event
from uuid import uuid4

import pytest

from octop_memory import Memory


async def test_async_scope_drain_handles_done_worker_before_discard_callback():
    from octop_memory.core import _drain_checkpoint_activity
    from octop_memory.storage.checkpoint_activity import ActivityScope

    scope = ActivityScope("completed-worker")
    worker = asyncio.create_task(asyncio.sleep(0))
    await worker
    # Model the interval after task completion but before pending.discard runs.
    scope.pending.add(worker)
    assert not await _drain_checkpoint_activity(scope)
    assert not scope.pending


def _close(memory):
    if memory._checkpointer_pool is not None:
        memory._checkpointer_pool.close()
    memory.backend.close()


@pytest.fixture
def stores(postgres_dsn):
    pytest.importorskip("langgraph.checkpoint.postgres")
    from psycopg.conninfo import make_conninfo

    with ExitStack() as stack:
        # Different configuration forces different activity sessions, like hosts.
        memories = []
        for _ in range(2):
            memory = Memory(
                uuid4().hex,
                backend="postgres",
                backend_config={"dsn": make_conninfo(postgres_dsn, application_name=uuid4().hex)},
            )
            stack.callback(_close, memory)
            memories.append(memory)
        yield memories


@pytest.fixture(params=["sqlite", "postgres"])
def activity_stores(request, tmp_path):
    if request.param == "postgres":
        yield request.getfixturevalue("stores")
        return
    memory = Memory("scope", backend_config={"db_path": str(tmp_path / "scope.sqlite")})
    try:
        yield memory, None
    finally:
        memory.backend.close()


def test_sqlite_activity_excludes_maintenance_for_the_same_file(tmp_path):
    path = tmp_path / "memory.sqlite"
    memory = Memory("guard", backend_config={"db_path": str(path)})
    other = Memory("other", backend_config={"db_path": str(path)})
    try:
        with memory.checkpoint_activity("thread"):
            with memory.checkpoint_maintenance("thread") as acquired:
                assert acquired is False
            with other.checkpoint_maintenance("thread") as acquired:
                assert acquired is False
            with other.checkpoint_maintenance("unrelated") as acquired:
                assert acquired is True
        with memory.checkpoint_maintenance("thread") as outer:
            assert outer is True
            with memory.checkpoint_maintenance("thread") as nested:
                assert nested is True
            with other.checkpoint_maintenance("thread") as blocked:
                assert blocked is False
    finally:
        other.backend.close()
        memory.backend.close()


def test_pg_shared_activity_blocks_maintenance_across_sessions(stores):
    first, second = stores
    thread = uuid4().hex
    with first.checkpoint_activity(thread), second.checkpoint_activity(thread):
        with second.checkpoint_maintenance(thread) as acquired:
            assert not acquired
        with second.checkpoint_maintenance("unrelated") as acquired:
            assert acquired
    with second.checkpoint_maintenance(thread) as acquired:
        assert acquired
        with first.checkpoint_maintenance(thread) as other_acquired:
            assert not other_acquired


def test_pg_shared_connection_counts_nested_scopes_and_survives_memory_close(stores):
    from octop_memory.storage.backends import postgres_checkpoint_coordination as coordination

    first, observer = stores
    same_store = Memory("another_namespace", backend="postgres", backend_config={"dsn": first.backend._dsn})
    thread = uuid4().hex
    try:
        with first.checkpoint_activity(thread):
            with same_store.checkpoint_activity(thread):
                assert len(coordination._sessions) == 1
                assert next(iter(coordination._sessions.values())).refs == 2
                _close(same_store)
                with observer.checkpoint_maintenance(thread) as acquired:
                    assert not acquired
            with observer.checkpoint_maintenance(thread) as acquired:
                assert not acquired
        assert not coordination._sessions
        with observer.checkpoint_maintenance(thread) as acquired:
            assert acquired
    finally:
        _close(same_store)


def test_pg_activity_waits_for_maintenance_and_unlocks_after_exception(stores):
    first, second = stores
    thread = uuid4().hex
    started = Event()
    entered = Event()

    def activity():
        started.set()
        with second.checkpoint_activity(thread):
            entered.set()
            raise RuntimeError("graph failed")

    with ThreadPoolExecutor(max_workers=1) as executor:
        with first.checkpoint_maintenance(thread) as acquired:
            assert acquired
            worker = executor.submit(activity)
            assert started.wait(2)
            assert not entered.wait(0.1)
        with pytest.raises(RuntimeError, match="graph failed"):
            worker.result(timeout=5)
    with first.checkpoint_maintenance(thread) as acquired:
        assert acquired


def test_pg_waiting_activity_does_not_block_unrelated_scope_release(stores):
    first, second = stores
    target = uuid4().hex
    unrelated = second.checkpoint_activity(uuid4().hex)
    unrelated.__enter__()
    started = Event()

    def activity():
        started.set()
        with second.checkpoint_activity(target):
            pass

    with ThreadPoolExecutor(max_workers=2) as executor:
        with first.checkpoint_maintenance(target) as acquired:
            assert acquired
            waiting = executor.submit(activity)
            assert started.wait(2)
            executor.submit(unrelated.__exit__, None, None, None).result(timeout=2)
        waiting.result(timeout=5)


def test_pg_failed_admission_and_unlock_do_not_leak_sessions(stores):
    import psycopg

    from octop_memory.storage.backends import postgres_checkpoint_coordination as coordination

    memory, _ = stores
    with pytest.raises(ValueError, match="nonempty"), memory.checkpoint_activity(""):
        pytest.fail("invalid thread admitted")
    assert not coordination._sessions
    guard = memory.checkpoint_activity(uuid4().hex)
    guard.__enter__()
    next(iter(coordination._sessions.values())).connection.close()
    with pytest.raises(psycopg.OperationalError):
        guard.__exit__(None, None, None)
    assert not coordination._sessions


def test_pg_lost_activity_session_fences_stale_graph_reads_and_writes(stores):
    import psycopg
    from langgraph.checkpoint.base import empty_checkpoint

    from octop_memory.pipeline.lifecycle.checkpoint_gc import prune_checkpoints
    from octop_memory.storage.backends import postgres_checkpoint_coordination as coordination

    memory, observer = stores
    thread = uuid4().hex
    config = {"configurable": {"thread_id": thread, "checkpoint_ns": ""}}
    for _ in range(3):
        config = memory.put(config, empty_checkpoint(), {}, {})
    guard = memory.checkpoint_activity(thread)
    guard.__enter__()
    try:
        # The coordination connection fails while a graph still has old state.
        next(iter(coordination._sessions.values())).connection.close()
        with observer.checkpoint_maintenance(thread) as acquired:
            assert acquired
            assert prune_checkpoints(observer, thread_id=thread, keep_last=1, offline=True).checkpoints_deleted == 2
        for operation in (
            lambda: memory.get_tuple(config),
            lambda: memory.put(config, empty_checkpoint(), {}, {}),
            lambda: memory.put_writes(config, [("value", 1)], "task"),
            lambda: list(memory.list(config)),
            lambda: memory.get_delta_channel_history(config=config, channels=["messages"]),
        ):
            with pytest.raises(psycopg.OperationalError):
                operation()
        assert len(list(observer.list({"configurable": {"thread_id": thread, "checkpoint_ns": ""}}))) == 1
    finally:
        with pytest.raises(psycopg.OperationalError):
            guard.__exit__(None, None, None)
        memory.delete_thread(thread)


def test_pg_saver_transaction_keeps_guard_if_activity_connection_dies_mid_io(stores):
    import psycopg

    from octop_memory.storage.backends import postgres_checkpoint_coordination as coordination

    memory, observer = stores
    thread = uuid4().hex
    guard = memory.checkpoint_activity(thread)
    guard.__enter__()
    try:
        with memory._checkpoint_operation({"configurable": {"thread_id": thread}}):
            next(iter(coordination._sessions.values())).connection.close()
            with observer.checkpoint_maintenance(thread) as acquired:
                assert not acquired
        with observer.checkpoint_maintenance(thread) as acquired:
            assert acquired
    finally:
        with pytest.raises(psycopg.OperationalError):
            guard.__exit__(None, None, None)


def test_pg_lost_maintenance_session_cannot_continue_pruning(stores):
    import psycopg
    from langgraph.checkpoint.base import empty_checkpoint

    from octop_memory.pipeline.lifecycle.checkpoint_gc import prune_checkpoints
    from octop_memory.storage.backends import postgres_checkpoint_coordination as coordination

    memory, observer = stores
    thread = uuid4().hex
    config = {"configurable": {"thread_id": thread, "checkpoint_ns": ""}}
    for _ in range(3):
        config = memory.put(config, empty_checkpoint(), {}, {})
    guard = memory.checkpoint_maintenance(thread)
    assert guard.__enter__()
    try:
        next(iter(coordination._maintenance_sessions.values())).close()
        with observer.checkpoint_activity(thread), pytest.raises(psycopg.OperationalError):
            prune_checkpoints(memory, thread_id=thread, keep_last=1, offline=True)
        assert len(list(observer.list({"configurable": {"thread_id": thread, "checkpoint_ns": ""}}))) == 3
    finally:
        with pytest.raises(psycopg.OperationalError):
            guard.__exit__(None, None, None)
        memory.delete_thread(thread)


def test_pg_maintenance_connection_loss_rolls_back_deletes(stores, monkeypatch):
    import psycopg
    from langgraph.checkpoint.base import empty_checkpoint

    from octop_memory.pipeline.lifecycle.checkpoint_gc import prune_checkpoints
    from octop_memory.storage.backends import postgres_checkpoint_retention as retention

    memory, observer = stores
    thread = uuid4().hex
    config = {"configurable": {"thread_id": thread, "checkpoint_ns": ""}}
    for _ in range(3):
        config = memory.put(config, empty_checkpoint(), {}, {})
    apply = retention._apply

    def disconnect(cur, *args):
        result = apply(cur, *args)
        cur.connection.close()
        return result

    monkeypatch.setattr(retention, "_apply", disconnect)
    try:
        with pytest.raises(psycopg.OperationalError), memory.checkpoint_maintenance(thread) as acquired:
            assert acquired
            prune_checkpoints(memory, thread_id=thread, keep_last=1, offline=True)
        assert len(list(observer.list({"configurable": {"thread_id": thread, "checkpoint_ns": ""}}))) == 3
    finally:
        memory.delete_thread(thread)


def test_pg_maintenance_rejects_worker_without_owning_context(stores):
    from octop_memory.pipeline.lifecycle.checkpoint_gc import prune_checkpoints

    memory, _ = stores
    thread = uuid4().hex
    with memory.checkpoint_maintenance(thread) as acquired, ThreadPoolExecutor(max_workers=1) as executor:
        assert acquired
        worker = executor.submit(prune_checkpoints, memory, thread_id=thread, keep_last=1, offline=True)
        with pytest.raises(RuntimeError, match="owning execution context"):
            worker.result(timeout=5)


def test_pg_activity_can_exit_on_another_worker_and_does_not_take_saver_slots(stores):
    from langgraph.checkpoint.base import empty_checkpoint

    first, observer = stores
    threads = [uuid4().hex for _ in range(8)]
    guards = [first.checkpoint_activity(thread) for thread in threads]
    with ThreadPoolExecutor(max_workers=8) as executor:
        try:
            list(executor.map(lambda guard: guard.__enter__(), guards))
            for thread in threads:
                config = {"configurable": {"thread_id": thread, "checkpoint_ns": ""}}
                first.put(config, empty_checkpoint(), {}, {})
                with observer.checkpoint_maintenance(thread) as acquired:
                    assert not acquired
        finally:
            # __exit__ on the test thread must release guards entered by workers.
            for guard in guards:
                guard.__exit__(None, None, None)
            for thread in threads:
                first.delete_thread(thread)


def test_pg_scoped_backup_excludes_other_thread_and_restores_all_tables(stores):
    from langgraph.checkpoint.base import empty_checkpoint
    from psycopg import sql

    from octop_memory.application.checkpoint_maintenance import backup_postgres_checkpoints
    from octop_memory.storage.backends.postgres_pool import CHECKPOINT_TABLES, resolve_table

    memory, _ = stores
    target, other = (uuid4().hex for _ in range(2))
    expected = {}
    try:
        for thread in (target, other):
            checkpoint = empty_checkpoint()
            checkpoint["channel_values"] = {"value": {"payload": thread}}
            checkpoint["channel_versions"] = {"value": "1"}
            config = memory.put(
                {"configurable": {"thread_id": thread, "checkpoint_ns": ""}}, checkpoint, {}, {"value": "1"}
            )
            memory.put_writes(config, [("value", thread)], "task")
        with memory.checkpoint_maintenance(target) as acquired:
            assert acquired
            output = BytesIO()
            backup_postgres_checkpoints(memory, output, thread_id=target)
            assert other.encode() not in output.getvalue()
            with memory._checkpointer_pool.connection() as conn:
                for table in CHECKPOINT_TABLES:
                    relation = resolve_table(conn, table)
                    query = sql.SQL("SELECT * FROM {} WHERE thread_id = %s").format(sql.Identifier(*relation))
                    expected[table] = conn.execute(query, (target,)).fetchall()
                    conn.execute(
                        sql.SQL("DELETE FROM {} WHERE thread_id = %s").format(sql.Identifier(*relation)), (target,)
                    )
                stream = BytesIO(output.getvalue())
                for line in stream:
                    if line.startswith(b"COPY "):
                        with conn.cursor().copy(line.decode()) as copy:
                            for row in stream:
                                if row == b"\\.\n":
                                    break
                                copy.write(row)
                for table in CHECKPOINT_TABLES:
                    relation = resolve_table(conn, table)
                    query = sql.SQL("SELECT * FROM {} WHERE thread_id = %s").format(sql.Identifier(*relation))
                    assert conn.execute(query, (target,)).fetchall() == expected[table]
                    assert conn.execute(query, (other,)).fetchall()
    finally:
        for thread in (target, other):
            memory.delete_thread(thread)


@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
async def test_cancelled_queued_write_settles_before_activity_guard_exits(backend, tmp_path, request):
    from langgraph.checkpoint.base import empty_checkpoint

    if backend == "postgres":
        memory, observer = request.getfixturevalue("stores")
    else:
        memory = Memory("queued", backend_config={"db_path": str(tmp_path / "queued.sqlite")})
        observer = None
    thread = uuid4().hex
    config = {"configurable": {"thread_id": thread, "checkpoint_ns": ""}}
    entered = asyncio.Event()
    release_worker = Event()
    executor = ThreadPoolExecutor(max_workers=1)
    blocker = executor.submit(release_worker.wait)
    asyncio.get_running_loop().set_default_executor(executor)

    async def graph_operation():
        with memory.checkpoint_activity(thread):
            entered.set()
            await memory.aput(config, empty_checkpoint(), {}, {})

    operation = asyncio.create_task(graph_operation())
    try:
        await entered.wait()
        await asyncio.sleep(0)
        operation.cancel()
        await asyncio.sleep(0)
        operation.cancel()
        await asyncio.sleep(0)
        assert not operation.done()
        if observer is not None:
            with observer.checkpoint_maintenance(thread) as acquired:
                assert not acquired
        release_worker.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(operation, timeout=5)
        assert memory.get_tuple(config) is not None
        if observer is not None:
            with observer.checkpoint_maintenance(thread) as acquired:
                assert acquired
    finally:
        release_worker.set()
        blocker.result(timeout=5)
        if not operation.done():
            await asyncio.gather(operation, return_exceptions=True)
        executor.shutdown(wait=True)
        memory.delete_thread(thread)
        if backend == "sqlite":
            memory.backend.close()


@pytest.mark.parametrize("direct_sync", [False, True])
async def test_async_scope_rejects_inherited_late_writer(activity_stores, direct_sync):
    from langgraph.checkpoint.base import empty_checkpoint

    memory, observer = activity_stores
    thread = uuid4().hex
    config = {"configurable": {"thread_id": thread, "checkpoint_ns": ""}}
    release = asyncio.Event()

    async def late_writer():
        await release.wait()
        if direct_sync:
            await asyncio.to_thread(memory.put, config, empty_checkpoint(), {}, {})
        else:
            await memory.aput(config, empty_checkpoint(), {}, {})

    async with memory.acheckpoint_activity(thread):
        child = asyncio.create_task(late_writer())
    with observer.checkpoint_maintenance(thread) if observer else nullcontext(True) as acquired:
        assert acquired
        release.set()
        with pytest.raises(RuntimeError, match="activity scope has ended"):
            await child
    assert (observer or memory).get_tuple(config) is None


async def test_async_scope_drains_unawaited_saver_children_on_repeated_cancel(activity_stores, monkeypatch):
    from langgraph.checkpoint.base import empty_checkpoint

    memory, observer = activity_stores
    thread = uuid4().hex
    config = {"configurable": {"thread_id": thread, "checkpoint_ns": ""}}
    started = asyncio.Event()
    release = Event()
    children = []
    loop = asyncio.get_running_loop()
    put = memory.put

    def blocked_put(*args, **kwargs):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        return put(*args, **kwargs)

    monkeypatch.setattr(memory, "put", blocked_put)

    async def owner():
        async with memory.acheckpoint_activity(thread):
            children.append(asyncio.create_task(memory.aput(config, empty_checkpoint(), {}, {})))
            await started.wait()
            # Simulate LangGraph's final saver task outliving its loop owner.

    operation = asyncio.create_task(owner())
    try:
        await started.wait()
        await asyncio.sleep(0)
        operation.cancel()
        await asyncio.sleep(0)
        operation.cancel()
        await asyncio.sleep(0)
        assert not operation.done()
        if observer is not None:
            with observer.checkpoint_maintenance(thread) as acquired:
                assert not acquired
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(operation, timeout=5)
        await asyncio.gather(*children)
        assert (observer or memory).get_tuple(config) is not None
        with observer.checkpoint_maintenance(thread) if observer else nullcontext(True) as acquired:
            assert acquired
    finally:
        release.set()
        await asyncio.gather(operation, *children, return_exceptions=True)
        memory.delete_thread(thread)
