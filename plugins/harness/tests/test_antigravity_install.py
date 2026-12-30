"""Exercise the generated Antigravity installer through the normal CLI."""

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from octopmemory_harness import cli

URL = "http://127.0.0.1:1/mcp/"


@pytest.mark.parametrize("project_scope", [False, True])
def test_install_rotate_and_remove(tmp_path, monkeypatch, project_scope):
    home, project = tmp_path / "home", tmp_path / "project"
    project.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    # Render and execute the payload as a non-interactive install.
    monkeypatch.setenv("OCTOP_MEMORY_TOKEN", "test-first")
    args = ["--terminals", "antigravity"]
    if project_scope:
        args += ["--project", str(project)]
    config = home / ".gemini/config/mcp_config.json"
    project_config = project / ".agents/mcp_config.json"
    user_server = {"serverUrl": "https://custom.invalid", "disabled": True}
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"mcpServers": {"personal": user_server}}))
    project_config.parent.mkdir()
    project_config.write_text(json.dumps({"mcpServers": {"personal": user_server}, "other": 42}))
    for _ in range(2):
        assert cli.main(["install", "--url", URL, *args]) == 0
    monkeypatch.setenv("OCTOP_MEMORY_TOKEN", "test-rotated")
    assert cli.main(["install", "--url", URL, *args]) == 0
    managed = project_config if project_scope else config
    entry = json.loads(managed.read_text())["mcpServers"]["octop-memory"]
    if project_scope:
        script = Path(entry["args"][0])
        private = script.with_name("connection.json")
        assert script.is_relative_to(home) and script.is_file()
        assert json.loads(private.read_text()) == {"url": URL, "token": "test-rotated"}
        assert Path(entry["command"]).is_file()
        assert json.loads(config.read_text()) == {"mcpServers": {"personal": user_server}}
    else:
        assert entry == {"serverUrl": URL, "headers": {"Authorization": "Bearer test-rotated"}}
    if os.name != "nt":
        assert (private if project_scope else managed).stat().st_mode & 0o077 == 0
    assert all(b"test-rotated" not in path.read_bytes() for path in project.rglob("*") if path.is_file())
    for _ in range(2):
        assert cli.main(["uninstall", *args]) == 0
    assert json.loads(config.read_text())["mcpServers"] == {"personal": user_server}
    assert json.loads(project_config.read_text()) == {"mcpServers": {"personal": user_server}, "other": 42}
    if project_scope:
        assert not private.exists() and not script.exists()


def test_unowned_registration_is_preserved(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("OCTOP_MEMORY_TOKEN", "fixture")
    config = tmp_path / ".gemini/config/mcp_config.json"
    config.parent.mkdir(parents=True)
    original = '{"mcpServers":{"octop-memory":{"serverUrl":"https://personal.invalid"}}}'
    config.write_text(original)
    args = ["--terminals", "antigravity"]
    assert cli.main(["install", "--url", URL, *args]) != 0
    assert cli.main(["uninstall", *args]) == 0
    assert config.read_text() == original


def test_project_relay_forwards_mcp_messages(tmp_path, monkeypatch):
    import subprocess
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    calls = []

    class MemoryEndpoint(BaseHTTPRequestHandler):
        def do_POST(self):
            message = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((message, dict(self.headers)))
            method = message["method"]
            if self.headers.get("Authorization") != "Bearer readonly":
                self.send_error(401)
                return
            if method == "notifications/initialized":
                self.send_response(202)
                self.end_headers()
                return
            if method == "redirect":
                self.send_response(307)
                self.send_header("Location", "/foreign")
                self.end_headers()
                return
            result = {"protocolVersion": "2025-06-18"} if method == "initialize" else {"tools": []}
            data = json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result})
            self.send_response(200)
            if method == "initialize":
                self.send_header("Content-Type", "application/json")
                self.send_header("Mcp-Session-Id", "session1")
            else:
                self.send_header("Content-Type", "text/event-stream")
                data = "event: message\r\ndata: " + data + "\r\n\r\n"
            self.end_headers()
            self.wfile.write(data.encode())

    home = tmp_path / "home"
    project = tmp_path / "space with spaces"
    project.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("OCTOP_MEMORY_TOKEN", "readonly")
    with ThreadingHTTPServer(("127.0.0.1", 0), MemoryEndpoint) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/mcp/"
            assert cli.main(["install", "--url", url, "--terminals", "antigravity", "--project", str(project)]) == 0
            calls.clear()  # The installer may probe tools/list before registering the server.
            entry = json.loads((project / ".agents/mcp_config.json").read_text())["mcpServers"]["octop-memory"]
            requests = [
                {"jsonrpc": "2.0", "method": "initialize", "id": 1},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "method": "tools/list", "id": 2},
                {"jsonrpc": "2.0", "method": "redirect", "id": 3},
            ]
            result = subprocess.run(
                [entry["command"], *entry["args"]],
                input="".join(json.dumps(m) + "\n" for m in requests),
                capture_output=True,
                text=True,
                timeout=10,
                check=True,
            )
            replies = [json.loads(line) for line in result.stdout.splitlines()]
            assert [reply["id"] for reply in replies] == [1, 2, 3]
            assert replies[1]["result"] == {"tools": []}
            assert "307" in replies[2]["error"]["message"]
            assert [m for m, _ in calls] == requests
            assert calls[2][1]["Mcp-Session-Id"] == "session1"
            assert calls[2][1]["MCP-Protocol-Version"] == "2025-06-18"
        finally:
            server.shutdown()
            thread.join()


def test_mcp_only_upgrade_requires_explicit_opt_in(tmp_path, monkeypatch):
    """A pre-hooks registration contains only the MCP fingerprint."""
    from octopmemory_harness.antigravity import _agy_identity

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("OCTOP_MEMORY_TOKEN", "fixture")
    config = tmp_path / ".gemini/config/mcp_config.json"
    hooks = config.with_name("hooks.json")
    state = tmp_path / ".octop-memory/antigravity/global"
    receipt = state / "registration.json"
    config.parent.mkdir(parents=True)
    state.mkdir(parents=True)
    entry = {"serverUrl": URL, "headers": {"Authorization": "Bearer old"}}
    config.write_text(json.dumps({"mcpServers": {"octop-memory": entry}}))
    receipt.write_text(json.dumps({"entries": [_agy_identity(entry)]}))
    personal = {"my-hook": {"Stop": [{"command": "echo other"}]}}
    hooks.write_text(json.dumps(personal))
    args = ["install", "--url", URL, "--terminals", "antigravity"]

    assert cli.main(args) == 0
    assert json.loads(hooks.read_text()) == personal
    assert not (state / "hooks/config.json").exists()

    monkeypatch.setenv("OCTOP_ANTIGRAVITY_READ_ONLY", "1")
    assert cli.main(args) == 0
    monkeypatch.delenv("OCTOP_ANTIGRAVITY_READ_ONLY")
    assert cli.main(args) == 0
    assert set(json.loads(hooks.read_text())["octop-memory"]) == {"PreInvocation"}
    assert json.loads((state / "hooks/config.json").read_text())["readOnly"] is True

    monkeypatch.setenv("OCTOP_ANTIGRAVITY_MCP_ONLY", "0")
    assert cli.main(args) == 0
    original = json.loads(hooks.read_text())
    assert set(original["octop-memory"]) == {"PreInvocation", "Stop"}
    original["octop-memory"]["enabled"] = False
    hooks.write_text(json.dumps(original))
    assert cli.main(args) == 0
    assert json.loads(hooks.read_text()) == original

    monkeypatch.setenv("OCTOP_ANTIGRAVITY_MCP_ONLY", "1")
    assert cli.main(args) == 0
    assert json.loads(hooks.read_text()) == personal
    assert not (state / "hooks/config.json").exists()
    assert "octop-memory" in json.loads(config.read_text())["mcpServers"]


def test_hook_conflict_prevents_partial_writes(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("OCTOP_MEMORY_TOKEN", "fixture")
    hooks = tmp_path / ".gemini/config/hooks.json"
    mcp = hooks.with_name("mcp_config.json")
    hooks.parent.mkdir(parents=True)
    custom = '{"octop-memory":{"Stop":[{"command":"custom"}]}}'
    hooks.write_text(custom)
    args = ["--terminals", "antigravity"]
    assert cli.main(["install", "--url", URL, *args]) != 0
    assert not mcp.exists()
    assert hooks.read_text() == custom

    hooks.unlink()
    assert cli.main(["install", "--url", URL, *args]) == 0
    registered = mcp.read_bytes()
    hooks.write_text(custom)
    monkeypatch.setenv("OCTOP_MEMORY_TOKEN", "rotated")
    assert cli.main(["install", "--url", URL, *args]) != 0
    assert cli.main(["uninstall", *args]) != 0
    assert mcp.read_bytes() == registered
    assert hooks.read_text() == custom


def test_empty_first_launch_config_is_a_valid_install_target(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("OCTOP_MEMORY_TOKEN", "fixture")
    folder = tmp_path / ".gemini/config"
    folder.mkdir(parents=True)
    (folder / "mcp_config.json").touch()
    (folder / "hooks.json").write_text("\ufeff \n")
    assert cli.main(["install", "--url", URL, "--terminals", "antigravity"]) == 0
    assert set(json.loads((folder / "hooks.json").read_text())["octop-memory"]) == {"PreInvocation", "Stop"}
    assert "octop-memory" in json.loads((folder / "mcp_config.json").read_text())["mcpServers"]
