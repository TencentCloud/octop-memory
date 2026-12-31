from __future__ import annotations

import importlib.util
import json
import threading
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, patch


def _load_provider_module() -> ModuleType:
    path = Path(__file__).resolve().parents[1] / "plugins" / "hermes" / "octopmemory" / "__init__.py"
    spec = importlib.util.spec_from_file_location("octopmemory_hermes_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_cli_module() -> ModuleType:
    path = Path(__file__).resolve().parents[1] / "plugins" / "hermes" / "octopmemory" / "cli.py"
    spec = importlib.util.spec_from_file_location("octopmemory_hermes_cli_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_installer_module() -> ModuleType:
    path = Path(__file__).resolve().parents[1] / "plugins" / "hermes" / "octopmemory" / "installer.py"
    spec = importlib.util.spec_from_file_location("octopmemory_hermes_installer_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_mod = _load_provider_module()
_cli_mod = _load_cli_module()
_installer_mod = _load_installer_module()
OctopMemoryProvider = _mod.OctopMemoryProvider
register = _mod.register


def test_register_captures_provider() -> None:
    class Ctx:
        def __init__(self) -> None:
            self.provider = None

        def register_memory_provider(self, provider: object) -> None:
            self.provider = provider

    ctx = Ctx()
    register(ctx)

    assert isinstance(ctx.provider, OctopMemoryProvider)


def test_provider_initializes_and_exposes_tools(tmp_path: Path) -> None:
    provider = OctopMemoryProvider()

    provider.initialize("sess_1", hermes_home=str(tmp_path), platform="cli")

    assert provider.name == "octopmemory"
    assert provider.is_available() is True
    tool_names = {schema["name"] for schema in provider.get_tool_schemas()}
    assert {"memory_search", "memory_get"}.issubset(tool_names)


def test_config_schema_exposes_effective_recall_capture_privacy_fields() -> None:
    keys = {field["key"] for field in OctopMemoryProvider().get_config_schema()}

    assert {
        "profile",
        "namespace",
        "db_path",
        "recall.raw_policy",
        "recall.default_max_results",
        "recall.default_corpus",
        "recall.layer_order",
        "capture.include_roles",
        "capture.min_message_chars",
        "capture.include_tool_results",
        "capture.skip_memory_echo",
        "capture.host_files_watcher",
        "host_files_root",
        "host_files_allow",
        "privacy.redact_secrets",
        "privacy.redact_patterns",
        "privacy.store_raw_content",
        "privacy.store_tool_payloads",
    }.issubset(keys)


def test_save_config_expands_dotted_keys_and_coerces_values(tmp_path: Path) -> None:
    provider = OctopMemoryProvider()

    provider.save_config(
        {
            "profile": "privacy",
            "namespace": "hermes__custom",
            "recall.raw_policy": "never",
            "recall.default_max_results": "3",
            "recall.default_corpus": "memory",
            "recall.layer_order": "atom,page,raw",
            "capture.include_roles": "user,tool",
            "capture.min_message_chars": "25",
            "capture.include_tool_results": "true",
            "capture.skip_memory_echo": "false",
            "privacy.redact_secrets": "false",
            "privacy.redact_patterns": "internal-[A-Z]+,secret-[0-9]+",
            "privacy.store_raw_content": "false",
            "privacy.store_tool_payloads": "true",
        },
        str(tmp_path),
    )

    saved = json.loads((tmp_path / "octopmemory.json").read_text(encoding="utf-8"))
    assert saved["profile"] == "privacy"
    assert saved["namespace"] == "hermes__custom"
    assert saved["recall"] == {
        "raw_policy": "never",
        "default_max_results": 3,
        "default_corpus": "memory",
        "layer_order": ["atom", "page", "raw"],
    }
    assert saved["capture"] == {
        "include_roles": ["user", "tool"],
        "min_message_chars": 25,
        "include_tool_results": True,
        "skip_memory_echo": False,
    }
    assert saved["privacy"] == {
        "redact_secrets": False,
        "redact_patterns": ["internal-[A-Z]+", "secret-[0-9]+"],
        "store_raw_content": False,
        "store_tool_payloads": True,
    }


def test_turn_adapter_preserves_capture_contract_without_triggering_extraction(tmp_path: Path) -> None:
    provider = OctopMemoryProvider()
    provider.initialize("original", hermes_home=str(tmp_path))
    try:
        adapter = provider._require_adapter()
        assert isinstance(adapter, _mod.HermesAdapter)
        bridge = provider._require_bridge()
        user = "My Hermes project database uses PostgreSQL."
        answer = "I will keep this in mind."
        with patch.object(bridge, "handle", wraps=bridge.handle) as rpc:
            adapter.after_turn(user, answer, session_id="explicit", messages_count=3)
        rpc.assert_called_once()
        request = rpc.call_args.args[0]
        assert request["method"] == "capture"
        params = request["params"]
        assert params["host"] == "hermes" and params["session_id"] == "explicit"
        question, reply = params["events"]
        assert question["id"] != reply["id"]
        for event, role, text in ((question, "user", user), (reply, "assistant", answer)):
            assert event["event_type"] == f"{role}_message"
            assert event["content"] == text
            assert event["payload"] == {"role": role, "messages_count": 3}

        query = "What database does the Hermes project use?"
        assert adapter.before_turn(query) == ""
        atom, _, _ = provider._require_memory().create_atom(user, entity_name="Hermes")
        block = adapter.before_turn(query)
        assert f"atom/{atom.id}.md" in block
        assert atom.assertion in block and "raw/" not in block
    finally:
        provider.shutdown()


def test_native_hooks_delegate_and_freeze_session_before_scheduling(tmp_path: Path) -> None:
    (tmp_path / "octopmemory.json").write_text('{"prefetch_limit": 2}', encoding="utf-8")
    provider = OctopMemoryProvider()
    assert provider.prefetch("before initialization") == ""
    provider.sync_turn("before initialization", "reply")
    assert provider._threads == []
    provider.initialize("original", hermes_home=str(tmp_path))
    adapter = provider._require_adapter()
    worker_started = threading.Event()
    release = threading.Event()
    calls = []

    def capture(user_content, assistant_content, **kwargs):
        worker_started.set()
        release.wait(timeout=3)
        calls.append((user_content, assistant_content, kwargs, threading.current_thread()))

    try:
        adapter.before_turn = Mock(return_value="context")
        assert provider.prefetch("question", session_id="original") == "context"
        adapter.before_turn.assert_called_once_with("question", limit=2)
        adapter.after_turn = capture
        history = [{"role": "user", "content": "first"}]
        provider.sync_turn("first", "reply", messages=history)
        assert worker_started.wait(timeout=3)
        provider.on_session_switch("new")
        history.clear()
    finally:
        release.set()
        provider.shutdown()

    assert provider._threads == []
    [(question, answer, metadata, worker)] = calls
    assert (question, answer) == ("first", "reply")
    assert metadata == {"session_id": "original", "messages_count": 1}
    assert worker.daemon and not worker.is_alive()


def test_sync_turn_writes_searchable_raw_events(tmp_path: Path) -> None:
    provider = OctopMemoryProvider()
    provider.initialize("sess_1", hermes_home=str(tmp_path), platform="cli")

    provider.sync_turn(
        "Please remember Hermes adapter uses MemoryProvider.",
        "Confirmed: Hermes adapter uses MemoryProvider for memory integration.",
        session_id="sess_1",
    )
    provider.shutdown()

    result = json.loads(
        provider.handle_tool_call(
            "memory_search",
            {"query": "Hermes adapter MemoryProvider", "maxResults": 5},
        )
    )
    assert result["hits"]
    assert result["hits"][0]["path"].startswith("raw/")


def test_memory_get_returns_json_string(tmp_path: Path) -> None:
    provider = OctopMemoryProvider()
    provider.initialize("sess_1", hermes_home=str(tmp_path), platform="cli")
    provider.sync_turn("Hermes MemoryProvider source text", "Assistant reply long enough", session_id="sess_1")
    provider.shutdown()

    search = json.loads(provider.handle_tool_call("memory_search", {"query": "Hermes MemoryProvider"}))
    path = search["hits"][0]["path"]
    got = json.loads(provider.handle_tool_call("memory_get", {"path": path, "from": 1, "lines": 20}))

    assert got["path"] == path
    assert "Hermes MemoryProvider" in got["excerpt"]


def test_queue_prefetch_is_noop(tmp_path: Path) -> None:
    # queue_prefetch is an intentional no-op: Hermes queues with the finished
    # turn's message but prefetch on the next turn runs with the new message,
    # so a query-keyed warm cache would never hit. It must not spawn work.
    provider = OctopMemoryProvider()
    assert provider.queue_prefetch("anything") is None
    assert provider._threads == []

    provider.initialize("sess_q", hermes_home=str(tmp_path), platform="cli")
    assert provider.queue_prefetch("still a no-op", session_id="sess_q") is None
    assert provider._threads == []
    provider.shutdown()


def test_on_session_switch_updates_id(tmp_path: Path) -> None:
    provider = OctopMemoryProvider()
    provider.initialize("sess_a", hermes_home=str(tmp_path), platform="cli")

    provider.on_session_switch("sess_b")
    provider.shutdown()

    assert provider._session_id == "sess_b"


def test_shutdown_joins_threads_and_stops_host_files(tmp_path: Path) -> None:
    provider = OctopMemoryProvider()
    provider.initialize("sess_s", hermes_home=str(tmp_path), platform="cli")
    provider.sync_turn(
        "Shutdown should join this Hermes background write thread.",
        "Acknowledged reply that is comfortably long enough.",
        session_id="sess_s",
    )
    assert provider._host_files is not None

    provider.shutdown()

    assert provider._threads == []
    assert provider._host_files is None


def test_prefetch_returns_memory_context(tmp_path: Path) -> None:
    provider = OctopMemoryProvider()
    provider.initialize("sess_1", hermes_home=str(tmp_path), platform="cli")
    provider.sync_turn("Hermes prefetch should recall this MemoryProvider fact.", "Acknowledged.", session_id="sess_1")
    provider.shutdown()

    block = provider.prefetch("What did we say about Hermes MemoryProvider?", session_id="sess_1")

    assert block == ""
    assert provider._memory is not None
    provider._memory.store("Hermes uses the MemoryProvider contract.", topic="Hermes")
    block = provider.prefetch("What did we say about Hermes MemoryProvider?", session_id="sess_1")

    assert "OctopMemory Recall" in block
    assert "MemoryProvider" in block


def test_hermes_host_files_default_to_memories_dir(tmp_path: Path) -> None:
    memories = tmp_path / "memories"
    (memories / "topics").mkdir(parents=True)
    (memories / "USER.md").write_text("User profile says Hermes prefers concise status updates.", encoding="utf-8")
    (memories / "topics" / "billing.md").write_text("Billing topic keeps renewal policy notes.", encoding="utf-8")

    provider = OctopMemoryProvider()
    provider.initialize("sess_1", hermes_home=str(tmp_path), platform="cli")

    try:
        search = json.loads(provider.handle_tool_call("memory_search", {"query": "renewal policy", "maxResults": 5}))
        assert any(hit["path"] == "topics/billing.md" for hit in search["hits"])

        got = json.loads(provider.handle_tool_call("memory_get", {"path": "USER.md"}))
        assert "concise status updates" in got["excerpt"]
    finally:
        provider.shutdown()


def test_on_memory_write_and_pre_compress_are_searchable(tmp_path: Path) -> None:
    provider = OctopMemoryProvider()
    provider.initialize("sess_1", hermes_home=str(tmp_path), platform="cli")

    provider.on_memory_write(
        "add",
        "memory",
        "Release window is Tuesday 14:00 and this Hermes memory write is long enough for default capture.",
        {"tool_name": "memory"},
    )
    contribution = provider.on_pre_compress(
        [{"role": "user", "content": "Compression should preserve the deployment runbook."}]
    )
    provider.shutdown()

    assert "OctopMemory" in contribution
    search = json.loads(provider.handle_tool_call("memory_search", {"query": "Release window Tuesday"}))
    assert search["hits"]


def test_sync_turn_respects_capture_filters(tmp_path: Path) -> None:
    (tmp_path / "octopmemory.json").write_text(
        json.dumps({"capture": {"include_roles": ["user"], "min_message_chars": 80}}),
        encoding="utf-8",
    )
    provider = OctopMemoryProvider()
    provider.initialize("sess_1", hermes_home=str(tmp_path), platform="cli")

    provider.sync_turn(
        "Hermes capture filter keeps this long user message because it exceeds the configured length threshold.",
        "Hermes capture filter should drop this long assistant message even though it exceeds threshold.",
        session_id="sess_1",
    )
    provider.shutdown()

    events = provider._require_memory().list_raw(limit=10)
    assert len(events) == 1
    assert events[0].payload["role"] == "user"
    assert "long user message" in events[0].content


def test_sync_turn_respects_privacy_redaction(tmp_path: Path) -> None:
    (tmp_path / "octopmemory.json").write_text(
        json.dumps({"capture": {"min_message_chars": 0}, "privacy": {"redact_secrets": True}}),
        encoding="utf-8",
    )
    provider = OctopMemoryProvider()
    provider.initialize("sess_1", hermes_home=str(tmp_path), platform="cli")

    provider.sync_turn(
        "Hermes privacy should redact api_key=supersecret123 before storing raw content.",
        "Acknowledged.",
        session_id="sess_1",
    )
    provider.shutdown()

    contents = [event.content for event in provider._require_memory().list_raw(limit=10)]
    assert any("[REDACTED]" in content for content in contents)
    assert all("supersecret123" not in content for content in contents)


def test_on_memory_write_respects_store_raw_content_false(tmp_path: Path) -> None:
    (tmp_path / "octopmemory.json").write_text(
        json.dumps({"capture": {"min_message_chars": 0}, "privacy": {"store_raw_content": False}}),
        encoding="utf-8",
    )
    provider = OctopMemoryProvider()
    provider.initialize("sess_1", hermes_home=str(tmp_path), platform="cli")

    provider.on_memory_write(
        "add",
        "memory",
        "Do not persist this private Hermes memory body.",
        {"tool_name": "memory"},
    )

    events = provider._require_memory().list_raw(limit=10)
    assert len(events) == 1
    assert events[0].content == "[raw content disabled by privacy.store_raw_content=false]"
    assert events[0].payload["content_redacted"] is True


def _stats_config(provider) -> dict:
    resp = provider._require_bridge().handle({"jsonrpc": "2.0", "id": 1, "method": "stats", "params": {}})
    return resp["result"]["config"]


def test_llm_block_reaches_runtime_and_enables_model_assisted_extraction(tmp_path: Path) -> None:
    """Regression: the adapter used to drop the ``llm`` block on the floor.

    Without it the runtime always fell back to ``NoopLLMClient``, so Hermes
    users could not enable model-assisted extraction no matter what they put
    in ``octopmemory.json`` (silently, with no error).
    """
    (tmp_path / "octopmemory.json").write_text(
        json.dumps(
            {
                "namespace": "hermes__llm",
                "llm": {
                    "base_url": "https://llm.example.test/v1",
                    "model": "light-model",
                    "model_heavy": "heavy-model",
                    "api_key": "sk-hermes-secret",
                },
            }
        ),
        encoding="utf-8",
    )
    provider = OctopMemoryProvider()
    provider.initialize("sess_llm", hermes_home=str(tmp_path), platform="cli")
    try:
        config = _stats_config(provider)
        assert config["llm"]["configured"] is True
        assert config["llm"]["endpoint"] == "https://llm.example.test/v1"
        assert config["llm"]["model"] == "light-model"
        assert config["llm"]["model_heavy"] == "heavy-model"
        # stats output lands in logs — the api_key must never be echoed there.
        assert "sk-hermes-secret" not in json.dumps(config)
    finally:
        provider.shutdown()


def test_extraction_block_reaches_runtime(tmp_path: Path) -> None:
    (tmp_path / "octopmemory.json").write_text(
        json.dumps({"extraction": {"promote": False, "regen_pages": False, "max_candidates": 7}}),
        encoding="utf-8",
    )
    provider = OctopMemoryProvider()
    provider.initialize("sess_extract", hermes_home=str(tmp_path), platform="cli")
    try:
        extraction = _stats_config(provider)["extraction"]
        assert extraction["promote"] is False
        assert extraction["regen_pages"] is False
        assert extraction["max_candidates"] == 7
        assert extraction["page_regen_limit"] == 5  # untouched defaults survive
    finally:
        provider.shutdown()


def test_non_dict_llm_and_extraction_blocks_are_ignored(tmp_path: Path) -> None:
    (tmp_path / "octopmemory.json").write_text(
        json.dumps({"llm": "not-a-dict", "extraction": ["not", "a", "dict"]}),
        encoding="utf-8",
    )
    provider = OctopMemoryProvider()
    provider.initialize("sess_bad_cfg", hermes_home=str(tmp_path), platform="cli")
    try:
        config = _stats_config(provider)
        assert config["llm"]["configured"] is False
        assert config["extraction"]["promote"] is True  # default
        assert config["extraction"]["max_candidates"] == 20  # default
    finally:
        provider.shutdown()


def test_incomplete_llm_block_keeps_capture_working(tmp_path: Path) -> None:
    # A present-but-broken llm block must degrade to Noop instead of failing
    # startup: capture / search keep working without a model endpoint.
    (tmp_path / "octopmemory.json").write_text(
        json.dumps({"llm": {"base_url": "https://llm.example.test/v1"}}),
        encoding="utf-8",
    )
    provider = OctopMemoryProvider()
    provider.initialize("sess_broken_llm", hermes_home=str(tmp_path), platform="cli")
    try:
        assert _stats_config(provider)["llm"]["configured"] is False
        provider.sync_turn(
            "Capture must keep working when the Hermes llm block is incomplete.",
            "Acknowledged.",
            session_id="sess_broken_llm",
        )
    finally:
        provider.shutdown()
    assert provider._require_memory().list_raw(limit=10)


def test_provider_cli_search_and_show_use_active_store(tmp_path: Path, capsys) -> None:
    provider = OctopMemoryProvider()
    provider.initialize("sess_1", hermes_home=str(tmp_path), platform="cli")
    provider.sync_turn("Hermes CLI search show sentinel", "Acknowledged.", session_id="sess_1")
    provider.shutdown()

    _cli_mod._octopmemory_command(
        SimpleNamespace(
            octopmemory_command="search",
            query="Hermes CLI search show sentinel",
            max=5,
            corpus="all",
            hermes_home=str(tmp_path),
        )
    )
    search_output = capsys.readouterr().out

    assert "raw/" in search_output
    assert "Hermes CLI search show sentinel" in search_output
    path = next(line.split()[0] for line in search_output.splitlines() if line.startswith("raw/"))

    _cli_mod._octopmemory_command(
        SimpleNamespace(
            octopmemory_command="show",
            path=path,
            from_line=1,
            lines=20,
            corpus="all",
            hermes_home=str(tmp_path),
        )
    )
    show_output = capsys.readouterr().out

    assert path in show_output
    assert "Hermes CLI search show sentinel" in show_output


def test_installer_copies_provider_and_activates_config(tmp_path: Path) -> None:
    from click.testing import CliRunner

    hermes_home = tmp_path / "home"
    hermes_source = tmp_path / "hermes-agent"
    runner = CliRunner()

    result = runner.invoke(
        _installer_mod.main,
        [
            "install",
            "--hermes-home",
            str(hermes_home),
            "--hermes-source",
            str(hermes_source),
            "--no-write-pth",
        ],
    )

    assert result.exit_code == 0, result.output
    plugin_dir = hermes_source / "plugins" / "memory" / "octopmemory"
    assert (plugin_dir / "__init__.py").exists()
    assert (plugin_dir / "cli.py").exists()
    assert (plugin_dir / "plugin.yaml").exists()
    assert (plugin_dir / "README.md").exists()
    assert not (plugin_dir / "installer.py").exists()
    assert "provider: octopmemory" in (hermes_home / "config.yaml").read_text(encoding="utf-8")

    doctor = runner.invoke(
        _installer_mod.main,
        [
            "doctor",
            "--hermes-home",
            str(hermes_home),
            "--hermes-source",
            str(hermes_source),
        ],
    )
    assert doctor.exit_code == 0, doctor.output
