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


_RPC_REPLY = {"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": {"accepted": 1}}}
_RPC_NOTICE = {"jsonrpc": "2.0", "method": "notifications/message", "params": {"level": "info", "data": "working"}}
_RPC_ERROR = {"jsonrpc": "2.0", "id": 1, "error": {"code": -32603, "message": "Synthetic failure"}}
_RPC_TOOL_ERROR = {
    **_RPC_REPLY,
    "result": {
        "isError": True,
        "structuredContent": {"accepted": 99},
        "content": [{"type": "text", "text": "rejected"}],
    },
}


def _sse(*messages, newline="\n", space=" "):
    return "".join(
        f"event: message{newline}data:{space}{json.dumps(message)}{newline}{newline}" for message in messages
    )


def _rpc_case(wire, expected, *, id, content_type="text/event-stream"):
    return pytest.param(wire, expected, content_type, id=id)


def _rpc_wire_cases():
    foreign = {**_RPC_REPLY, "id": 2}
    foreign["result"] = {"structuredContent": {"accepted": 99}}
    multiline = "\n".join(f"data: {line}" for line in json.dumps(_RPC_REPLY, indent=2).splitlines()) + "\n\n"
    return [
        _rpc_case(json.dumps(_RPC_REPLY), _RPC_REPLY, id="json", content_type="application/json"),
        _rpc_case(
            json.dumps({"id": 1, "result": _RPC_REPLY["result"]}),
            None,
            id="json-without-rpc-version",
            content_type="application/json",
        ),
        _rpc_case(_sse({"id": 1, "result": _RPC_REPLY["result"]}), None, id="event-without-rpc-version"),
        _rpc_case(json.dumps(_RPC_REPLY), None, id="sse-json-without-data"),
        _rpc_case(json.dumps(_RPC_REPLY), None, id="unsupported-content-type", content_type="text/plain"),
        _rpc_case(json.dumps(_RPC_REPLY), None, id="missing-content-type", content_type=None),
        _rpc_case(
            _sse(_RPC_REPLY), _RPC_REPLY, id="sse-content-parameters", content_type="Text/Event-Stream; charset=utf-8"
        ),
        _rpc_case(
            " \n\t" + json.dumps(_RPC_REPLY) + "\r\n", _RPC_REPLY, id="json-whitespace", content_type="application/json"
        ),
        _rpc_case("\ufeff" + json.dumps(_RPC_REPLY), _RPC_REPLY, id="json-bom", content_type="application/json"),
        _rpc_case(": " + json.dumps(_RPC_REPLY) + "\n\n", None, id="comment-only"),
        _rpc_case(
            "noise " + json.dumps(_RPC_REPLY) + " trailing", None, id="wrapped-json", content_type="application/json"
        ),
        _rpc_case(json.dumps(_ok(1)), None, id="idless-json-success", content_type="application/json"),
        _rpc_case(
            json.dumps({"jsonrpc": "2.0", "error": _RPC_ERROR["error"]}),
            {"jsonrpc": "2.0", "error": _RPC_ERROR["error"]},
            id="idless-json-error",
            content_type="application/json",
        ),
        _rpc_case(_sse(_RPC_REPLY), _RPC_REPLY, id="single-event"),
        _rpc_case(_sse(_RPC_NOTICE, _RPC_REPLY), _RPC_REPLY, id="notice-before-reply"),
        _rpc_case("id: prime\ndata:\n\n" + _sse(_RPC_REPLY), _RPC_REPLY, id="empty-primer"),
        _rpc_case(_sse(_RPC_NOTICE, _RPC_REPLY, space=""), _RPC_REPLY, id="no-field-space"),
        _rpc_case(multiline, _RPC_REPLY, id="multiline-data"),
        _rpc_case(_sse(_RPC_NOTICE, _RPC_REPLY, newline="\r\n"), _RPC_REPLY, id="crlf"),
        _rpc_case("\ufeff: heartbeat\r\r" + _sse(_RPC_NOTICE, _RPC_REPLY, newline="\r"), _RPC_REPLY, id="bom-cr"),
        _rpc_case(_sse(foreign, _RPC_REPLY), _RPC_REPLY, id="foreign-id"),
        _rpc_case(_sse({**foreign, "id": "1"}, _RPC_REPLY), _RPC_REPLY, id="string-id"),
        _rpc_case(_sse({**foreign, "id": True}, _RPC_REPLY), _RPC_REPLY, id="boolean-id"),
        _rpc_case(_sse({"jsonrpc": "2.0", "id": 1, "method": "ping"}, _RPC_REPLY), _RPC_REPLY, id="server-request"),
        _rpc_case(_sse(_RPC_NOTICE, _RPC_ERROR), _RPC_ERROR, id="rpc-error"),
        _rpc_case(_sse(_RPC_NOTICE, _RPC_TOOL_ERROR), _RPC_TOOL_ERROR, id="tool-error"),
        _rpc_case(_sse({**_RPC_ERROR, "id": None}), {**_RPC_ERROR, "id": None}, id="null-id-error"),
        _rpc_case("data: heartbeat\n\n" + _sse(_RPC_REPLY), _RPC_REPLY, id="non-json-event"),
        _rpc_case("data: " + json.dumps(_RPC_REPLY), _RPC_REPLY, id="legacy-eof"),
        _rpc_case(_sse(foreign), None, id="missing-correlated-reply"),
        _rpc_case(json.dumps(foreign), None, id="foreign-json-reply", content_type="application/json"),
        _rpc_case(
            json.dumps({**_RPC_REPLY, "error": None}),
            None,
            id="ambiguous-result-and-error",
            content_type="application/json",
        ),
    ]


@pytest.fixture
def rpc_endpoint(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    state = SimpleNamespace(wire="", requests=[], content_type="text/event-stream")

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            state.requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            response = state.wire.encode("utf-8")
            self.send_response(200)
            if state.content_type is not None:
                self.send_header("Content-Type", state.content_type)
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

        def log_message(self, *_args):
            return

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        state.url = f"http://127.0.0.1:{server.server_port}/mcp/"
        try:
            yield state
        finally:
            server.shutdown()
            worker.join(timeout=5)


@pytest.mark.parametrize("client", ["python", "javascript"])
@pytest.mark.parametrize(("wire", "expected", "content_type"), _rpc_wire_cases())
def test_rpc_response_selects_the_correlated_reply(tmp_path, rpc_endpoint, client, wire, expected, content_type):
    rpc_endpoint.wire = wire
    rpc_endpoint.content_type = content_type
    if client == "python":
        status, parsed = octop_ingest._post(
            rpc_endpoint.url,
            octop_ingest._headers({"token": "synthetic-token"}),
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {}},
        )
        assert status == 200
        if expected is None:
            assert not octop_ingest._tool_ok(parsed)
        else:
            assert parsed == expected
    else:
        node = shutil.which("node")
        if node is None:
            pytest.skip("Node.js is required for the JavaScript hook transport")
        library = tmp_path / "hooks" / "lib" / "octop-memory-client.mjs"
        library.parent.mkdir(parents=True)
        shutil.copyfile(LIB / library.name, library)
        script = """
            const client = await import(process.argv[1]);
            const result = await client.rpc({endpoint: process.argv[2], token: 'synthetic-token'}, 'tools/call', {});
            console.log(JSON.stringify(result));
        """
        response = subprocess.run(
            [node, "--input-type=module", "-e", script, library.as_uri(), rpc_endpoint.url],
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        )
        result = json.loads(response.stdout)
        succeeded = expected is not None and "error" not in expected and not expected.get("result", {}).get("isError")
        assert result["ok"] is succeeded
        assert result["status"] == 200
        # Fetch decodes and removes a leading UTF-8 BOM before rpc() sees the text.
        assert result["raw"] == wire.removeprefix("\ufeff")
        if expected is None:
            assert result["detail"] == {}
            assert result["error"]
        elif "error" in expected:
            assert result["error"] == "Synthetic failure"
        elif expected["result"].get("isError"):
            assert result["detail"] == {"accepted": 99}
            assert result["error"]
        else:
            assert result["detail"] == {"accepted": 1}
    assert len(rpc_endpoint.requests) == 1
    assert rpc_endpoint.requests[0]["id"] == 1


@pytest.mark.parametrize(
    ("wire_format", "reply", "matched"),
    [
        ("sse", _RPC_REPLY, True),
        ("sse", {**_RPC_REPLY, "id": 2}, False),
        ("json", _RPC_REPLY, True),
        ("json", {**_RPC_REPLY, "id": 2}, False),
        ("json", _ok(1), False),
        ("sse", _ok(1), False),
        ("comment", _RPC_REPLY, False),
        ("garbage", _RPC_REPLY, False),
        ("sse-json", _RPC_REPLY, False),
    ],
)
def test_capture_advances_offset_only_for_its_rpc_reply(
    monkeypatch, tmp_path, capsys, rpc_endpoint, matched, wire_format, reply
):
    rpc_endpoint.content_type = "application/json" if wire_format in {"json", "garbage"} else "text/event-stream"
    if wire_format == "sse":
        rpc_endpoint.wire = _sse(_RPC_NOTICE, reply) if matched else _sse(reply)
    elif wire_format in {"json", "sse-json"}:
        rpc_endpoint.wire = json.dumps(reply)
    elif wire_format == "comment":
        rpc_endpoint.wire = ": " + json.dumps(reply) + "\n\n"
    else:
        rpc_endpoint.wire = "noise " + json.dumps(reply) + " trailing"
    path = _transcript(tmp_path, 1)
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"url": rpc_endpoint.url, "token": "synthetic-token"}), encoding="utf-8")
    monkeypatch.setitem(octop_ingest._PARSERS, "fake", _line_parser())

    code = octop_ingest.main(["--config", str(config), "--source", "fake", "--path", str(path)])
    result = _out(capsys)

    assert result["ok"] is matched
    assert code == (0 if matched else 1)
    assert result["offset"] == (path.stat().st_size if matched else 0)


@pytest.mark.parametrize(
    "outcome",
    [
        "success",
        "missing-reply",
        "rpc-error",
        "tool-error",
        "nonboolean-tool-error",
        "invalid-json",
        "json-success",
        "json-missing-reply",
        "json-idless",
        "comment-only",
        "wrapped-json",
        "unframed-sse",
        "non-rpc-event",
    ],
)
def test_javascript_capture_turns_keeps_offset_on_unsuccessful_rpc(tmp_path, rpc_endpoint, outcome):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required for the JavaScript hook transport")
    rpc_endpoint.wire = {
        "success": _sse(_RPC_NOTICE, _RPC_REPLY),
        "missing-reply": _sse({**_RPC_REPLY, "id": 2}),
        "rpc-error": _sse(_RPC_NOTICE, _RPC_ERROR),
        "tool-error": _sse(_RPC_NOTICE, _RPC_TOOL_ERROR),
        "nonboolean-tool-error": _sse({**_RPC_TOOL_ERROR, "result": {**_RPC_TOOL_ERROR["result"], "isError": 1}}),
        "invalid-json": "data: {incomplete\n\n",
        "json-success": json.dumps(_RPC_REPLY),
        "json-missing-reply": json.dumps({**_RPC_REPLY, "id": 2}),
        "json-idless": json.dumps(_ok(1)),
        "comment-only": ": " + json.dumps(_RPC_REPLY) + "\n\n",
        "wrapped-json": "noise " + json.dumps(_RPC_REPLY) + " trailing",
        "unframed-sse": json.dumps(_RPC_REPLY),
        "non-rpc-event": _sse({"id": 1, "result": _RPC_REPLY["result"]}),
    }[outcome]
    rpc_endpoint.content_type = (
        "application/json" if outcome.startswith("json-") or outcome == "wrapped-json" else "text/event-stream"
    )
    library = tmp_path / "hooks" / "lib" / "octop-memory-client.mjs"
    library.parent.mkdir(parents=True)
    shutil.copyfile(LIB / library.name, library)
    script = """
        const client = await import(process.argv[1]);
        client.saveState({synthetic: {path: 'synthetic.jsonl', offset: 17}});
        const result = await client.captureTurns({
            config: {endpoint: process.argv[2], token: 'synthetic-token'}, log: () => {}, event: 'Stop',
            source: 'dsh', sessionId: 'synthetic', sessionPrefix: 'dsh:', transcriptPath: 'synthetic.jsonl',
            startOffset: 17, turns: [{user: ['Synthetic preference'], assistant: [], endOffset: 100}]
        });
        console.log(JSON.stringify({result, state: client.loadState()}));
    """
    completed = subprocess.run(
        [node, "--input-type=module", "-e", script, library.as_uri(), rpc_endpoint.url],
        check=True,
        capture_output=True,
        text=True,
        timeout=15,
    )
    payload = json.loads(completed.stdout)
    succeeded = outcome in {"success", "json-success"}
    assert payload["result"]["sent"] == (1 if succeeded else 0)
    assert payload["result"]["status"] == 200
    assert payload["result"]["offset"] == (100 if succeeded else 17)
    assert payload["state"]["synthetic"]["offset"] == (100 if succeeded else 17)
