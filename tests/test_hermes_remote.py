"""Hermes remote mode must be opt-in, isolated and safe across upgrades."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from octopmemory import OctopMemoryProvider, remote_credentials
from octopmemory.installer import main

from octop_memory.adapters.remote import RemoteError, RemoteMemory

URL = "https://memory.example.org/mcp/"
TOKEN = "omcp_hermes_test_only"


def _install(home: Path, *args: str, token: str | None = TOKEN, success: bool = True):
    result = CliRunner().invoke(
        main,
        ["install", "--hermes-home", str(home), "--no-write-pth", *args],
        env={"OCTOP_MEMORY_TOKEN": token},
    )
    assert TOKEN not in result.output
    assert (result.exit_code == 0) is success, result.output
    return result


def _doctor(home: Path, *, success: bool):
    result = CliRunner().invoke(main, ["doctor", "--hermes-home", str(home)])
    assert TOKEN not in result.output
    assert (result.exit_code == 0) is success, result.output
    return result.output


def _provider(home: Path, **kwargs):
    provider = OctopMemoryProvider()
    provider.initialize("s1", hermes_home=str(home), **kwargs)
    return provider


def test_remote_install_upgrade_rotate_and_local_restore(tmp_path: Path) -> None:
    local_config = tmp_path / "octopmemory.json"
    local_config.write_text('{"namespace":"hermes__alpha","custom":"preserve"}')
    _install(tmp_path)
    local = _provider(tmp_path)
    local.sync_turn("Project Juniper uses a local database.", "I understand.")
    local.shutdown()
    db = tmp_path / "octopmemory" / "memory.sqlite"
    original = db.read_bytes()

    _install(tmp_path, "--url", URL, "--force")
    connection = remote_credentials(tmp_path)
    assert json.loads(connection.read_text()) == {"url": URL, "token": TOKEN}
    if os.name == "posix":
        assert connection.stat().st_mode & 0o777 == 0o600
        assert connection.parent.stat().st_mode & 0o777 == 0o700
    for path in tmp_path.rglob("*"):
        if path.is_file() and path != connection:
            assert TOKEN.encode() not in path.read_bytes()
    assert "HTTP MCP" in _doctor(tmp_path, success=True)
    _install(tmp_path, "--force", token=None)
    assert json.loads(connection.read_text())["token"] == TOKEN
    _install(tmp_path, "--url", URL, token="rotated", success=False)
    assert json.loads(connection.read_text())["token"] == TOKEN
    _install(tmp_path, "--url", URL, "--force", token="rotated")
    assert json.loads(connection.read_text())["token"] == "rotated"
    _install(tmp_path, "--local", success=False)
    assert connection.exists()
    _install(tmp_path, "--local", "--force", token=None)
    assert not connection.parent.exists()
    assert "SQLite" in _doctor(tmp_path, success=True)
    assert db.read_bytes() == original
    assert local_config.read_text() == '{"namespace":"hermes__alpha","custom":"preserve"}'
    restored = _provider(tmp_path)
    try:
        assert "memory_save" not in {s["name"] for s in restored.get_tool_schemas()}
        result = json.loads(restored.handle_tool_call("memory_search", {"query": "Juniper"}))
        assert any("local database" in row["snippet"] for row in result["hits"])
    finally:
        restored.shutdown()


def test_rejected_switch_does_not_overwrite_provider_or_connection(tmp_path: Path) -> None:
    _install(tmp_path, "--url", URL)
    path = tmp_path / "hermes-agent/plugins/memory/octopmemory/custom.txt"
    path.write_text("preserve")
    for args, token in [
        (["--url", URL], None),
        (["--url", "http://remote.example.com/mcp/"], TOKEN),
        (["--url", URL, "--local"], TOKEN),
    ]:
        _install(tmp_path, "--force", *args, token=token, success=False)
        assert path.read_text() == "preserve"
        assert json.loads(remote_credentials(tmp_path).read_text()) == {"url": URL, "token": TOKEN}


@pytest.mark.skipif(os.name != "posix", reason="POSIX symbolic link handling")
def test_reject_remote_install_through_symlinks(tmp_path: Path) -> None:
    external = tmp_path / "other"
    external.mkdir()
    (tmp_path / "octopmemory").symlink_to(external, target_is_directory=True)
    _install(tmp_path, "--url", URL, success=False)
    assert not list(external.iterdir())
    assert not (tmp_path / "config.yaml").exists()


@pytest.mark.parametrize("damage", ["delete", "malformed", "invalid_policy"])
def test_broken_remote_fails_closed(tmp_path: Path, damage: str, caplog) -> None:
    _install(tmp_path, "--url", URL)
    connection = remote_credentials(tmp_path)
    if damage == "delete":
        connection.unlink()
    elif damage == "malformed":
        connection.write_text(f'{{"token":"{TOKEN}"')
    else:
        (tmp_path / "octopmemory.json").write_text('{"privacy":')
    provider = _provider(tmp_path)
    try:
        assert not provider.is_available()
        assert provider.get_tool_schemas() == []
        assert provider.prefetch("question") == ""
        assert json.loads(provider.handle_tool_call("memory_search", {"query": "q"}))["code"] < 0
        provider.sync_turn("user", "reply")
        assert not provider._threads
        assert TOKEN not in caplog.text
        assert not list(tmp_path.rglob("*.sqlite"))
        _doctor(tmp_path, success=False)
        _install(tmp_path, "--force", success=False)
    finally:
        provider.shutdown()


def test_remote_hooks_filter_capture_and_route_tools(tmp_path: Path) -> None:
    (tmp_path / "octopmemory.json").write_text(
        json.dumps({"privacy": {"redact_patterns": ["sample-[0-9]+"]}, "prefetch_limit": 2})
    )
    RemoteMemory.write_file(remote_credentials(tmp_path), URL, TOKEN)
    provider = _provider(tmp_path)
    assert provider._memory is None and provider._host_files is None
    assert {s["name"] for s in provider.get_tool_schemas()} == {"memory_search", "memory_get", "memory_save"}
    assert "memory_save" in provider.system_prompt_block()
    with patch.object(RemoteMemory, "_call") as rpc:
        rpc.return_value = {
            "hits": [
                {"layer": "raw", "path": "raw/secret.md", "snippet": "private"},
                {"layer": "atom", "path": "raw/fake.md", "snippet": "leaked"},
                {"layer": "atom", "path": "atom/verified.md", "snippet": "Use PostgreSQL."},
            ]
        }
        block = provider.prefetch("database sample-123", session_id="other")
        assert "PostgreSQL" in block and "private" not in block and "leaked" not in block
        assert rpc.call_args.args == ("memory_search",)
        args = rpc.call_args.kwargs
        assert args["corpus"] == "atom" and args["max_results"] == 2 and args["query"] == "database [REDACTED]"
        assert args["session_id"] == args["thread_id"] and args["session_id"].endswith(":other")

        history = [{"role": "tool", "content": "local files must stay local"}]
        assert provider.on_pre_compress(history) == ""
        provider.on_memory_write("add", "memory", "host-only content")
        assert rpc.call_count == 1
        rpc.return_value = {"accepted": 2}
        for _ in range(2):
            provider.sync_turn("Use Postgres sample-123.", "<think>internal</think>Understood.", messages=history)
            provider.shutdown()
        first, replay = rpc.call_args_list[-2:]
        assert first == replay and first.args == ("memory_capture",)
        params = first.kwargs
        assert params["extract"] is True and params["source"] == "hermes"
        assert params["session_id"].startswith("hermes:server:") and params["session_id"].endswith(":s1")
        assert params["thread_id"] == params["session_id"]
        events = params["events"]
        assert [e["content"] for e in events] == ["Use Postgres [REDACTED].", "Understood."]
        assert len({e["payload"]["src_key"] for e in events}) == 2
        provider.sync_turn("Use Postgres sample-123.", "<think>internal</think>Understood.", messages=history * 2)
        provider.shutdown()
        assert rpc.call_args.kwargs["events"][0]["payload"]["src_key"] != events[0]["payload"]["src_key"]
        assert "local files" not in str(rpc.call_args_list)

        rpc.return_value = {"hits": []}
        provider.handle_tool_call("memory_search", {"query": "Postgres", "corpus": "raw", "session_id": "injected"})
        assert rpc.call_args.kwargs["corpus"] == "raw"
        assert rpc.call_args.kwargs["session_id"] == params["session_id"]
        provider.handle_tool_call("memory_get", {"path": "atom/verified.md", "from": 1, "lines": 2})
        rpc.assert_called_with("memory_get", path="atom/verified.md", from_line=1, lines=2)
        provider.handle_tool_call("memory_save", {"content": "sample-123", "source": "fake"})
        rpc.assert_called_with("memory_save", source="hermes", content="[REDACTED]", topic=None)
        with pytest.raises(ValueError, match="Unknown tool"):
            provider.handle_tool_call("memory_promote", {})
        assert not list(tmp_path.rglob("*.sqlite"))


def test_remote_capture_opt_out_roles_and_contexts(tmp_path: Path) -> None:
    RemoteMemory.write_file(remote_credentials(tmp_path), URL, TOKEN)
    provider = OctopMemoryProvider()
    provider.save_config(
        {"capture.extract_on_agent_end": "false", "capture.include_roles": "user", "capture.min_message_chars": 12},
        str(tmp_path),
    )
    provider.initialize("s1", hermes_home=str(tmp_path))
    with patch.object(RemoteMemory, "_call", return_value={"accepted": 1}) as rpc:
        provider.sync_turn("My long term preference.", "excluded reply")
        provider.shutdown()
        params = rpc.call_args.kwargs
        assert params["extract"] is False and params["session_id"].startswith("hermes:capture:")
        assert [e["event_type"] for e in params["events"]] == ["user_message"]
        rpc.reset_mock()
        provider.sync_turn("short", "excluded")
        provider.sync_turn("## OctopMemory Recall\n- [atom] injected", "excluded")
        provider.shutdown()
        provider.initialize("s2", hermes_home=str(tmp_path), agent_context="subagent")
        provider.sync_turn("Do not upload this turn.", "reply")
        assert "memory_save" not in {s["name"] for s in provider.get_tool_schemas()}
        assert json.loads(provider.handle_tool_call("memory_save", {"content": "excluded"}))["code"] < 0
        provider.shutdown()
        provider.save_config({"privacy.store_raw_content": "false"}, str(tmp_path))
        provider.initialize("s3", hermes_home=str(tmp_path))
        provider.sync_turn("Do not upload this turn.", "reply")
        provider.shutdown()
        rpc.assert_not_called()


def test_outage_does_not_fallback_or_leak_through_tools(tmp_path: Path, caplog) -> None:
    RemoteMemory.write_file(remote_credentials(tmp_path), URL, TOKEN)
    provider = _provider(tmp_path)
    with patch.object(RemoteMemory, "_call", side_effect=RemoteError(TOKEN)):
        assert provider.prefetch("hello") == ""
        provider.sync_turn("hello", "reply")
        provider.shutdown()
        result = provider.handle_tool_call("memory_get", {"path": "atom/test.md"})
        assert json.loads(result)["code"] < 0
        assert TOKEN not in result + caplog.text
    assert not list(tmp_path.rglob("*.sqlite"))


def test_remote_tools_honor_profile_raw_policy(tmp_path: Path) -> None:
    RemoteMemory.write_file(remote_credentials(tmp_path), URL, TOKEN)
    (tmp_path / "octopmemory.json").write_text('{"recall":{"raw_policy":"never"}}')
    provider = _provider(tmp_path)
    with patch.object(RemoteMemory, "_call", return_value={"hits": []}) as rpc:
        search = provider.handle_tool_call("memory_search", {"query": "confidential", "corpus": "raw"})
        assert json.loads(search)["hits"] == []
        assert json.loads(provider.handle_tool_call("memory_get", {"path": "raw/private.md"}))["code"] < 0
        rpc.assert_not_called()
        provider.handle_tool_call("memory_search", {"query": "confidential", "corpus": "all"})
        assert rpc.call_args.kwargs["corpus"] == "atom"
    provider.shutdown()


@pytest.mark.parametrize("change", ["turn_start", "sync", "bot"])
def test_shared_authors_pause_remote_memory(tmp_path: Path, change: str, caplog) -> None:
    RemoteMemory.write_file(remote_credentials(tmp_path), URL, TOKEN)
    provider = _provider(tmp_path, user_id="first", user_id_alt="alias")
    with patch.object(RemoteMemory, "_call") as rpc:
        provider.on_turn_start(1, "hello", author_id="alias")
        assert provider.is_available()
        if change == "turn_start":
            provider.on_turn_start(2, "hello", author_id="second")
        elif change == "sync":
            provider.sync_turn("hello", "reply", turn_author={"id": "second"})
        else:
            provider.on_turn_start(2, "hello", author_is_bot=True)
        assert not provider.is_available()
        assert not provider.get_tool_schemas()
        assert not provider.prefetch("private")
        provider.sync_turn("private", "reply")
        assert json.loads(provider.handle_tool_call("memory_save", {"content": "private"}))["code"] < 0
        provider.shutdown()
        rpc.assert_not_called()
    assert "single-user profile" in caplog.text
    assert "private" not in caplog.text
    assert not list(tmp_path.rglob("*.sqlite"))
