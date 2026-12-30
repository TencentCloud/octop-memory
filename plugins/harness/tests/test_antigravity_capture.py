"""Native Antigravity hook payloads and synthetic step logs, with an offline MCP stub."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from octopmemory_harness import cli

pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="native Antigravity hooks need node")
CONVERSATION = "0b32c374-a64d-4c5b-8d9b-acaf2f32cc97"


@pytest.fixture
def harness(tmp_path, monkeypatch):
    home = tmp_path / "private home"
    project = tmp_path / "working directory"
    project.mkdir()
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(home))
    for key in ("OCTOP_ANTIGRAVITY_MCP_ONLY", "OCTOP_ANTIGRAVITY_READ_ONLY"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("OCTOP_MEMORY_TOKEN", "synthetic")
    monkeypatch.setenv("OCTOP_CAPTURE_SYNC", "1")
    records = []
    service = SimpleNamespace(fail=False, calls=[])
    transcript = home / ".gemini/antigravity-cli/brain" / CONVERSATION / ".system_generated/logs/transcript.jsonl"
    transcript.parent.mkdir(parents=True)

    class Endpoint(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if body["method"] == "tools/call":
                params = body["params"]
                service.calls.append((params["name"], params["arguments"], self.headers["Authorization"]))
                if service.fail:
                    result = {"isError": True}
                elif params["name"] == "memory_search":
                    result = {
                        "structuredContent": {
                            "hits": [
                                {"layer": "atom", "snippet": "Approved fact", "path": "atom/a"},
                                {"layer": "raw", "snippet": "hidden"},
                            ]
                        }
                    }
                else:
                    result = {"structuredContent": {"accepted": 2}}
            else:
                result = {"tools": []}
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"jsonrpc": "2.0", "id": 1, "result": result}).encode())

    def install(local=False):
        args = ["--terminals", "antigravity"]
        if local:
            args.extend(["--project", str(project)])
        assert cli.main(["install", "--url", service.endpoint, *args]) == 0
        folder = project / ".agents" if local else home / ".gemini/config"
        service.registration = json.loads((folder / "hooks.json").read_text())["octop-memory"]

    def add(role, text, **fields):
        entry = {
            "step_index": len(records),
            "type": role,
            "source": "USER_EXPLICIT" if role == "USER_INPUT" else "MODEL",
            "status": "DONE",
            "content": text,
            **fields,
        }
        records.append(entry)
        with transcript.open("a", encoding="utf8") as out:
            out.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def run(event="PreInvocation", *, hooks=None, **extra):
        info = {
            "hookEventName": event,
            "conversationId": CONVERSATION,
            "rootConversationId": CONVERSATION,
            "workspacePaths": [str(project)],
            "cwd": str(project),
            "transcriptPath": str(transcript),
            "invocationNum": 0,
            "initialNumSteps": len(records),
            "fullyIdle": True,
            "terminationReason": "NO_TOOL_CALL",
            **extra,
        }
        command = (hooks or service.registration)[event][0]["command"]
        result = subprocess.run(
            command,
            shell=True,
            input=json.dumps(info),
            text=True,
            check=True,
            cwd=project,
            timeout=6,
            capture_output=True,
        )
        assert "synthetic" not in result.stdout + result.stderr
        return json.loads(result.stdout)

    service.home, service.project, service.transcript = home, project, transcript
    service.install, service.add, service.run = install, add, run
    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            service.endpoint = f"http://127.0.0.1:{server.server_port}/mcp/"
            yield service
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("local", [False, True])
def test_only_new_user_and_final_answer_cross_the_boundary(harness, local):
    h = harness
    h.add("USER_INPUT", "hidden historical prompt")
    h.add("PLANNER_RESPONSE", "hidden historical answer")
    h.install(local)
    assert h.run("Stop") == {} and not h.calls
    h.add("USER_INPUT", "青桐项目的数据库是什么？")
    response = h.run()
    text = response["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "Approved fact" in text and "hidden" not in text
    assert h.run() == {}
    h.add("SYSTEM_MESSAGE", text, source="SYSTEM")
    h.add("PLANNER_RESPONSE", "hidden intermediate", tool_calls=[{"name": "run_command"}])
    h.add("GENERIC", "hidden raw tool data")
    assert h.run(invocationNum=1) == {}
    assert h.run("Stop") == {}
    h.add("PLANNER_RESPONSE", "SQLite database", thinking="hidden chain")
    assert h.run("Stop") == {}
    assert h.run("Stop") == {}
    search, capture = h.calls
    assert search[:2] == ("memory_search", {"query": "青桐项目的数据库是什么？", "corpus": "atom", "max_results": 5})
    assert capture[0] == "memory_capture"
    assert search[2] == capture[2] == "Bearer synthetic"
    data = capture[1]
    assert data["source"] == "antigravity" and data["extract"] is True
    assert data["session_id"] == data["thread_id"] == "agy:server:" + CONVERSATION
    assert [(evt["event_type"], evt["content"]) for evt in data["events"]] == [
        ("user_message", "青桐项目的数据库是什么？"),
        ("assistant_message", "SQLite database"),
    ]
    assert len({evt["payload"]["src_key"] for evt in data["events"]}) == 2
    assert "hidden" not in json.dumps(h.calls) and "Approved fact" not in json.dumps(h.calls)
    assert h.run("Stop", rootConversationId="parent") == {}
    assert len(h.calls) == 2
    state = next(h.home.glob(".octop-memory/antigravity/*/hooks/antigravity/state/*.json"))
    assert "SQLite" not in state.read_text() and "synthetic" not in state.read_text()
    assert cli.main(["uninstall", "--terminals", "antigravity", *(["--project", str(h.project)] if local else [])]) == 0
    assert not state.exists()


def test_failure_retry_and_rotation_do_not_replay_to_new_account(harness, monkeypatch):
    h = harness
    h.install()
    h.add("USER_INPUT", "Juniper uses SQLite")
    h.fail = True
    assert h.run(lastUserInput="Juniper uses SQLite") == {}
    h.add("PLANNER_RESPONSE", "Noted")
    for extra in ({"fullyIdle": False}, {"terminationReason": "USER_CANCELED"}, {"rootConversationId": "parent"}):
        assert h.run("Stop", **extra) == {}
    assert len(h.calls) == 1
    assert h.run("Stop") == {}
    h.fail = False
    assert h.run("Stop") == {}
    assert h.calls[1] == h.calls[2]
    h.add("USER_INPUT", "private to first user")
    assert h.run()
    h.add("PLANNER_RESPONSE", "private first answer")
    monkeypatch.setenv("OCTOP_MEMORY_TOKEN", "different-account")
    h.install()
    assert h.run("Stop") == {}
    assert len(h.calls) == 4
    h.add("USER_INPUT", "new user question")
    assert h.run()
    h.add("PLANNER_RESPONSE", "new account")
    assert h.run("Stop") == {}
    assert len(h.calls) == 6
    assert "private first answer" not in json.dumps(h.calls)
    assert h.calls[-1][2] == "Bearer different-account"


def test_project_read_only_and_global_overlap(harness, monkeypatch):
    h = harness
    h.install()
    old = h.registration
    monkeypatch.setenv("OCTOP_ANTIGRAVITY_READ_ONLY", "1")
    monkeypatch.setenv("OCTOP_MEMORY_TOKEN", "project-read")
    h.install(local=True)
    assert set(h.registration) == {"PreInvocation"}
    h.add("USER_INPUT", "project question")
    assert h.run(hooks=old) == {}
    assert h.run(rootConversationId="parent") == {}
    assert h.run()
    h.add("PLANNER_RESPONSE", "not captured")
    assert h.run("Stop", hooks=old) == {}
    assert len(h.calls) == 1 and h.calls[0][2] == "Bearer project-read"


def test_detached_worker_capture_and_step_guards(harness, monkeypatch):
    h = harness
    h.install()
    h.add("USER_INPUT", "injected", source="SYSTEM")
    assert h.run() == {} and not h.calls
    h.add("USER_INPUT", "project rules")
    assert h.run()
    h.add("PLANNER_RESPONSE", "answer")
    monkeypatch.delenv("OCTOP_CAPTURE_SYNC")
    assert h.run("Stop") == {}
    end = time.monotonic() + 5
    while len(h.calls) < 2 and time.monotonic() < end:
        time.sleep(0.05)
    assert [c[0] for c in h.calls] == ["memory_search", "memory_capture"]


@pytest.mark.parametrize("legacy_uninstall", [False, True])
def test_legacy_mcp_only_installer_revokes_hooks_and_new_uninstall_cleans_up(harness, legacy_uninstall):
    import hashlib

    h = harness
    h.install()
    h.add("USER_INPUT", "private to old account")
    assert h.run()
    h.add("PLANNER_RESPONSE", "old reply")
    state = h.home / ".octop-memory/antigravity/global"
    config = h.home / ".gemini/config/mcp_config.json"
    receipt = state / "registration.json"
    if legacy_uninstall:
        receipt.unlink()
        config.write_text('{"mcpServers": {}}')
    else:
        # The previous installer replaces the entire registration receipt on upgrade.
        entry = {"serverUrl": h.endpoint, "headers": {"Authorization": "Bearer replacement"}}
        old = [entry["serverUrl"], None, None, None, entry["headers"]]
        receipt.write_text(
            json.dumps({"entries": [hashlib.sha256(json.dumps(old, sort_keys=True).encode()).hexdigest()]})
        )
        config.write_text(json.dumps({"mcpServers": {"octop-memory": entry}}))
    assert h.run("Stop") == {}
    h.add("USER_INPUT", "private to new account")
    assert h.run() == {}
    assert len(h.calls) == 1
    assert cli.main(["uninstall", "--terminals", "antigravity"]) == 0
    assert not (state / "hooks/config.json").exists()
    assert not (state / "hook-registration.json").exists()
    assert not json.loads(config.with_name("hooks.json").read_text())


def test_duplicate_callbacks_and_unflushed_initial_prompt(harness):
    from concurrent.futures import ThreadPoolExecutor

    h = harness
    h.install()
    question = "new user prompt"
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda _: h.run(lastUserInput=question, initialNumSteps=1), range(2)))
        assert sum(map(bool, responses)) == 1
        h.add("USER_INPUT", question)
        assert not h.run(lastUserInput=question)
        h.add("PLANNER_RESPONSE", "the answer")
        assert list(pool.map(lambda _: h.run("Stop"), range(2))) == [{}, {}]
    assert [c[0] for c in h.calls] == ["memory_search", "memory_capture"]


def test_untrusted_and_truncated_transcript_steps_are_skipped(harness):
    h = harness
    h.install()
    h.add("USER_INPUT", "truncated", truncated_fields=["content"])
    assert h.run() == {}
    h.add("USER_INPUT", "valid prompt")
    foreign = h.project / "transcript.jsonl"
    shutil.copyfile(h.transcript, foreign)
    assert h.run(transcriptPath=str(foreign)) == {}
    assert not h.calls
    assert h.run()
    h.add("PLANNER_RESPONSE", "partial", truncated_fields=["content"])
    assert h.run("Stop") == {}
    h.add("PLANNER_RESPONSE", "new final answer")
    assert h.run("Stop", lastUserInput="different") == {}
    assert len(h.calls) == 1


def test_pasted_tokens_are_redacted_without_changing_authorization(harness, monkeypatch):
    h = harness
    credential = "omcp_" + "A0_z-b" * 7 + "B"
    pasted = "omcp_" + "test" * 8
    monkeypatch.setenv("OCTOP_MEMORY_TOKEN", credential)
    h.install()
    prompt = f"临时凭据{pasted} and {credential}"
    h.add("USER_INPUT", prompt)
    assert h.run(lastUserInput=prompt)
    h.add("PLANNER_RESPONSE", f"revoke {credential}")
    assert h.run("Stop") == {}
    search, capture = h.calls
    assert search[2] == capture[2] == f"Bearer {credential}"
    assert search[1]["query"] == "临时凭据[REDACTED] and [REDACTED]"
    assert [event["content"] for event in capture[1]["events"]] == [
        "临时凭据[REDACTED] and [REDACTED]",
        "revoke [REDACTED]",
    ]
    for _, body, _ in h.calls:
        assert credential not in json.dumps(body) and pasted not in json.dumps(body)
