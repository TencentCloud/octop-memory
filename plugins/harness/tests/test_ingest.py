"""Ingest batching / offset / stable keys (review: no silent loss on retry)."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
LIB = PLUGIN_ROOT / "octopmemory_harness" / "hook_scripts" / "lib"
sys.path.insert(0, str(LIB))

import octop_ingest  # noqa: E402


def _event(content: str, key: str):
    return SimpleNamespace(
        event_type="user_message",
        content=content,
        payload={"src_key": key},
        timestamp=datetime(2026, 1, 1, tzinfo=UTC),
    )


def _line_parser(multiblock: bool = False):
    """Mirrors Codex: keys start at line0 for every parse (local index)."""

    def parse(text: str):
        events = []
        for index, line in enumerate(text.splitlines()):
            body = json.loads(line)["line"]
            events.append(_event(body, f"line{index}:0"))
            if multiblock:
                events.append(_event(f"{body}-extra", f"line{index}:1"))
        return SimpleNamespace(events=events, session_id="sess-1")

    return parse


def _config(tmp_path: Path) -> Path:
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"url": "http://stub/mcp/memory/", "token": "omcp_x"}))
    return path


def _transcript(tmp_path: Path, lines: int, first: int = 0) -> Path:
    path = tmp_path / "t.jsonl"
    path.write_text(
        "\n".join(json.dumps({"line": f"msg-{i}"}) for i in range(first, first + lines)) + "\n"
    )
    return path


def _run(monkeypatch, tmp_path, parser, path: Path, offset: int = 0, responses=None):
    monkeypatch.setitem(octop_ingest._PARSERS, "fake", parser)
    calls: list[dict] = []
    responses = iter(responses or [])

    def fake_post(url, headers, body, timeout=60.0):
        calls.append(body["params"]["arguments"])
        return 200, next(responses)

    monkeypatch.setattr(octop_ingest, "_post", fake_post)
    code = octop_ingest.main(
        [
            "--config",
            str(_config(tmp_path)),
            "--source",
            "fake",
            "--path",
            str(path),
            "--offset",
            str(offset),
        ]
    )
    return code, calls


def _ok(accepted: int = 200) -> dict:
    return {"result": {"isError": False, "structuredContent": {"accepted": accepted}}}


def _out(capsys) -> dict:
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


@pytest.fixture
def capture_server():
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, {k.lower(): v for k, v in self.headers.items()}, body))
            events = body["params"]["arguments"]["events"]
            response = json.dumps({"jsonrpc": "2.0", "id": body["id"], **_ok(len(events))}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

        def log_message(self, *_args):
            return

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/mcp/", requests
        finally:
            server.shutdown()
            worker.join(timeout=5)


@pytest.mark.parametrize("case", ["missing", "empty", "partial", "invalid", "installed", "token_without_url"])
@pytest.mark.parametrize("token_header", ["Authorization", "X-Memory-Token"])
def test_node_capture_keeps_file_or_environment_connection_together(
    tmp_path, monkeypatch, capture_server, case, token_header
):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the terminal hook transport")

    endpoint, requests = capture_server
    hook_dir = tmp_path / "hooks"
    lib_dir = hook_dir / "lib"
    lib_dir.mkdir(parents=True)
    for name in ("octop-memory-client.mjs", "octop_ingest.py", "transcript.py"):
        shutil.copyfile(LIB / name, lib_dir / name)
    config_path = hook_dir / "config.json"
    file_configs = {
        "empty": {},
        "partial": {"url": "http://127.0.0.1:1/wrong/"},
        "installed": {"url": endpoint, "token": "installed-token", "tokenHeader": "X-Installed-Token"},
        "token_without_url": {"token": "installed-token"},
    }
    if case in file_configs:
        config_path.write_text(json.dumps(file_configs[case]), encoding="utf-8")
    elif case == "invalid":
        config_path.write_text("{", encoding="utf-8")
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "type": "event_msg",
                "payload": {"type": "user_message", "message": "Synthetic user prefers Python for backend services"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("OCTOP_MEMORY_MCP_URL", "http://127.0.0.1:1/wrong/" if case == "installed" else endpoint)
    monkeypatch.setenv("OCTOP_MEMORY_MCP_TOKEN", "environment-token")
    monkeypatch.setenv("OCTOP_TOKEN_HEADER", token_header)
    monkeypatch.setenv("OCTOP_PYTHON", sys.executable)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    script = """
        import fs from 'node:fs';
        const client = await import(process.argv[1]);
        const transcriptPath = process.argv[2];
        const config = client.loadConfig();
        const result = await client.capture({
            config, log: () => {}, event: 'Stop', source: 'codex', sessionId: 'synthetic-session',
            transcriptPath, buffer: fs.readFileSync(transcriptPath), sessionPrefix: 'codex:'
        });
        console.log(JSON.stringify({configured: client.isConfigured(config), result, state: client.loadState()}));
    """
    completed = subprocess.run(
        [node, "--input-type=module", "-e", script, (lib_dir / "octop-memory-client.mjs").as_uri(), str(transcript)],
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert completed.returncode == 0, completed.stderr
    payload = json.loads(completed.stdout)
    if case == "token_without_url":
        assert payload["configured"] is False
        assert payload["result"]["detail"]["ok"] is False
        assert requests == []
        assert payload["state"] == {}
        return

    assert payload["configured"] is True
    assert payload["result"]["detail"].get("ok") is True, payload["result"]
    assert payload["result"]["detail"]["imported"] == 1
    assert payload["state"]["synthetic-session"]["offset"] == transcript.stat().st_size
    [(path, headers, body)] = requests
    expected_header = "X-Installed-Token" if case == "installed" else token_header
    expected_token = "installed-token" if case == "installed" else "environment-token"
    if expected_header == "Authorization":
        expected_token = f"Bearer {expected_token}"
    assert path == "/mcp/"
    assert headers[expected_header.lower()] == expected_token
    assert body["params"]["name"] == "memory_capture"
    assert len(body["params"]["arguments"]["events"]) == 1


def test_events_are_batched_with_stable_session_and_eof(monkeypatch, tmp_path, capsys):
    path = _transcript(tmp_path, 401)
    _code, calls = _run(monkeypatch, tmp_path, _line_parser(), path, responses=[_ok(), _ok(), _ok()])
    payload = _out(capsys)

    assert payload["ok"] is True
    assert payload["batches"] == 3
    assert [len(call["events"]) for call in calls] == [200, 200, 1]
    assert payload["offset"] == path.stat().st_size
    assert {call["session_id"] for call in calls} == {"sess-1"}
    # Absolute-position keys: unique across batches.
    keys = [event["payload"]["src_key"] for call in calls for event in call["events"]]
    assert len(keys) == len(set(keys)) == 401


def test_codex_parser_classifies_native_tool_outputs():
    kinds = ("function_call_output", "local_shell_call_output", "custom_tool_call_output")
    transcript = "\n".join(
        json.dumps({"type": "response_item", "payload": {"type": kind, "output": "sample output"}})
        for kind in kinds
    )
    events = octop_ingest._PARSERS["codex"](transcript).events
    assert [(e.event_type, e.payload["role"]) for e in events] == [("tool_result", "tool")] * len(kinds)
    sys.path.insert(0, str(PLUGIN_ROOT))
    try:
        from octopmemory_harness import archive, transcript
        from octopmemory_harness.hook_scripts.lib import transcript as shipped
    finally:
        sys.path.pop(0)
    assert transcript._PARSERS is shipped._PARSERS
    assert transcript.parse_codex_text is shipped.parse_codex_text
    assert archive._iter_records is shipped._iter_records
    assert Path(shipped.__file__).resolve() == LIB / "transcript.py"
    assert set(shipped._PARSERS) == set(octop_ingest._PARSERS)


def test_codex_only_requests_evidence_for_the_hook_turn(monkeypatch, tmp_path, capsys):
    cfg = _config(tmp_path)
    cfg.write_text(json.dumps({"url": "http://stub", "token": "test", "codexExtraction": "codex"}))
    records = [
        {"type": "event_msg", "payload": {"type": "task_started", "turn_id": turn}}
        if kind == "start" else {"type": "event_msg", "payload": {"type": "user_message", "message": text}}
        for turn, kind, text in [("prior", "start", ""), ("prior", "user", "old"), ("now", "start", ""), ("now", "user", "new")]
    ]
    path = tmp_path / "rollout.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in records))
    calls = []

    def post(url, headers, body):
        calls.append(body["params"]["arguments"])
        return 200, {"result": {"structuredContent": {"accepted": 2, "user_event_ids": ["evt_abcdef123456"]}}}

    monkeypatch.setattr(octop_ingest, "_post", post)
    assert octop_ingest.main(["--config", str(cfg), "--source", "codex", "--session", "s", "--path", str(path),
                              "--turn-id", "now", "--model", "test-model"]) == 0
    [call] = calls
    assert call["extract"] is False and call["evidence_for_turn"] == "now"
    assert [event["payload"].get("source_model") for event in call["events"]] == [None, "test-model"]
    assert _out(capsys)["user_event_ids"] == ["evt_abcdef123456"]


def _uuid_parser():
    """Mirrors Claude uuid keys: stable ids, never ``lineN`` (mapped=False)."""

    def parse(text: str):
        events = []
        for index, line in enumerate(text.splitlines()):
            body = json.loads(line)["line"]
            events.append(_event(body, f"uuid-{body}:0"))
        return SimpleNamespace(events=events, session_id="sess-1")

    return parse


def test_exactly_one_batch_of_unmapped_events_advances_to_eof(monkeypatch, tmp_path, capsys):
    """Review: N == batch_limit must still advance offset when every batch succeeded."""
    monkeypatch.setenv("OCTOP_INGEST_BATCH_SIZE", "200")
    path = _transcript(tmp_path, 200)
    _code, calls = _run(monkeypatch, tmp_path, _uuid_parser(), path, responses=[_ok(200)])
    payload = _out(capsys)
    assert len(calls) == 1
    assert payload["ok"] is True
    assert payload["offset"] == path.stat().st_size


def test_exact_multiple_batches_advance_from_nonzero_offset(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("OCTOP_INGEST_BATCH_SIZE", "200")
    path = _transcript(tmp_path, 400)
    _code, _calls = _run(
        monkeypatch, tmp_path, _uuid_parser(), path, responses=[_ok(200), _ok(200)]
    )
    payload = _out(capsys)
    assert payload["batches"] == 2
    assert payload["offset"] == path.stat().st_size

    # Continue from the saved offset with another exact batch.
    path.write_text(path.read_text() + "".join(
        json.dumps({"line": f"msg-{i}"}) + "\n" for i in range(400, 600)
    ))
    _code, _calls = _run(
        monkeypatch, tmp_path, _uuid_parser(), path,
        offset=payload["offset"], responses=[_ok(200)],
    )
    payload2 = _out(capsys)
    assert payload2["offset"] == path.stat().st_size


def test_multiblock_record_is_batched_by_event_count(monkeypatch, tmp_path, capsys):
    """A JSONL line can parse into multiple events; batches count events, not lines."""
    path = _transcript(tmp_path, 101)
    _code, calls = _run(
        monkeypatch, tmp_path, _line_parser(multiblock=True), path, responses=[_ok(), _ok()]
    )
    payload = _out(capsys)

    assert payload["ok"] is True
    assert [len(call["events"]) for call in calls] == [200, 2]
    assert payload["offset"] == path.stat().st_size


def test_codex_keys_stay_unique_across_increments(monkeypatch, tmp_path, capsys):
    """A later Stop parses only the delta; ``line0`` must still not collide."""
    parser = _line_parser()
    path = _transcript(tmp_path, 2)
    _code, first_calls = _run(monkeypatch, tmp_path, parser, path, responses=[_ok()])
    first = _out(capsys)
    assert first["ok"] is True

    # Append one more record and report from the saved offset.
    path.write_text(path.read_text() + json.dumps({"line": "msg-2"}) + "\n")
    _code, second_calls = _run(
        monkeypatch, tmp_path, parser, path, offset=first["offset"], responses=[_ok()]
    )
    second = _out(capsys)

    assert second["ok"] is True
    first_keys = {event["payload"]["src_key"] for event in first_calls[0]["events"]}
    second_keys = {event["payload"]["src_key"] for event in second_calls[0]["events"]}
    assert second_keys == {f"pos:{first['offset']}:0"}
    assert not (first_keys & second_keys)


def test_tool_error_does_not_advance_past_failed_batch(monkeypatch, tmp_path, capsys):
    path = _transcript(tmp_path, 250)
    err = {"result": {"isError": True, "content": [{"type": "text", "text": "storage exploded"}]}}
    _code, _calls = _run(
        monkeypatch, tmp_path, _line_parser(), path, responses=[_ok(3), err, _ok(3)]
    )
    payload = _out(capsys)

    assert payload["ok"] is False
    assert "storage exploded" in payload["error"]
    assert 0 < payload["offset"] < path.stat().st_size


def test_partial_trailing_line_is_not_consumed(monkeypatch, tmp_path, capsys):
    path = tmp_path / "t.jsonl"
    path.write_text(json.dumps({"line": "a"}) + "\n" + json.dumps({"line": "b"}) + "\npartial")
    _code, _calls = _run(monkeypatch, tmp_path, _line_parser(), path, responses=[_ok(2)])
    payload = _out(capsys)

    consumed = len((json.dumps({"line": "a"}) + "\n").encode()) + len(
        (json.dumps({"line": "b"}) + "\n").encode()
    )
    assert payload["offset"] == consumed
