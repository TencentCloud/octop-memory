"""CodeBuddy CLI 2.173 Stop input and transcript, using synthetic messages."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread

import pytest

HOOKS = Path(__file__).resolve().parents[1] / "octopmemory_harness" / "hook_scripts"
sys.path.insert(0, str(HOOKS / "lib"))

import octop_ingest  # noqa: E402


def _message(role, text, turn="one", **overrides):
    return {
        "type": "message",
        "role": role,
        "sessionId": "session",
        "timestamp": 1700000000000,
        "id": f"{turn}-{role}",
        "content": [{"type": "input_text" if role == "user" else "output_text", "text": text}],
        "providerData": {"agent": "cli", "conversationRequestId": turn},
        **({"status": "completed", "message": {"usage": {}}} if role == "assistant" else {}),
        **overrides,
    }


def _lines(*rows):
    return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)


def test_only_successful_dialogue_with_final_text_is_captured():
    prompt = _message(
        "user", '<system-reminder data-role="context">hidden</system-reminder><user_query>Question</user_query>'
    )
    prompt["content"].append({"type": "input_image", "text": "hidden"})
    answer = _message("assistant", "Final answer")
    answer["content"].append({"type": "reasoning", "text": "hidden"})
    text = _lines(
        _message("user", "hidden", "failed"),
        _message("assistant", "hidden", "failed", status="failed"),
        _message("user", "hidden", "error"),
        _message("assistant", "hidden", "error", providerData={"error": "interrupted"}),
        _message("user", "hidden", "aborted"),
        _message("assistant", "hidden", "aborted"),
        {"type": "function_call", "arguments": "hidden"},
        _message("user", "hidden", "other"),
        _message("assistant", "hidden", "mismatch"),
        prompt,
        {"type": "file-history-snapshot", "snapshot": {"file": "hidden"}},
        _message("system", "hidden"),
        _message("assistant", "hidden", id="intermediate"),
        {"type": "function_call", "arguments": "hidden"},
        {"type": "function_call_result", "output": "hidden"},
        {"type": "reasoning", "text": "hidden"},
        _message("user", "hidden", providerData={"isMeta": True}),
        answer,
        _message("user", "hidden", "unfinished"),
        _message("assistant", "hidden", "unfinished", status="incomplete"),
    )
    parsed = octop_ingest._PARSERS["codebuddy"](text)
    assert parsed.session_id == "session"
    assert [(e.event_type, e.content) for e in parsed.events] == [
        ("user_message", "Question"),
        ("assistant_message", "Final answer"),
    ]
    assert [e.payload["src_key"] for e in parsed.events] == ["one-user:0", "one-assistant:0"]
    assert all(e.payload["turn_id"] == "one" and e.payload["source"] == "codebuddy" for e in parsed.events)
    assert parsed.events[0].timestamp.isoformat() == "2023-11-14T22:13:20+00:00"


def test_resume_from_pending_prompt_after_torn_answer(tmp_path, monkeypatch, capsys):
    calls = []

    def post(url, headers, body, timeout):
        calls.append(body["params"]["arguments"])
        assert timeout <= 3
        return 200, {"result": {"structuredContent": {"accepted": 2}}}

    monkeypatch.setattr(octop_ingest, "_post", post)
    monkeypatch.setenv("OCTOP_INGEST_BATCH_SIZE", "1")
    monkeypatch.setenv("OCTOP_CAPTURE_SYNC", "1")
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"url": "http://stub", "token": "synthetic"}))
    path = tmp_path / "messages.jsonl"
    args = ["--config", str(config), "--source", "codebuddy", "--session", "session", "--path", str(path)]

    def ingest(start):
        assert octop_ingest.main([*args, "--offset", str(start)]) == 0
        return json.loads(capsys.readouterr().out)["offset"]

    completed = _lines(
        _message("user", "## Memory Recall", "echo"),
        _message("assistant", "Do not retain a detached answer", "echo"),
        _message("user", "第一轮", "first"),
        _message("assistant", "第一轮答复", "first"),
    ).encode()
    pending = _lines(_message("user", "第二轮", "second")).encode()
    answer = _lines(_message("assistant", "第二轮答复", "second")).encode()
    path.write_bytes(completed + pending + answer[:-5])
    cursor = ingest(0)
    assert cursor == ingest(cursor) == len(completed)
    assert len(calls) == 1
    path.write_bytes(completed + pending + answer)
    assert ingest(cursor) == path.stat().st_size
    assert all(call["extract"] is True for call in calls)
    assert [[event["content"] for event in call["events"]] for call in calls] == [
        ["第一轮", "第一轮答复"],
        ["第二轮", "第二轮答复"],
    ]


@pytest.fixture
def stop_hook(tmp_path):
    if not shutil.which("node"):
        pytest.skip("Node is required for command hooks")
    path = tmp_path / "messages.jsonl"
    hooks = tmp_path / "hooks"
    shutil.copytree(HOOKS / "lib", hooks / "lib")
    shutil.copytree(HOOKS / "codebuddy", hooks / "codebuddy")
    requests = []
    entered, resume = Event(), Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            result = {"structuredContent": {"accepted": 2}}
            if data["params"]["arguments"]["session_id"] == "cb:server:parallel":
                entered.set()
                resume.wait(5)
            else:
                requests.append((self.headers["Authorization"], data["params"]))
                if len(requests) == 1:
                    result = {"isError": True, "content": [{"type": "text", "text": "synthetic Question"}]}
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"jsonrpc": "2.0", "id": data["id"], "result": result}).encode())

    def stop(*, sync=True, **overrides):
        payload = {"hook_event_name": "Stop", "session_id": "session", "transcript_path": str(path), **overrides}
        result = subprocess.run(
            ["node", str(hooks / "codebuddy" / "stop-capture.mjs")],
            input=json.dumps(payload),
            env={
                **os.environ,
                "NO_PROXY": "127.0.0.1",
                "OCTOP_PYTHON": sys.executable,
                "OCTOP_CAPTURE_SYNC": "1" if sync else "0",
                "OCTOP_MEMORY_MCP_TOKEN": "ignore-env",
            },
            text=True,
            capture_output=True,
            timeout=5,
            check=True,
        )
        assert not result.stdout

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        config = {"url": f"http://127.0.0.1:{server.server_port}/mcp/", "token": "synthetic"}
        (hooks / "config.json").write_text(json.dumps(config))
        thread = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield hooks, config, stop, requests, entered, resume
        finally:
            resume.set()
            server.shutdown()
            thread.join()


@pytest.mark.parametrize(("generation", "rotate"), [("one", None), (None, None), ("one", "token"), ("one", "url")])
def test_native_stop_resuming_old_session_retries_only_new_events(tmp_path, stop_hook, generation, rotate):
    hooks, config, stop, requests, _, _ = stop_hook
    path = tmp_path / "messages.jsonl"
    history = _lines(_message("user", "旧问题", "old"), _message("assistant", "旧回复", "old")).encode()
    current = _lines(_message("user", "Question"), _message("assistant", "Final answer")).encode()
    path.write_bytes(history + current)

    stop(hook_event_name="StopFailure")
    stop(agent_id="subagent")
    stop(is_internal_continuation=True)
    stop(is_truncation_recovery=True)
    stop(session_id="wrong")
    stop(generation_id="wrong")
    stop(transcript_path=str(tmp_path / "missing"))
    assert not requests
    stop(generation_id=generation)
    (cursor,) = (hooks / "codebuddy" / "state").glob("*.json")
    assert json.loads(cursor.read_text())["offset"] == len(history)
    assert "synthetic" not in cursor.read_text()
    log = (hooks / "octop-hook.log").read_text()
    assert "synthetic" not in log and "Question" not in log
    if rotate:
        config[rotate] = "replacement" if rotate == "token" else config["url"] + "new/"
        (hooks / "config.json").write_text(json.dumps(config))
        stop(generation_id=generation)
        assert len(requests) == 1
    following = _lines(_message("user", "Question", "two"), _message("assistant", "Final answer", "two"))
    path.write_bytes(history + current + following.encode())
    stop(generation_id="two")
    assert json.loads(cursor.read_text())["offset"] == path.stat().st_size
    stop(generation_id="two")
    first, retry = requests
    auth, params = first
    assert auth == "Bearer synthetic"
    assert params["name"] == "memory_capture"
    args = params["arguments"]
    assert (args["source"], args["session_id"], args["extract"]) == ("codebuddy", "cb:server:session", True)
    assert [event["content"] for event in args["events"]] == ["Question", "Final answer"]
    retried = retry[1]["arguments"]["events"]
    assert retry[0] == "Bearer " + config["token"]
    if rotate:
        assert [event["payload"]["src_key"] for event in retried] == ["two-user:0", "two-assistant:0"]
    else:
        assert retried[:2] == args["events"]
        assert len(retried) == len({event["payload"]["src_key"] for event in retried}) == 4


def test_success_cannot_overwrite_another_sessions_retry(tmp_path, stop_hook):
    hooks, _, stop, requests, entered, resume = stop_hook
    parallel = tmp_path / "parallel.jsonl"
    parallel.write_text(
        _lines(_message("user", "Prompt", sessionId="parallel"), _message("assistant", "Answer", sessionId="parallel"))
    )
    path = tmp_path / "messages.jsonl"
    path.write_text(_lines(_message("user", "Prompt"), _message("assistant", "Answer")))
    with ThreadPoolExecutor(max_workers=1) as pool:
        delivery = pool.submit(stop, session_id="parallel", transcript_path=str(parallel))
        assert entered.wait(2)
        stop()
        resume.set()
        delivery.result()
    assert len(list((hooks / "codebuddy" / "state").glob("*.json"))) == 2
    with path.open("a") as stream:
        stream.write(_lines(_message("user", "Again", "two"), _message("assistant", "Reply", "two")))
    stop()
    first, retry = requests
    events = retry[1]["arguments"]["events"]
    assert events[:2] == first[1]["arguments"]["events"]
    assert len(events) == 4


def test_config_replaced_between_stop_and_upload_fails_closed(tmp_path, monkeypatch, capsys):
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"url": "http://stub", "token": "replacement"}))
    path = tmp_path / "session.jsonl"
    path.write_text(_lines(_message("user", "Old question"), _message("assistant", "Old answer")))
    monkeypatch.setattr(octop_ingest, "_post", lambda *a, **k: pytest.fail("stale upload"))
    args = ["--config", str(config), "--source", "codebuddy", "--path", str(path), "--connection-id", "prior"]
    assert octop_ingest.main(args) == 2
    assert "connection changed" in json.loads(capsys.readouterr().out)["error"]


def test_upgrade_never_extracts_capture_only_history(tmp_path, stop_hook):
    hooks, config, stop, requests, _, _ = stop_hook
    path = tmp_path / "messages.jsonl"
    history = _lines(_message("user", "legacy", "old"), _message("assistant", "legacy", "old"))
    path.write_text(history)

    def digest(value):
        return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()

    state = hooks / "codebuddy" / "state"
    state.mkdir()
    # A failed capture-only delivery still counts as pre-upgrade history.
    cursor = state / (digest([str(hooks.resolve()), "session"]) + ".json")
    cursor.write_text(
        json.dumps(
            {
                "path": str(path),
                "connectionId": digest([config["url"], config["token"]]),
                "offset": 0,
                "seen": path.stat().st_size,
            }
        )
    )
    stop(generation_id="old")
    assert not requests
    path.write_text(history + _lines(_message("user", "new"), _message("assistant", "reply")))
    stop(generation_id="one")
    ((_, params),) = requests
    args = params["arguments"]
    assert args["session_id"] == "cb:server:session" and args["extract"] is True
    assert [event["content"] for event in args["events"]] == ["new", "reply"]


def test_default_stop_returns_before_extraction_and_pins_range(tmp_path, stop_hook):
    hooks, _, stop, _, entered, resume = stop_hook
    path = tmp_path / "parallel.jsonl"
    path.write_text(
        _lines(_message("user", "Prompt", sessionId="parallel"), _message("assistant", "Answer", sessionId="parallel"))
    )
    end = path.stat().st_size
    with ThreadPoolExecutor(max_workers=1) as pool:
        delivery = pool.submit(stop, sync=False, session_id="parallel", transcript_path=str(path))
        try:
            assert entered.wait(3)
            delivery.result(timeout=1)
            (cursor,) = (hooks / "codebuddy" / "state").glob("*.json")
            assert json.loads(cursor.read_text())["offset"] == 0
            with path.open("a") as stream:
                stream.write(_lines(_message("user", "Next", "two", sessionId="parallel")))
        finally:
            resume.set()
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and json.loads(cursor.read_text())["offset"] != end:
        time.sleep(0.02)
    assert json.loads(cursor.read_text())["offset"] == end
