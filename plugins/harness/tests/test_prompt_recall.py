"""Exercise each installed prompt adapter against a local MCP stub."""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from octopmemory_harness import installer

ATOM = {"layer": "atom", "path": "atom/1", "snippet": "preferred reply language"}
QUESTION = "What language do I prefer?"
HOSTS = ("codex", "codebuddy", "claude-code", "cursor")


@pytest.fixture
def recall(tmp_path):
    if not shutil.which("node"):
        pytest.skip("Node is required for command hooks")
    requests = []
    resume = Event()
    reply = {
        "result": {
            "structuredContent": {
                "hits": [
                    None,
                    {"layer": "raw", "snippet": "private"},
                    {"layer": "candidate", "snippet": "private"},
                    {"layer": "atom", "snippet": ""},
                    ATOM,
                ]
            }
        }
    }

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.headers["Authorization"], data))
            if self.path == "/slow":
                resume.wait(6)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            response = {"jsonrpc": "2.0", "id": data["id"], **reply}
            self.wfile.write(f"event: message\ndata: {json.dumps(response)}\n\n".encode())

    def run(host="codebuddy", *, endpoint="/mcp/", limit=None, **event):
        for name, content in json.loads(installer._host_manifest(host)).items():
            target = tmp_path / name
            target.parent.mkdir(exist_ok=True)
            target.write_bytes(base64.b64decode(content))
        config = {"url": f"http://127.0.0.1:{server.server_port}{endpoint}", "token": "fixture-token"}
        (tmp_path / "config.json").write_text(json.dumps(config))
        env = {k: v for k, v in os.environ.items() if not k.startswith("OCTOP_")}
        env.update(NO_PROXY="127.0.0.1", OCTOP_MEMORY_MCP_TOKEN="wrong-token")
        if limit is not None:
            env["OCTOP_RECALL_MAX_RESULTS"] = str(limit)
        hook_event = "beforeSubmitPrompt" if host == "cursor" else "UserPromptSubmit"
        result = subprocess.run(
            ["node", str(tmp_path / host / "user-prompt-recall.mjs")],
            input=json.dumps({"hook_event_name": hook_event, "prompt": QUESTION, **event}),
            capture_output=True,
            text=True,
            env=env,
            timeout=4,
            check=True,
        )
        assert not result.stderr
        return result.stdout

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield run, requests, reply
        finally:
            resume.set()
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("host", HOSTS)
def test_prompt_recall_uses_only_approved_atoms(tmp_path, recall, host):
    run, requests, reply = recall
    output = run(host)
    ((auth, data),) = requests
    assert auth == "Bearer fixture-token"
    assert data["method"] == "tools/call"
    assert data["params"] == {
        "name": "memory_search",
        "arguments": {"corpus": "atom", "query": QUESTION, "max_results": 5},
    }
    if host == "claude-code":
        assert output.startswith("[octop memory search]\n") and output.endswith("\n")
        context = output.strip()
    else:
        hook = json.loads(output)["hookSpecificOutput"]
        assert hook["hookEventName"] == ("beforeSubmitPrompt" if host == "cursor" else "UserPromptSubmit")
        context = hook["additionalContext"]
    assert "[octop memory search]" in context and ATOM["snippet"] in context
    assert (ATOM["path"] in context) == (host in ("codex", "codebuddy"))
    assert ("memory_get" in context) == (host != "codebuddy")
    assert "private" not in context
    log = (tmp_path / "octop-hook.log").read_text()
    assert f"urecall.{host}" in log
    assert all(value not in log for value in (QUESTION, ATOM["snippet"], "fixture-token"))

    reply["result"]["structuredContent"]["hits"].append({**ATOM, "snippet": "beyond limit"})
    assert "beyond limit" not in run(host, limit=1)
    assert requests[-1][1]["params"]["arguments"]["max_results"] == 1


def test_cursor_accepts_legacy_user_message_and_prefers_prompt(recall):
    run, requests, _ = recall
    assert run("cursor", prompt="", user_message="  legacy question  ")
    assert run("cursor", user_message="fallback")
    assert [body["params"]["arguments"]["query"] for _, body in requests] == ["legacy question", QUESTION]


@pytest.mark.parametrize("host", ["codex", "codebuddy"])
def test_prompt_recall_skips_other_events_and_internal_continuations(recall, host):
    run, requests, _ = recall
    assert not run(host, agent_id="subagent")
    assert not run(host, hook_event_name="Stop")
    assert not run(host, is_internal_continuation=True)
    assert not run(host, is_truncation_recovery=True)
    assert not requests


@pytest.mark.parametrize("host", HOSTS)
def test_prompt_recall_silent_on_miss_or_failure(recall, host):
    run, requests, reply = recall
    assert not run(host, prompt=" ")
    assert not requests
    reply["result"]["isError"] = True
    assert not run(host)
    reply["result"] = {"structuredContent": {"hits": []}}
    assert not run(host)
    reply["result"] = {"structuredContent": {"hits": "invalid"}}
    assert not run(host)
    assert len(requests) == 3


def test_prompt_recall_timeout_silent(recall):
    run, requests, _ = recall
    assert not run(endpoint="/slow")
    assert len(requests) == 1
