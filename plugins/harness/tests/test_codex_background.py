"""Run the installed Stop hook against a loopback MCP and a synthetic Codex CLI."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread

import pytest
import test_codex_install as setup

codex_install = setup.codex_install

pytestmark = pytest.mark.skipif(os.name == "nt" or not shutil.which("node"), reason="requires a POSIX command hook")

SESSION = "019bbbbb-0000-7777-8888-111111111111"
TURN = "019bbbbb-0000-7777-8888-222222222222"
EVENT = "evt_abcdef123456"
USER = "I prefer plain text for notes."
LOCAL_USER = USER + " Local-only tail."
FACT = {
    "event_id": EVENT,
    "kind": "Preference",
    "assertion": "The user prefers plain-text notes.",
    "quote": USER,
    "scope": "user",
    "aspect": "note format",
    "value": "plain text",
    "relation": "new",
    "target_id": None,
}


def _turn(turn_id, text):
    records = [
        ("event_msg", {"type": "task_started", "turn_id": turn_id}),
        ("turn_context", {"turn_id": turn_id}),
        ("event_msg", {"type": "user_message", "message": text}),
        ("event_msg", {"type": "agent_message", "message": "assistant-only text"}),
        ("event_msg", {"type": "task_complete", "turn_id": turn_id}),
    ]
    return "".join(json.dumps({"type": kind, "payload": payload}) + "\n" for kind, payload in records)


@pytest.fixture
def mcp(codex_install, monkeypatch):
    calls, finished = [], Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            rpc = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/api/memory-mcp/codex-review":
                calls.append(("delegated", rpc, self.headers.get("Authorization")))
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"status":"skipped"}')
                return
            name, args = rpc["params"]["name"], rpc["params"]["arguments"]
            calls.append((name, args, self.headers.get("Authorization")))
            receipt = "completed_review_turn" in args
            if name == "memory_capture":
                result = {"accepted": 0} if receipt else {"accepted": len(args["events"]), "user_event_ids": [EVENT]}
            elif name == "memory_codex_related":
                result = {"policy": "Synthetic classification policy", "related": []}
            elif name == "memory_get":
                result = {
                    "kind": "raw",
                    "path": args["path"],
                    "truncated": False,
                    "metadata": {"id": EVENT, "event_type": "user_message", "session_id": f"codex:{SESSION}"},
                    "content": (
                        f"---\nid: {EVENT}\nevent_type: user_message\nsession_id: codex:{SESSION}\n---\n\n{USER}\n"
                    ),
                }
            elif name == "memory_propose":
                result = {"candidate_ids": ["cand_123456789abc"], "status": "needs_review"}
            else:
                self.send_error(400)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            response = {"jsonrpc": "2.0", "id": rpc["id"], "result": {"structuredContent": result, "isError": False}}
            self.wfile.write(json.dumps(response).encode())
            if receipt:
                finished.set()

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        monkeypatch.setenv("OCTOP_URL", f"http://127.0.0.1:{server.server_port}/mcp/")
        thread = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield calls, finished
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize(("custom_model", "facts"), [(None, [FACT]), ("other-model", [])])
def test_installed_stop_reviews_user_evidence_silently(codex_install, tmp_path, monkeypatch, mcp, custom_model, facts):
    calls, finished = mcp
    codex = codex_install
    cli = tmp_path / "codex"
    cli.write_text(
        """#!/usr/bin/env python3
import json, sys, time
from pathlib import Path
root = Path(__file__).parent
model = sys.argv[sys.argv.index("--model") + 1]
with (root / "reviews").open("a") as stream:
    print(json.dumps([model, sys.stdin.read()]), file=stream)
deadline = time.monotonic() + 15
while not (root / "release").exists():
    if time.monotonic() > deadline:
        sys.exit(1)
    time.sleep(0.02)
print("model: " + model, file=sys.stderr)
print((root / "answer").read_text())
"""
    )
    cli.chmod(0o700)
    (tmp_path / "answer").write_text(json.dumps({"facts": facts}))
    monkeypatch.setenv("HOME", str(codex.parent))
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("OCTOP_CODEX_EXTRACTION", "codex-background")
    for key in ("OCTOP_CODEX_PANEL_SYNC", "OCTOP_CODEX_BACKGROUND_MODEL", "OCTOP_INSTALLER_PYTHON"):
        monkeypatch.delenv(key, raising=False)
    if custom_model:
        monkeypatch.setenv("OCTOP_CODEX_BACKGROUND_MODEL", custom_model)
    exec(setup.installer._MERGE_PY, {})
    transcript = codex / "sessions" / f"rollout-2026-01-01T00-00-00-{SESSION}.jsonl"
    transcript.parent.mkdir(exist_ok=True)
    history = _turn("previous", "Previous turn")
    # The next turn may already be visible when the detached worker wakes up.
    transcript.write_text(history + _turn(TURN, LOCAL_USER) + _turn("following", "Following turn"))
    state = {SESSION: {"path": str(transcript), "offset": len(history.encode())}}
    (codex / "hooks/octop-transcript-state.json").write_text(json.dumps(state))

    def stop(*, sync=True, active=False, worker=False):
        payload = {
            "hook_event_name": "Stop",
            "stop_hook_active": active,
            "session_id": SESSION,
            "turn_id": TURN,
            "transcript_path": str(transcript),
            "model": "foreground-model",
        }
        result = subprocess.run(
            ["node", str(codex / "hooks/codex/stop-capture.mjs")],
            input=json.dumps(payload),
            env={
                "HOME": str(codex.parent),
                "CODEX_HOME": str(codex),
                "PATH": os.environ["PATH"],
                "NO_PROXY": "127.0.0.1",
                "OCTOP_CAPTURE_DELAY_MS": "0",
                "OCTOP_CAPTURE_POLL_MS": "10",
                "OCTOP_CAPTURE_SYNC": "1" if sync else "0",
                **({"OCTOP_MEMORY_WORKER": "1"} if worker else {}),
            },
            text=True,
            capture_output=True,
            check=True,
            timeout=6,
        )
        assert result.stdout == result.stderr == ""

    # The CLI cannot complete until this process releases it. This detects both
    # foreground extraction and a detached child inheriting the hook's pipes.
    try:
        stop(active=True)
        stop(worker=True)
        assert not calls
        stop(sync=False)
        assert not finished.is_set()
    finally:
        (tmp_path / "release").touch()
    assert finished.wait(10), calls
    stop()  # A replay must not spend quota or submit another proposal.

    model = custom_model or "gpt-6-sol"
    assert [name for name, _, _ in calls] == [
        "memory_capture",
        "memory_codex_related",
        "memory_get",
        *(["memory_propose"] if facts else []),
        "memory_capture",
    ]
    assert all(auth == f"Bearer {setup.TOKEN}" for _, _, auth in calls)
    capture = calls[0][1]
    assert capture["session_id"] == f"codex:{SESSION}" and capture["source"] == "codex"
    assert capture["extract"] is False and capture["evidence_for_turn"] == TURN
    assert not capture.get("octop_model_review")
    assert [event["content"] for event in capture["events"]] == [LOCAL_USER, "assistant-only text"]
    assert capture["events"][0]["payload"]["source_model"] == model
    assert calls[1][1] == {"event_ids": [EVENT]}
    assert calls[2][1]["path"].endswith(f"/{EVENT}.md")
    [(actual_model, prompt)] = [json.loads(line) for line in (tmp_path / "reviews").read_text().splitlines()]
    assert actual_model == model
    assert "Synthetic classification policy" in prompt and EVENT in prompt and USER in prompt
    # Only the authorized memory_get content can reach the model.
    excluded = ("assistant-only text", "Previous turn", "Following turn", "Local-only tail", setup.TOKEN)
    assert all(value not in prompt for value in excluded)
    if facts:
        assert calls[3][1]["facts"] == facts
    assert calls[-1][1] == {
        "source": "codex",
        "session_id": f"codex:{SESSION}",
        "extract": False,
        "completed_review_turn": TURN,
    }


@pytest.mark.parametrize("mode", [None, "server", "codex", "octop"])
def test_original_stop_modes_keep_their_capture_and_review_contract(codex_install, tmp_path, monkeypatch, mcp, mode):
    calls, _ = mcp
    if mode:
        monkeypatch.setenv("OCTOP_CODEX_EXTRACTION", mode)
    monkeypatch.delenv("OCTOP_CODEX_PANEL_SYNC", raising=False)
    endpoint = os.environ["OCTOP_URL"].removesuffix("/mcp/")
    monkeypatch.setenv("OCTOP_CODEX_REVIEW_URL", endpoint + "/api/memory-mcp/codex-review")
    exec(setup.installer._MERGE_PY, {})
    hooks = codex_install / "hooks"
    assert not (hooks / "lib/codex_background.py").exists()
    transcript = tmp_path / "turn.jsonl"
    transcript.write_text(_turn(TURN, USER))
    payload = {
        "hook_event_name": "Stop",
        "session_id": SESSION,
        "turn_id": TURN,
        "transcript_path": str(transcript),
        "stop_hook_active": False,
        "model": "foreground",
    }
    output = subprocess.check_output(
        ["node", str(hooks / "codex/stop-capture.mjs")],
        input=json.dumps(payload),
        text=True,
        env={
            "PATH": os.environ["PATH"],
            "OCTOP_CAPTURE_SYNC": "1",
            "OCTOP_PYTHON": sys.executable,
            "HOME": str(codex_install.parent),
            "NO_PROXY": "127.0.0.1",
        },
        timeout=10,
    )
    assert [name for name, _, _ in calls] == (
        ["memory_capture", "delegated"] if mode == "octop" else ["memory_capture"]
    )
    capture = calls[0][1]
    assert capture["extract"] is (mode in (None, "server"))
    assert capture.get("evidence_for_turn") == (TURN if mode in ("codex", "octop") else None)
    assert capture["events"][0]["payload"].get("source_model") == ("foreground" if mode == "codex" else None)
    if mode == "codex":
        assert json.loads(output)["decision"] == "block" and EVENT in output
    else:
        assert output == ""
    if mode == "octop":
        assert capture["octop_model_review"] is True
        assert calls[1][1] == {"session_id": "codex:" + SESSION, "turn_id": TURN, "event_ids": [EVENT]}
