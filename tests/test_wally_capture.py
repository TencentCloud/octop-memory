"""Exercise the out-of-tree Wally extension without importing a Wally checkout."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sqlite3
import sys
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

PATH = Path(__file__).resolve().parents[1] / "plugins" / "wally" / "backend.py"
spec = importlib.util.spec_from_file_location("wally_octop_capture", PATH)
assert spec and spec.loader
capture = importlib.util.module_from_spec(spec)
spec.loader.exec_module(capture)


@contextmanager
def connection(path):
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.row_factory = sqlite3.Row
        yield conn


@pytest.fixture
def host(tmp_path):
    path = tmp_path / "wally.db"
    with connection(path) as conn:
        conn.executescript("""
        CREATE TABLE chat_conversations(id INTEGER PRIMARY KEY, owner TEXT, project_conversation_id INTEGER);
        INSERT INTO chat_conversations VALUES(1,'alice',NULL),(2,'bob',NULL),(3,'alice',NULL),(4,'unbound',NULL),
            (5,'alice',1),(6,'alice',NULL);
        CREATE TABLE code_assistant_records(username TEXT, conversation_id TEXT, source TEXT,
            status TEXT, workflow_status TEXT);
        INSERT INTO code_assistant_records VALUES('alice','6','platform','in_progress','running');
        CREATE TABLE chat_messages(
            id INTEGER PRIMARY KEY, conversation_id INTEGER, role TEXT, executor TEXT, content TEXT,
            status TEXT DEFAULT 'done', error TEXT DEFAULT '', created_at TEXT DEFAULT '2025-01-01T00:00:00+00:00',
            reasoning TEXT DEFAULT 'SECRET', tool_events TEXT DEFAULT 'SECRET', attachments TEXT DEFAULT 'SECRET');
        CREATE TABLE task_cli_traces(message_id INTEGER);
        CREATE TABLE repo_development_plans(message_id INTEGER);
        CREATE TABLE extension_states(extension_id TEXT PRIMARY KEY, enabled INTEGER, updated_at TEXT);
        """)
    return SimpleNamespace(data_dir=tmp_path, db_path=path)


def turn(host, label, cid=1, executor="wally-harness", status="done", error=""):
    with connection(host.db_path) as conn:
        conn.execute(
            "INSERT INTO chat_messages(conversation_id,role,content) VALUES(?,'user',?)", (cid, label + " prompt")
        )
        return conn.execute(
            """INSERT INTO chat_messages(conversation_id,role,executor,content,status,error)
            VALUES(?,'assistant',?,?,?,?)""",
            (cid, executor, label + " answer", status, error),
        ).lastrowid


@pytest.fixture
def config(tmp_path, monkeypatch):
    cfg = {
        "url": "https://memory.example.com/mcp/",
        "instance": "local",
        "owners": {"alice": {"space": "a", "token": "first"}, "bob": {"space": "b", "token": "second"}},
    }
    path = tmp_path / "config.json"
    path.write_text(json.dumps(cfg))
    monkeypatch.setenv("OCTOP_WALLY_CONFIG", str(path))
    return capture._config(path)


@pytest.fixture
async def sink():
    calls = []

    def handle(request):
        assert str(request.url) == "https://memory.example.com/mcp/"
        assert b"SECRET" not in request.content
        params = json.loads(request.content)["params"]
        assert params["name"] == "memory_capture"
        calls.append((request.headers["authorization"], request.headers["x-octop-space"], params["arguments"]))
        return httpx.Response(200, text='event: message\ndata: {"result":{"structuredContent":{"accepted":2}}}\n\n')

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        yield client, calls


async def test_owner_and_execution_filters_and_late_approval(host, config, sink):
    client, calls = sink

    async def poll():
        for owner in config["owners"]:
            await capture._poll(connection, host, config, owner, client, lambda: True)

    turn(host, "history")
    await poll()
    pending = turn(host, "waiting", status="streaming")
    turn(host, "active", cid=3)
    turn(host, "hosted", cid=2, executor="codebuddy")
    turn(host, "unauthorized", cid=4)
    turn(host, "wrong channel", executor="api")
    turn(host, "/wally-init")
    turn(host, "automated child", cid=5)
    turn(host, "active SOP", cid=6)
    turn(host, "[完全自动 · 自动选择推荐项]")
    turn(host, "cancel", status="stopped")
    turn(host, "failure", status="error")
    turn(host, "partial", error="interrupted")
    task, plan = turn(host, "task"), turn(host, "plan")
    with connection(host.db_path) as conn:
        conn.execute("INSERT INTO task_cli_traces VALUES(?)", (task,))
        conn.execute("INSERT INTO repo_development_plans VALUES(?)", (plan,))
        conn.execute("""INSERT INTO chat_messages(conversation_id,role,content,executor)
                        VALUES(1,'assistant','orphan','wally-harness')""")
    await poll()
    await poll()
    assert [(token, space, args["source"]) for token, space, args in calls] == [
        ("Bearer first", "a", "wally-harness"),
        ("Bearer second", "b", "wally-codebuddy"),
    ]
    with connection(host.db_path) as conn:
        conn.execute("UPDATE chat_messages SET status='done' WHERE id=?", (pending,))
    await poll()
    await poll()
    assert len(calls) == 3
    for (_, _, args), label in zip(calls, ("active", "hosted", "waiting"), strict=True):
        assert args["extract"] is True
        assert args["session_id"].startswith(args["source"] + ":server:")
        assert "alice" not in args["session_id"] and "bob" not in args["session_id"]
        question, answer = args["events"]
        assert [question["event_type"], answer["event_type"]] == ["user_message", "assistant_message"]
        assert question["content"] == label + " prompt" and answer["content"] == label + " answer"
        assert question["payload"]["turn_id"] == answer["payload"]["turn_id"]
        assert question["payload"]["src_key"] != answer["payload"]["src_key"]
    for state in (host.data_dir / capture.EXTENSION).glob("*.json"):
        assert set(json.loads(state.read_text())) == {"last", "pending", "activation"}


async def test_failed_receipt_retries_same_ids_and_zero_accepted_commits(host, config):
    requests = []
    responses = iter(
        [{"isError": True}, {"structuredContent": {"accepted": 2}}, {}, {"structuredContent": {"accepted": 0}}]
    )

    def handle(request):
        requests.append(request.content)
        return httpx.Response(200, json={"result": next(responses)})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:

        async def poll():
            await capture._poll(connection, host, config, "alice", client, lambda: True)

        await poll()
        turn(host, "retry")
        turn(host, "unrelated", cid=3)
        for _ in range(4):
            await poll()
    assert len(requests) == 4
    assert requests[0] == requests[2] == requests[3]
    assert b"unrelated" in requests[1]


async def test_extension_lifespan_respects_pause_and_restart(host, config, sink, monkeypatch):
    client, calls = sink
    ext = SimpleNamespace(enabled=True, status="loaded")
    app = FastAPI()
    app.state.extension_manager = SimpleNamespace(get=lambda _: ext)
    monkeypatch.setitem(sys.modules, "wally_open", SimpleNamespace(db=SimpleNamespace(get_connection=connection)))
    monkeypatch.setattr(capture, "POLL_SECONDS", 0.01)
    factory = httpx.AsyncClient
    monkeypatch.setattr(capture.httpx, "AsyncClient", lambda **kw: factory(transport=client._transport))
    ext.router = capture.build_router(host)
    app.include_router(ext.router)
    async with app.router.lifespan_context(app):
        turn(host, "immediate")
        async with asyncio.timeout(3):
            while not calls:
                await asyncio.sleep(0.01)
        ext.enabled = False
        turn(host, "disabled")
    with connection(host.db_path) as conn:
        conn.execute("INSERT INTO extension_states VALUES(?,1,'new activation')", (capture.EXTENSION,))
    ext.enabled = True
    async with app.router.lifespan_context(app):
        turn(host, "after")
        async with asyncio.timeout(3):
            while len(calls) < 2:
                await asyncio.sleep(0.01)
    assert [args["events"][0]["content"] for _, _, args in calls] == ["immediate prompt", "after prompt"]


@pytest.mark.parametrize("key", ["space", "token"])
def test_config_rejects_shared_bindings_without_disclosing_secrets(tmp_path, config, key):
    config["owners"]["bob"][key] = config["owners"]["alice"][key]
    (tmp_path / "config.json").write_text(json.dumps(config))
    with pytest.raises(ValueError, match="OCTOP_WALLY_CONFIG") as error:
        capture.build_router(None)
    assert "first" not in str(error.value)


def test_missing_config_has_no_background_worker(monkeypatch):
    monkeypatch.delenv("OCTOP_WALLY_CONFIG", raising=False)
    assert not capture.build_router(None).routes


async def test_binding_changes_discard_pending_and_do_not_restore_old_cursors(host, config, sink):
    client, calls = sink

    async def poll():
        await capture._poll(connection, host, config, "alice", client, lambda: True)

    await poll()
    pending = turn(host, "first assignment", status="streaming")
    await poll()
    config["owners"]["alice"] = {"space": "new", "token": "rotate"}
    await poll()
    with connection(host.db_path) as conn:
        conn.execute("UPDATE chat_messages SET status='done' WHERE id=?", (pending,))
    turn(host, "second assignment")
    await poll()
    config["owners"]["alice"] = {"space": "a", "token": "first"}
    await poll()
    turn(host, "after rotation")
    await poll()
    assert [(space, args["events"][0]["content"]) for _, space, args in calls] == [
        ("new", "second assignment prompt"),
        ("a", "after rotation prompt"),
    ]


@dataclass(frozen=True)
class CliRequest:
    owner: str = "alice"
    conversation_id: int = 1
    cli_id: str = "codebuddy"
    prompt: str = "private CLI context and original prompt"
    fresh_session_prompt: str = "private full context and original prompt"
    native_init: bool = False


@pytest.fixture
def routes(monkeypatch):
    def prepare(cfg, **kwargs):
        return kwargs

    def start(cfg, broker, req, reservation, **kwargs):
        return req

    modules = SimpleNamespace(
        harness_adapter=SimpleNamespace(prepare_harness_message=prepare),
        cli_turn=SimpleNamespace(start=start),
        db=SimpleNamespace(get_connection=connection),
    )
    monkeypatch.setitem(sys.modules, "wally_open", modules)
    return modules


async def test_recall_uses_owner_text_preserves_harness_prefix_and_cli_fallback(host, config, routes, monkeypatch):
    calls = []

    async def respond(request):
        body = json.loads(request.content)["params"]
        calls.append((request.headers["authorization"], request.headers["x-octop-space"], body))
        hits = [
            {"layer": "raw", "snippet": "private raw"},
            {"layer": "candidate", "snippet": "pending"},
            {"layer": "atom", "snippet": "Use approved settings."},
        ]
        return httpx.Response(200, json={"result": {"structuredContent": {"hits": hits}}})

    original = routes.harness_adapter.prepare_harness_message
    cli_start = routes.cli_turn.start
    ext = SimpleNamespace(enabled=True, status="loaded")
    app = FastAPI()
    app.state.extension_manager = SimpleNamespace(get=lambda _: ext)
    factory = httpx.AsyncClient
    monkeypatch.setattr(capture.httpx, "AsyncClient", lambda **kw: factory(transport=httpx.MockTransport(respond)))
    ext.router = capture.build_router(host)
    app.include_router(ext.router)
    async with app.router.lifespan_context(app):
        prepare, start = routes.harness_adapter.prepare_harness_message, routes.cli_turn.start
        request = CliRequest()
        turn(host, "original", executor="codebuddy", status="streaming")
        kwargs = dict(owner="bob", conversation_id=2, content="database choice?", extra_prompt_prefix="existing prefix")
        result = await asyncio.to_thread(prepare, host, **kwargs)
        assert result["content"] == kwargs["content"]
        assert result["extra_prompt_prefix"].startswith("existing prefix\n\n" + capture.MARKER)
        updated = await asyncio.to_thread(start, host, None, request, None)
        assert updated.prompt.endswith(request.prompt)
        assert updated.fresh_session_prompt.endswith(request.fresh_session_prompt)
        for text in (result["extra_prompt_prefix"], updated.prompt, updated.fresh_session_prompt):
            assert text.count("Use approved settings.") == 1 and "pending" not in text and "private raw" not in text
        assert request == CliRequest()
        assert [call[:2] for call in calls] == [("Bearer second", "b"), ("Bearer first", "a")]
        for (_, _, body), query in zip(calls, ("database choice?", "original prompt"), strict=True):
            assert body == {"name": "memory_search", "arguments": {"query": query, "corpus": "atom", "max_results": 5}}

        for overrides in (
            {"conversation_id": 1},
            {"owner": "alice", "conversation_id": 5},
            {"owner": "alice", "conversation_id": 6},
            {"owner": "unbound", "conversation_id": 4},
            {"content": "/wally-init"},
            {"override_prompt": "system task"},
            {"content": "[完全自动 · 自动选择推荐项] Auto"},
        ):
            args = {**kwargs, **overrides}
            assert await asyncio.to_thread(prepare, host, **args) == args
        for other in (
            replace(request, cli_id="other"),
            replace(request, native_init=True),
            replace(request, owner="bob"),
        ):
            assert await asyncio.to_thread(start, host, None, other, None) is other
        assert await asyncio.to_thread(prepare, SimpleNamespace(), **kwargs) == kwargs
        ext.enabled = False
        assert await asyncio.to_thread(prepare, host, **kwargs) == kwargs
        ext.enabled = True
        ext.router = capture.build_router(host)  # A rescan of unchanged settings stays live.
        assert capture.MARKER in (await asyncio.to_thread(prepare, host, **kwargs))["extra_prompt_prefix"]
        current = ext.router
        config["owners"]["bob"]["token"] = "rotated"
        (host.data_dir / "config.json").write_text(json.dumps(config))
        ext.router = capture.build_router(host)
        assert await asyncio.to_thread(prepare, host, **kwargs) == kwargs
        ext.router = current
        with connection(host.db_path) as conn:
            conn.execute("INSERT INTO extension_states VALUES(?,0,'off')", (capture.EXTENSION,))
        assert await asyncio.to_thread(start, host, None, request, None) is request
        assert len(calls) == 3
    assert routes.harness_adapter.prepare_harness_message is original
    assert routes.cli_turn.start is cli_start


@pytest.mark.parametrize("failure", ["empty", "timeout", "tool", "down"])
async def test_recall_failure_never_blocks_turn(host, config, routes, monkeypatch, failure):
    calls = []

    async def respond(request):
        calls.append(request)
        if failure == "timeout":
            await asyncio.sleep(20)
        if failure == "down":
            raise httpx.ConnectError("unreachable")
        if failure == "tool":
            return httpx.Response(200, json={"result": {"isError": True}})
        return httpx.Response(200, json={"result": {"structuredContent": {"hits": []}}})

    monkeypatch.setattr(capture, "RECALL_SECONDS", 0.15)
    args = dict(owner="alice", conversation_id=1, content="Which database?")
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with capture._recall_hooks(host, config, connection, client, lambda: True):
            async with asyncio.timeout(2):
                result = await asyncio.to_thread(routes.harness_adapter.prepare_harness_message, host, **args)
    assert result == args
    assert len(calls) == 1


async def test_opt_out_keeps_capture_only_namespace_and_skips_hooks(host, config, routes, sink):
    config.update(recall=False, extract=False)
    client, calls = sink
    prepare = routes.harness_adapter.prepare_harness_message
    with capture._recall_hooks(host, config, connection, client, lambda: True):
        assert routes.harness_adapter.prepare_harness_message is prepare
        await capture._poll(connection, host, config, "alice", client, lambda: True)
        turn(host, "private")
        await capture._poll(connection, host, config, "alice", client, lambda: True)
    assert len(calls) == 1
    args = calls[0][2]
    assert not args["extract"] and args["session_id"] == "wally-harness:" + capture._key("local", "alice") + ":1"


async def test_extract_upgrade_skips_old_pending_and_offline_turns(host, config, sink):
    client, calls = sink

    async def poll():
        await capture._poll(connection, host, config, "alice", client, lambda: True)

    config["extract"] = False
    await poll()
    pending = turn(host, "capture only", status="streaming")
    await poll()
    state = json.loads(capture._state(host, config, "alice").read_text())
    assert state["activation"] == capture._key(config["url"], "a", "first", "")
    assert state["pending"] == [pending]
    turn(host, "during downtime")
    config.pop("extract")  # 0.2.0 default
    capture._read(connection, host, config, "alice", prime=True)
    with connection(host.db_path) as conn:
        conn.execute("UPDATE chat_messages SET status='done' WHERE id=?", (pending,))
    turn(host, "new")
    await poll()
    assert len(calls) == 1
    assert calls[0][2]["events"][0]["content"] == "new prompt"


async def test_polling_owners_are_independent_with_no_overlapping_batches(host, config, monkeypatch):
    calls = []
    progressed = asyncio.Event()
    cancelled = asyncio.Event()

    async def poll(connection, host, cfg, owner, client, enabled):
        calls.append(owner)
        if owner == "alice":
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()
        elif calls.count("bob") >= 2:
            progressed.set()

    monkeypatch.setattr(capture, "_poll", poll)
    monkeypatch.setattr(capture, "POLL_SECONDS", 0.01)
    task = asyncio.create_task(capture._watch(FastAPI(), host, config, connection, lambda: True))
    try:
        await asyncio.wait_for(progressed.wait(), timeout=3)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert cancelled.is_set()
    assert calls.count("alice") == 1


async def test_adapter_binds_both_turn_stages_without_a_running_wally_server(config):
    calls = []

    class Memory:
        async def search_atoms(self, binding, prompt, limit):
            calls.append((binding, prompt, limit))
            return [{"layer": "candidate", "snippet": "draft"}, {"layer": "atom", "snippet": "approved"}]

        async def capture(self, binding, arguments):
            calls.append((binding, arguments))

    enabled = True
    adapter = capture.WallyAdapter(config, Memory(), lambda: enabled)
    row = {
        "owner": "alice",
        "id": 17,
        "user_id": 16,
        "status": "done",
        "prompt": "Question",
        "content": "Answer",
        "executor": "codebuddy",
        "conversation_id": 12,
        "user_time": "2025-01-01T00:00:00+00:00",
        "created_at": "2025-01-01T00:00:01+00:00",
    }
    block = await adapter.before_turn("alice", "  Question  ")
    assert "approved" in block and "draft" not in block
    await adapter.after_turn("alice", row)
    binding = config["owners"]["alice"]
    assert calls[0] == (binding, "Question", 5)
    target, sent = calls[1]
    assert target == binding and sent["extract"] is True
    assert sent["session_id"] == f"wally-codebuddy:server:{capture._key('local', 'alice')}:12"
    assert [e["content"] for e in sent["events"]] == ["Question", "Answer"]
    assert [e["payload"]["src_key"] for e in sent["events"]] == ["message:16", "message:17"]
    assert await adapter.before_turn("unknown", "Question") == ""
    assert await adapter.before_turn("alice", "/reset") == ""
    await adapter.after_turn("bob", row)
    await adapter.after_turn("alice", {**row, "status": "streaming"})
    await adapter.after_turn("alice", {**row, "error": "interrupted"})
    enabled = False
    assert await adapter.before_turn("alice", "Question") == ""
    await adapter.after_turn("alice", row)
    assert len(calls) == 2


async def test_wally_callbacks_use_the_same_adapter_contract(host, config, routes, sink, monkeypatch):
    calls = []

    async def before_turn(self, owner, prompt):
        calls.append(("before", owner, prompt))
        return "injected"

    async def after_turn(self, owner, row):
        calls.append(("after", owner, row["prompt"], row["content"]))

    monkeypatch.setattr(capture.WallyAdapter, "before_turn", before_turn)
    monkeypatch.setattr(capture.WallyAdapter, "after_turn", after_turn)
    client, sent = sink
    with capture._recall_hooks(host, config, connection, client, lambda: True):
        await capture._poll(connection, host, config, "alice", client, lambda: True)
        result = await asyncio.to_thread(
            routes.harness_adapter.prepare_harness_message, host, owner="alice", conversation_id=1, content="one prompt"
        )
        assert result["extra_prompt_prefix"] == "injected"
        turn(host, "one")
        await capture._poll(connection, host, config, "alice", client, lambda: True)
    assert calls == [("before", "alice", "one prompt"), ("after", "alice", "one prompt", "one answer")]
    assert not sent


async def test_shutdown_drains_recall_and_retires_saved_wrapper(host, config, routes, monkeypatch):
    started, stopped = asyncio.Event(), asyncio.Event()
    calls, clients = [], []

    async def respond(request):
        calls.append(request)
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    factory = httpx.AsyncClient

    def make_client(**kwargs):
        client = factory(transport=httpx.MockTransport(respond), **kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(capture.httpx, "AsyncClient", make_client)
    args = dict(owner="alice", conversation_id=1, content="Question")
    original = routes.harness_adapter.prepare_harness_message
    async with capture._run_extension(FastAPI(), host, config, connection, lambda: True):
        wrapper = routes.harness_adapter.prepare_harness_message
        waiting = asyncio.create_task(asyncio.to_thread(wrapper, host, **args))
        await asyncio.wait_for(started.wait(), timeout=2)
    assert stopped.is_set()
    assert all(client.is_closed for client in clients)
    assert routes.harness_adapter.prepare_harness_message is original
    assert await asyncio.wait_for(waiting, timeout=1) == args
    assert await asyncio.to_thread(wrapper, host, **args) == args
    assert len(calls) == 1


@pytest.mark.parametrize("status", [413, 503])
async def test_transport_rejection_scope_and_retry(host, config, status):
    sent = []

    def respond(request):
        args = json.loads(request.content)["params"]["arguments"]
        sent.append(args["events"][0]["content"])
        if len(sent) == 1:
            return httpx.Response(status)
        return httpx.Response(200, json={"result": {"structuredContent": {"accepted": 2}}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:

        async def poll():
            await capture._poll(connection, host, config, "alice", client, lambda: True)

        await poll()
        turn(host, "first")
        turn(host, "second", cid=3)
        if status == 503:
            with pytest.raises(httpx.HTTPStatusError):
                await poll()
            assert sent == ["first prompt"]
        else:
            await poll()
            assert sent == ["first prompt", "second prompt"]
        await poll()
        await poll()
        assert sent.count("first prompt") == 2
        assert sent.count("second prompt") == 1
