"""Exercise native PG checkpoint pruning on a dedicated PostgreSQL database."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime, timedelta
from io import BytesIO
from threading import Event
from typing import Annotated, Any, TypedDict
from uuid import uuid4

import pytest

from octop_memory.core import Memory
from octop_memory.pipeline.lifecycle.checkpoint_gc import _cutoff_checkpoint_id, prune_checkpoints


@pytest.fixture
def store(postgres_dsn):
    pytest.importorskip("langgraph.checkpoint.postgres")
    memory = Memory(f"retention_{uuid4().hex}", backend="postgres", backend_config={"dsn": postgres_dsn})
    thread = uuid4().hex
    try:
        yield memory, thread
    finally:
        try:
            memory.delete_thread(thread)
        finally:
            if memory._checkpointer_pool is not None:
                memory._checkpointer_pool.close()
            memory.backend.close()


def _config(thread: str, ns: str = "") -> dict[str, Any]:
    return {"configurable": {"thread_id": thread, "checkpoint_ns": ns}}


def test_snapshots_messages_without_changing_native_versions(store):
    from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage
    from langgraph.checkpoint.serde.types import _DeltaSnapshot
    from langgraph.graph import END, START, StateGraph
    from langgraph.pregel._checkpoint import channels_from_checkpoint

    memory, thread = store
    delta = pytest.importorskip("langgraph.channels.delta").DeltaChannel
    reducer = pytest.importorskip("langgraph.graph.message")._messages_delta_reducer
    channel = delta(reducer, list, snapshot_frequency=200)
    schema = TypedDict("State", {"messages": Annotated[list, channel]})  # noqa: UP013 - runtime channel definition
    graph = (
        StateGraph(schema)
        .add_node("reply", lambda state: {"messages": [AIMessage(content="reply", id="answer")]})
        .add_edge(START, "reply")
        .add_edge("reply", END)
        .compile(checkpointer=memory)
    )
    config = _config(thread)
    for i in range(10):
        graph.invoke({"messages": [HumanMessage(content=f"turn {i}", id=str(i))]}, config)
    graph.invoke({"messages": [RemoveMessage(id="0")]}, config)
    original = list(memory.list(config))
    retained = original[:5]
    boundary = retained[-1]
    assert "messages" not in boundary.checkpoint["channel_values"]

    def states():
        snaps = [graph.get_state(row.config) for row in retained] + [graph.get_state(config)]
        return [(s.values, s.next, s.tasks, s.interrupts, s.metadata) for s in snaps]

    before = states()
    args = {"thread_id": thread, "keep_last": 5, "messages_channel": channel, "offline": True}
    preview = prune_checkpoints(memory, **args, dry_run=True)
    assert preview.checkpoints_deleted == len(original) - 5
    assert list(memory.list(config)) == original
    actual = prune_checkpoints(memory, **args)
    assert actual.checkpoints_deleted == preview.checkpoints_deleted
    assert actual.writes_deleted == preview.writes_deleted
    assert states() == before
    for row in retained:
        updated = memory.get_tuple(row.config)
        assert updated.checkpoint["channel_versions"] == row.checkpoint["channel_versions"]
        assert updated.pending_writes == row.pending_writes
    updated = memory.get_tuple(boundary.config)
    assert updated.parent_config is None
    assert isinstance(updated.checkpoint["channel_values"]["messages"], _DeltaSnapshot)
    # Simulate a reader obtaining the old boundary tuple, then crossing the
    # commit before it asks the saver for ancestor replay.
    channels, _ = channels_from_checkpoint(graph.channels, boundary.checkpoint, saver=memory, config=boundary.config)
    assert channels["messages"].get() == before[-2][0]["messages"]
    assert prune_checkpoints(memory, **args).checkpoints_deleted == 0
    output = graph.invoke({"messages": [HumanMessage(content="next", id="new")]}, config)
    assert [m.content for m in output["messages"] if isinstance(m, HumanMessage)] == [
        *(f"turn {i}" for i in range(1, 10)),
        "next",
    ]


def test_age_window_pending_and_subgraph_policy(store):
    from langchain_core.messages import AIMessage
    from langgraph.checkpoint.base import empty_checkpoint

    memory, thread = store
    now = datetime.now(UTC)

    def put(config, days):
        cp = empty_checkpoint()
        cp["id"] = _cutoff_checkpoint_id(now - timedelta(days=days))
        cp["channel_values"]["messages"] = [AIMessage(content="done", id="answer")]
        cp["channel_versions"]["messages"] = days
        return memory.put(config, cp, {}, {"messages": days})

    root = _config(thread)
    for age in (30, 20, 10, 5, 0):
        root = put(root, age)
    subgraph = put(_config(thread, f"tools:{uuid4()}"), 15)
    args = {"thread_id": thread, "keep_last": 2, "keep_days": 7, "now": now, "offline": True}
    assert prune_checkpoints(memory, **args).checkpoints_deleted == 0
    assert prune_checkpoints(memory, **args, drop_subgraph_streams=True).checkpoints_deleted == 0
    with pytest.raises(ValueError, match="only on SQLite"):
        prune_checkpoints(memory, **args, drop_subgraph_streams=True, force_drop_subgraphs=True)
    memory.put_writes(root, [("__interrupt__", [])], "paused")
    args.update(keep_last=1, keep_days=0)
    assert prune_checkpoints(memory, **args, drop_subgraph_streams=True).parent_prunes_skipped == 1
    assert len(list(memory.list(_config(thread)))) == 5
    root = put(root, -1)
    preview = prune_checkpoints(memory, **args, drop_subgraph_streams=True, dry_run=True)
    # The age window retains the two newest checkpoints even with keep_last=1.
    assert preview.checkpoints_deleted == 0
    args["keep_days"] = None
    preview = prune_checkpoints(memory, **args, drop_subgraph_streams=True, dry_run=True)
    stats = prune_checkpoints(memory, **args, drop_subgraph_streams=True)
    assert stats.checkpoints_deleted == preview.checkpoints_deleted == 6
    assert stats.streams_dropped == 1
    assert memory.get_tuple(subgraph) is None
    assert len(list(memory.list(_config(thread)))) == 1


@pytest.mark.parametrize("table", ["checkpoints", "checkpoint_blobs", "checkpoint_writes"])
def test_defers_when_a_writer_holds_target_thread_rows(store, postgres_dsn, table):
    import psycopg
    from langgraph.checkpoint.base import empty_checkpoint
    from psycopg import sql

    memory, thread = store
    config = _config(thread)
    for step in range(3):
        checkpoint = empty_checkpoint()
        checkpoint["channel_values"]["value"] = [step]
        checkpoint["channel_versions"]["value"] = str(step)
        config = memory.put(config, checkpoint, {}, {"value": str(step)})
        memory.put_writes(config, [("value", step)], "task")
    with closing(psycopg.connect(postgres_dsn)) as other, other.transaction():
        assert other.execute(
            sql.SQL("SELECT 1 FROM {} WHERE thread_id = %s LIMIT 1 FOR UPDATE").format(sql.Identifier(table)),
            (thread,),
        ).fetchall()
        result = prune_checkpoints(memory, thread_id=thread, keep_last=1, offline=True)
        assert result.checkpoints_deleted == 0
        assert result.parent_prunes_skipped == 1
        from octop_memory.adapters.cli.thread_cmd import _stats_to_json

        assert '"parent_prunes_skipped": 1' in _stats_to_json(result)
    assert prune_checkpoints(memory, thread_id=thread, keep_last=1, offline=True).checkpoints_deleted == 2


def test_pruning_does_not_block_another_threads_saver_writes(store, postgres_dsn, monkeypatch):
    import psycopg
    from langgraph.checkpoint.base import create_checkpoint, empty_checkpoint
    from langgraph.checkpoint.postgres import PostgresSaver
    from psycopg.rows import dict_row

    from octop_memory.storage.backends import postgres_checkpoint_retention as retention

    memory, thread = store
    other_thread = uuid4().hex
    config = _config(thread)
    for step in range(3):
        config = memory.put(config, create_checkpoint(empty_checkpoint(), None, step), {}, {})
    locked = Event()
    proceed = Event()
    original = retention._prune_thread

    def pause_after_locks(*args, **kwargs):
        locked.set()
        assert proceed.wait(5), "test did not release the paused maintenance transaction"
        return original(*args, **kwargs)

    monkeypatch.setattr(retention, "_prune_thread", pause_after_locks)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(prune_checkpoints, memory, thread_id=thread, keep_last=1, offline=True)
            try:
                assert locked.wait(5), "maintenance did not acquire its target row locks"
                with closing(psycopg.connect(postgres_dsn, autocommit=True, row_factory=dict_row)) as conn:
                    # This saver must finish while the maintenance transaction
                    # remains open; a shared-table write lock fails this check.
                    conn.execute("SET lock_timeout = '1s'")
                    saver = PostgresSaver(conn)
                    checkpoint = empty_checkpoint()
                    checkpoint["channel_values"]["value"] = ["other agent"]
                    checkpoint["channel_versions"]["value"] = "1"
                    saved = saver.put(_config(other_thread), checkpoint, {}, {"value": "1"})
                    saver.put_writes(saved, [("value", "pending")], "other-task")
                    assert saver.get_tuple(saved).checkpoint["channel_values"]["value"] == ["other agent"]
            finally:
                proceed.set()
            assert future.result(timeout=5).checkpoints_deleted == 2
    finally:
        memory.delete_thread(other_thread)


def test_pruning_leaves_shared_integer_versions_available_to_a_retained_branch(store):
    from langchain_core.messages import HumanMessage
    from langgraph.checkpoint.base import empty_checkpoint
    from langgraph.checkpoint.serde.types import _DeltaSnapshot
    from langgraph.pregel._checkpoint import channels_from_checkpoint

    memory, thread = store
    delta = pytest.importorskip("langgraph.channels.delta").DeltaChannel
    reducer = pytest.importorskip("langgraph.graph.message")._messages_delta_reducer
    channel = delta(reducer, list)
    earlier = HumanMessage(content="original", id="a")
    branch = HumanMessage(content="branch", id="b")
    followup = HumanMessage(content="followup", id="c")

    def put(parent, version, messages=None):
        cp = empty_checkpoint()
        cp["v"] = 4
        cp["channel_versions"]["messages"] = version
        if messages is not None:
            cp["channel_values"]["messages"] = _DeltaSnapshot(messages)
        return memory.put(parent, cp, {}, {"messages": version})

    base = put(_config(thread), 1, [earlier])
    put(base, 3)
    alternate = put(base, 2, [branch])
    result = prune_checkpoints(memory, thread_id=thread, keep_last=2, messages_channel=channel, offline=True)
    assert result.checkpoints_deleted == 0
    assert memory.get_tuple(base) is not None
    memory.put_writes(alternate, [("messages", [followup])], "next")
    target = put(alternate, memory.get_next_version(2, None))
    saved = memory.get_tuple(target)
    channels, _ = channels_from_checkpoint({"messages": channel}, saved.checkpoint, saver=memory, config=target)
    assert channels["messages"].get() == [branch, followup]


def test_shared_store_requires_an_explicit_thread_and_leaves_other_agent_untouched(store, postgres_dsn):
    import psycopg
    from click.testing import CliRunner
    from langgraph.checkpoint.base import empty_checkpoint

    from octop_memory.adapters.cli.thread_cmd import thread_group
    from octop_memory.application.checkpoint_maintenance import run_checkpoint_retention
    from octop_memory.pipeline.lifecycle.maintenance import run_idle_maintenance

    memory, thread = store
    other = Memory(f"other_agent_{uuid4().hex}", backend="postgres", backend_config={"dsn": postgres_dsn})
    other_thread = uuid4().hex

    def rows(conn, tid):
        return [
            conn.execute(f"SELECT * FROM {table} WHERE thread_id = %s ORDER BY 1, 2, 3, 4", (tid,)).fetchall()
            for table in ("checkpoints", "checkpoint_writes", "checkpoint_blobs")
        ]

    try:
        for agent, tid in ((memory, thread), (other, other_thread)):
            config = _config(tid)
            for version in range(4):
                cp = empty_checkpoint()
                cp["channel_values"]["value"] = [version]
                cp["channel_versions"]["value"] = version
                config = agent.put(config, cp, {}, {"value": version})
                agent.put_writes(config, [("value", str(version))], "task")

        with psycopg.connect(postgres_dsn, autocommit=True) as conn:
            before = {tid: rows(conn, tid) for tid in (thread, other_thread)}
            assert all(len(table) == 4 for agent_rows in before.values() for table in agent_rows)
            assert run_checkpoint_retention(memory, keep_last=1) is None
            idle = run_idle_maintenance(memory)
            assert idle.prune_error is None
            assert idle.prune.threads_scanned == 0
            assert prune_checkpoints(memory, keep_last=1, dry_run=True).threads_scanned == 0
            with pytest.raises(ValueError, match="explicit thread_id"):
                prune_checkpoints(memory, keep_last=1, offline=True)
            runner = CliRunner()
            cli_config = {"backend": "postgres", "namespace": memory.namespace, "dsn": postgres_dsn, "db": ""}
            help_result = runner.invoke(thread_group, ["prune", "--help"], obj=cli_config)
            assert help_result.exit_code == 0
            assert "--namespace" in help_result.output
            assert "historical forks" in help_result.output
            result = runner.invoke(thread_group, ["prune", "--dry-run"], obj=cli_config)
            assert result.exit_code == 2
            assert "requires --thread-id" in result.output
            result = runner.invoke(thread_group, ["prune", "--thread-id", thread], obj=cli_config)
            assert result.exit_code == 2
            assert "requires --offline" in result.output
            assert {tid: rows(conn, tid) for tid in before} == before
            actual = prune_checkpoints(memory, keep_last=1, thread_id=thread, offline=True)
            assert actual.threads_scanned == 1
            assert actual.checkpoints_deleted == 3
            assert [len(table) for table in rows(conn, thread)] == [1, 1, 1]
            assert rows(conn, other_thread) == before[other_thread]
    finally:
        try:
            other.delete_thread(other_thread)
        finally:
            if other._checkpointer_pool is not None:
                other._checkpointer_pool.close()
            other.backend.close()


def test_live_fork_keeps_its_parent_chain(store):
    from langgraph.graph import END, START, StateGraph

    memory, thread = store
    started = Event()
    resume = Event()

    class State(TypedDict):
        value: str

    def reply(state: State) -> State:
        if state["value"] == "fork":
            started.set()
            assert resume.wait(10)
        return {"value": state["value"] + "!"}

    graph = StateGraph(State).add_node("reply", reply).add_edge(START, "reply").add_edge("reply", END)
    app = graph.compile(checkpointer=memory)
    config = _config(thread)
    app.invoke({"value": "base"}, config, durability="sync")
    base = memory.get_tuple(config)
    for value in ("second", "third", "fourth"):
        app.invoke({"value": value}, config, durability="sync")
    history = list(memory.list(config))
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(app.invoke, {"value": "fork"}, base.config, durability="exit")
        try:
            assert started.wait(10)
            preview = prune_checkpoints(memory, thread_id=thread, keep_last=1, dry_run=True)
            assert preview.checkpoints_deleted > 0
            with pytest.raises(ValueError, match="offline=True"):
                prune_checkpoints(memory, thread_id=thread, keep_last=1)
            assert list(memory.list(config)) == history
        finally:
            resume.set()
        assert future.result(timeout=10) == {"value": "fork!"}
    checkpoints = list(memory.list(config))
    ids = {cp.checkpoint["id"] for cp in checkpoints}
    parents = {cp.parent_config["configurable"]["checkpoint_id"] for cp in checkpoints if cp.parent_config}
    assert len(checkpoints) > len(history)
    assert base.checkpoint["id"] in parents
    assert parents <= ids


@pytest.mark.parametrize(("backend", "force"), [("sqlite", False), ("sqlite", True), ("postgres", False)])
def test_persistent_subgraph_keeps_state_across_turns(backend, force, request, tmp_path):
    from langchain_core.messages import AIMessage
    from langgraph.graph import END, START, StateGraph

    memory, thread = (
        request.getfixturevalue("store")
        if backend == "postgres"
        else (Memory("retention", backend_config={"db_path": str(tmp_path / "memory.db")}), "thread")
    )

    class State(TypedDict, total=False):
        count: int
        messages: list

    child = (
        StateGraph(State)
        .add_node("increment", lambda state: {"count": state.get("count", 0) + 1})
        .add_edge(START, "increment")
        .add_edge("increment", END)
        .compile(checkpointer=True)
    )
    graph = (
        StateGraph(State)
        .add_node("child", child, input_schema=TypedDict("ChildInput", {"messages": list}))
        .add_node("reply", lambda state: {"messages": [AIMessage(content="done")]})
        .add_edge(START, "child")
        .add_edge("child", "reply")
        .add_edge("reply", END)
        .compile(checkpointer=memory)
    )
    config = _config(thread)
    for count in (1, 2):
        assert graph.invoke({"messages": []}, config, durability="sync")["count"] == count
    state = list(memory.list(_config(thread, "child")))
    assert state
    opts = {
        "thread_id": thread,
        "keep_last": 1,
        "drop_subgraph_streams": True,
        "offline": True,
        "force_drop_subgraphs": force,
    }
    assert prune_checkpoints(memory, **opts, dry_run=True).streams_dropped == 0
    assert prune_checkpoints(memory, **opts).checkpoints_deleted == 0
    assert list(memory.list(_config(thread, "child"))) == state
    assert graph.invoke({"messages": []}, config, durability="sync")["count"] == 3


@pytest.mark.parametrize(("backend", "frequency"), [("postgres", 200), ("sqlite", 200), ("postgres", 2)])
def test_completed_task_subgraphs_prune_with_delta_messages(backend, frequency, request, tmp_path):
    from langchain_core.messages import AIMessage, HumanMessage
    from langgraph.checkpoint.serde.types import _DeltaSnapshot
    from langgraph.graph import END, START, StateGraph

    memory, thread = (
        request.getfixturevalue("store")
        if backend == "postgres"
        else (Memory("retention", backend_config={"db_path": str(tmp_path / "memory.db")}), "thread")
    )
    delta = pytest.importorskip("langgraph.channels.delta").DeltaChannel
    reducer = pytest.importorskip("langgraph.graph.message")._messages_delta_reducer
    channel = delta(reducer, list, snapshot_frequency=frequency)
    schema = TypedDict("State", {"messages": Annotated[list, channel]})  # noqa: UP013 - runtime channel definition
    child = (
        StateGraph(schema)
        .add_node("reply", lambda state: {"messages": [AIMessage(content="done")]})
        .add_edge(START, "reply")
        .add_edge("reply", END)
        .compile()
    )
    graph = (
        StateGraph(schema)
        .add_node("child", child)
        .add_edge(START, "child")
        .add_edge("child", END)
        .compile(checkpointer=memory)
    )
    config = _config(thread)
    for i in range(3):
        graph.invoke({"messages": [HumanMessage(content=f"turn {i}")]}, config, durability="sync")
    head = memory.get_tuple(config)
    if frequency == 2:
        assert isinstance(head.checkpoint["channel_values"]["messages"], _DeltaSnapshot)
    else:
        assert "messages" not in head.checkpoint["channel_values"]
    before = graph.get_state(config)
    assert isinstance(before.values["messages"][-1], AIMessage)
    opts = {
        "thread_id": thread,
        "keep_last": 1,
        "drop_subgraph_streams": True,
        "messages_channel": channel if frequency == 200 else None,
        "offline": True,
    }
    preview = prune_checkpoints(memory, **opts, dry_run=True)
    assert preview.streams_dropped == 3
    assert preview.checkpoints_deleted > 0
    assert memory.get_tuple(config) == head
    actual = prune_checkpoints(memory, **opts)
    assert actual.streams_dropped == preview.streams_dropped
    assert actual.checkpoints_deleted == preview.checkpoints_deleted
    assert actual.writes_deleted == preview.writes_deleted
    assert len(list(memory.list(config))) == 1
    after = graph.get_state(config)
    assert (after.values, after.next, after.config) == (before.values, before.next, before.config)
    output = graph.invoke({"messages": [HumanMessage(content="next")]}, config, durability="sync")
    assert output["messages"][: len(before.values["messages"])] == before.values["messages"]
    assert [message.content for message in output["messages"][-2:]] == ["next", "done"]


@pytest.mark.parametrize("legacy_versions", [False, True])
def test_fork_from_pg_boundary_keeps_blobs_and_messages(store, monkeypatch, legacy_versions):
    from langchain_core.messages import AIMessage, HumanMessage
    from langgraph.checkpoint.base import BaseCheckpointSaver
    from langgraph.checkpoint.postgres import PostgresSaver
    from langgraph.graph import END, START, StateGraph

    memory, thread = store
    delta = pytest.importorskip("langgraph.channels.delta").DeltaChannel
    reducer = pytest.importorskip("langgraph.graph.message")._messages_delta_reducer
    channel = delta(reducer, list, snapshot_frequency=4)
    schema = TypedDict("State", {"messages": Annotated[list, channel], "files": dict})  # noqa: UP013

    def reply(state):
        text = state["messages"][-1].content
        return {"messages": [AIMessage(content=f"reply:{text}")], "files": {"value": text}}

    app = StateGraph(schema).add_node("reply", reply).add_edge(START, "reply").add_edge("reply", END)
    config = _config(thread)
    memory._ensure_checkpointer()
    raw_saver = PostgresSaver(memory._checkpointer_pool)
    initial_saver = raw_saver if legacy_versions else memory
    if legacy_versions:
        monkeypatch.setattr(raw_saver, "get_next_version", BaseCheckpointSaver.get_next_version.__get__(raw_saver))
    old_graph = app.compile(checkpointer=initial_saver)
    for i in range(5):
        old_graph.invoke({"messages": [HumanMessage(content=f"main:{i}")]}, config, durability="sync")

    graph = app.compile(checkpointer=memory)
    original = list(memory.list(config))
    boundary, main_head = original[6], original[0]
    version_type = int if legacy_versions else str
    assert all(
        isinstance(v, version_type)
        for v in raw_saver.get_tuple(boundary.config).checkpoint["channel_versions"].values()
    )
    opts = {"thread_id": thread, "keep_last": 7, "messages_channel": channel, "offline": True}
    preview = prune_checkpoints(memory, **opts, dry_run=True)
    if not legacy_versions:
        assert preview.checkpoints_deleted > 0
    assert prune_checkpoints(memory, **opts).checkpoints_deleted == preview.checkpoints_deleted
    main_before = graph.get_state(main_head.config).values
    graph.invoke({"messages": [HumanMessage(content="fork:1")]}, boundary.config, durability="sync")
    output = graph.invoke({"messages": [HumanMessage(content="fork:2")]}, config, durability="sync")
    assert graph.get_state(config).values == output
    assert any(isinstance(v, str) for v in raw_saver.get_tuple(config).checkpoint["channel_versions"].values())
    assert output["files"] == {"value": "fork:2"}
    assert output["messages"][-1].content == "reply:fork:2"
    assert graph.get_state(main_head.config).values == main_before


def test_pg_backup_restore_and_reclamation_follow_saver_search_path(postgres_dsn):
    import psycopg
    from langgraph.checkpoint.base import empty_checkpoint
    from psycopg import sql
    from psycopg.conninfo import make_conninfo

    from octop_memory.application.checkpoint_maintenance import backup_postgres_checkpoints
    from octop_memory.pipeline.lifecycle.vacuum import check_storage, compact_vacuum, nudge_vacuum

    dbname = f"retention_{uuid4().hex}"
    name = sql.Identifier(dbname)
    with psycopg.connect(postgres_dsn, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(name))
        dsn = make_conninfo(postgres_dsn, dbname=dbname)
        public = Memory(
            "public_store", backend="postgres", backend_config={"dsn": dsn, "options": "-csearch_path=public"}
        )
        custom = Memory(
            "custom_store",
            backend="postgres",
            backend_config={"dsn": dsn, "options": "-csearch_path=octop_memory,public"},
        )
        try:
            for owner, total in ((public, 2), (custom, 4)):
                config = _config("thread")
                for version in range(total):
                    checkpoint = empty_checkpoint()
                    checkpoint["channel_versions"]["files"] = version
                    checkpoint["channel_values"]["files"] = {"version": version}
                    config = owner.put(config, checkpoint, {}, {"files": version})
                    owner.put_writes(config, [("files", {"version": version})], "task")

            # The same thread name in another physical saver schema is independent.
            with public.checkpoint_activity("thread"):
                with custom.checkpoint_maintenance("thread") as acquired:
                    assert acquired
                with public.checkpoint_maintenance("thread") as acquired:
                    assert not acquired

            result = prune_checkpoints(custom, thread_id="thread", keep_last=1, offline=True)
            assert result.checkpoints_deleted == 3
            assert len(list(public.list(_config("thread")))) == 2
            assert len(list(custom.list(_config("thread")))) == 1
            expected = {f"octop_memory.{table}" for table in ("checkpoints", "checkpoint_blobs", "checkpoint_writes")}
            for stats in (check_storage(custom), nudge_vacuum(custom), compact_vacuum(custom)):
                assert {t.table for t in stats.tables if t.table != "octop_memory.journal"} == expected

            output = BytesIO()
            backup_postgres_checkpoints(custom, output)
            with psycopg.connect(dsn, options="-csearch_path=public", autocommit=True) as conn:
                public_before = conn.execute("SELECT * FROM public.checkpoints ORDER BY checkpoint_id").fetchall()
                for table in ("checkpoints", "checkpoint_blobs", "checkpoint_writes"):
                    conn.execute(sql.SQL("TRUNCATE octop_memory.{}").format(sql.Identifier(table)))
                # Execute the generated COPY commands in a session with a different search path.
                stream = BytesIO(output.getvalue())
                for line in stream:
                    if not line.startswith(b"COPY "):
                        continue
                    assert line.startswith(b'COPY "octop_memory".')
                    assert b' ("thread_id", ' in line
                    with conn.cursor().copy(line.decode()) as copy:
                        for row in stream:
                            if row == b"\\.\n":
                                break
                            copy.write(row)
                assert (
                    conn.execute("SELECT * FROM public.checkpoints ORDER BY checkpoint_id").fetchall() == public_before
                )
                assert custom.get_tuple(_config("thread")).checkpoint["channel_values"]["files"] == {"version": 3}
                assert custom.get_tuple(_config("thread")).pending_writes
        finally:
            for owner in (custom, public):
                if owner._checkpointer_pool is not None:
                    owner._checkpointer_pool.close()
                owner.backend.close()
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(name))


def test_postgres_missing_parent_is_not_an_empty_transcript(store, postgres_dsn):
    from typing import Annotated, TypedDict

    from langchain_core.messages import AIMessage, HumanMessage
    from langgraph.graph import END, START, StateGraph

    from octop_memory.application.checkpoint_maintenance import read_checkpoint_messages
    from octop_memory.storage.backends.checkpoint_retention import CheckpointMessageError

    memory, thread = store
    delta = pytest.importorskip("langgraph.channels.delta").DeltaChannel
    reducer = pytest.importorskip("langgraph.graph.message")._messages_delta_reducer
    channel = delta(reducer, list, snapshot_frequency=200)
    schema = TypedDict("State", {"messages": Annotated[list, channel]})  # noqa: UP013
    app = (
        StateGraph(schema)
        .add_node("reply", lambda _state: {"messages": [AIMessage(content="done")]})
        .add_edge(START, "reply")
        .add_edge("reply", END)
        .compile(checkpointer=memory)
    )
    config = _config(thread)
    for index in range(3):
        app.invoke({"messages": [HumanMessage(content=f"turn {index}")]}, config, durability="sync")
    head = memory.get_tuple(config)
    assert "messages" not in head.checkpoint["channel_values"]
    psycopg = pytest.importorskip("psycopg")
    with psycopg.connect(postgres_dsn, autocommit=True) as connection:
        connection.execute(
            "DELETE FROM checkpoints WHERE thread_id = %s AND checkpoint_id <> %s",
            (thread, head.checkpoint["id"]),
        )
    with pytest.raises(CheckpointMessageError, match="parent is missing"):
        read_checkpoint_messages(memory._checkpointer, thread, messages_channel=channel)


@pytest.mark.parametrize("frequency", [2, 3], ids=["head", "ancestor"])
async def test_missing_message_snapshot_stops_retries_until_restored(store, postgres_dsn, frequency):
    import psycopg
    from langchain_core.messages import AIMessage, HumanMessage
    from langgraph.checkpoint.serde.types import _DeltaSnapshot
    from langgraph.graph import END, START, StateGraph

    from octop_memory.storage.backends.checkpoint_retention import CheckpointMessageError

    memory, thread = store
    delta = pytest.importorskip("langgraph.channels.delta").DeltaChannel
    reducer = pytest.importorskip("langgraph.graph.message")._messages_delta_reducer
    channel = delta(reducer, list, snapshot_frequency=frequency)
    schema = TypedDict("State", {"messages": Annotated[list, channel]})  # noqa: UP013
    app = (
        StateGraph(schema)
        .add_node("reply", lambda _state: {"messages": [AIMessage(content="done")]})
        .add_edge(START, "reply")
        .add_edge("reply", END)
        .compile(checkpointer=memory)
    )
    config = _config(thread)
    for text in ("one", "two"):
        await app.ainvoke({"messages": [HumanMessage(content=text)]}, config, durability="sync")

    # The latest checkpoint either owns the snapshot or needs a parent to replay.
    head = await memory.aget_tuple(config)
    assert ("messages" in head.checkpoint["channel_values"]) == (frequency == 2)
    snapshot = next(
        row
        for row in memory.list(config)
        if isinstance(row.checkpoint["channel_values"].get("messages"), _DeltaSnapshot)
    )
    version = snapshot.checkpoint["channel_versions"]["messages"]
    move = (
        "UPDATE checkpoint_blobs SET version = %s WHERE thread_id = %s AND checkpoint_ns = '' "
        "AND channel = 'messages' AND version = %s"
    )
    with psycopg.connect(postgres_dsn, autocommit=True) as conn:
        assert conn.execute(move, ("hidden", thread, version)).rowcount == 1
        try:
            for _ in range(2):
                with pytest.raises(CheckpointMessageError, match="message snapshot"):
                    await app.ainvoke({"messages": [HumanMessage(content="retry")]}, config, durability="sync")
        finally:
            assert conn.execute(move, (version, thread, "hidden")).rowcount == 1

    assert await memory.aget_tuple(config) == head
    result = await app.ainvoke({"messages": [HumanMessage(content="next")]}, config, durability="sync")
    assert [msg.content for msg in result["messages"]] == ["one", "done", "two", "done", "next", "done"]


def test_rejects_message_marker_saved_inside_a_snapshot(store):
    from langgraph.checkpoint.base import empty_checkpoint
    from langgraph.checkpoint.serde.types import _DeltaSnapshot

    from octop_memory.storage.backends.checkpoint_retention import CheckpointMessageError

    memory, thread = store

    def put(parent, version, messages):
        checkpoint = empty_checkpoint()
        checkpoint["channel_values"] = {"messages": _DeltaSnapshot(messages), "ready": True}
        checkpoint["channel_versions"] = {"messages": version, "ready": version}
        return memory.put(parent, checkpoint, {}, checkpoint["channel_versions"])

    valid = put(_config(thread), 1, [])
    saved = put(valid, 2, True)
    with pytest.raises(CheckpointMessageError, match="message snapshot"):
        memory.get_tuple(saved)
    stats = prune_checkpoints(memory, thread_id=thread, keep_last=1, skip_pending=True, offline=True)
    assert stats.checkpoints_deleted == 0
    assert memory.get_tuple(valid).checkpoint["channel_values"] == {"messages": _DeltaSnapshot([]), "ready": True}
