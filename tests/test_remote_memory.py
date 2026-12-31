"""Private connection, stdio forwarding and remote MCP contract checks."""

from __future__ import annotations

import http.client
import io
import json
import os
import sys
from contextlib import contextmanager
from typing import ClassVar

import pytest

from octop_memory.adapters.bridge.remote import RemoteBridge
from octop_memory.adapters.bridge.server import main, serve
from octop_memory.adapters.remote import RemoteError, RemoteMemory

URL = "http://127.0.0.1:8790/mcp"
CLIENT = {"source": "hermes", "namespace": "demo"}
TOKEN = "omcp_synthetic_private"


def _event(key="u1", text="Please keep the example."):
    return {"event_type": "user_message", "content": text, "payload": {"role": "user", "src_key": key}}


def _result(**data):
    return {"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": data}}


@pytest.fixture
def transport(monkeypatch):
    class HTTP:
        calls: ClassVar[list] = []
        status = 200
        body = json.dumps(_result(accepted=1))
        mime = "application/json"

        def __init__(self, host, port, timeout):
            assert (host, port) == ("127.0.0.1", 8790)
            self.timeout = timeout

        def request(self, method, path, body, headers):
            assert (method, path) == ("POST", "/mcp/")
            assert headers["Authorization"] == f"Bearer {TOKEN}"
            assert "text/event-stream" in headers["Accept"]
            request = json.loads(body)
            assert request["method"] == "tools/call"
            self.calls.append((request["params"]["name"], request["params"]["arguments"], self.timeout))

        @contextmanager
        def getresponse(self):
            with io.BytesIO(self.body.encode()) as stream:
                stream.status = self.status
                stream.getheader = lambda *args: self.mime
                yield stream

        def close(self):
            pass

    monkeypatch.setattr(http.client, "HTTPConnection", HTTP)
    return HTTP


@pytest.mark.parametrize(
    ("url", "token"),
    [
        ("http://outside.example/mcp", TOKEN),
        ("https://a:b@memory.example/mcp", TOKEN),
        ("https://example.com:bad", TOKEN),
        ("http://localhost.example/mcp", TOKEN),
        ("http://[::1", TOKEN),
        ("file:///tmp/mcp", TOKEN),
        (URL + "?key=anything", TOKEN),
        (URL, ""),
        (URL, "wrong\nvalue"),
        (URL, "contains spaces"),
    ],
)
def test_invalid_connections_never_replace_private_file(tmp_path, url, token):
    path = tmp_path / "connection.json"
    path.write_text("preserve")
    with pytest.raises(RemoteError):
        RemoteMemory.write_file(path, url, token)
    assert path.read_text() == "preserve"


def test_file_permissions_and_rotation(tmp_path, transport):
    for url in ("https://memory.example/mcp/", "http://[::1]:123/mcp", "http://localhost/mcp"):
        RemoteMemory.validate(url, TOKEN)
    path = tmp_path / "private" / "config.json"
    RemoteMemory.write_file(path, URL, TOKEN)
    client = RemoteMemory.from_file(path, **CLIENT)
    assert TOKEN not in repr(client)
    RemoteMemory.write_file(path, URL, "replacement")
    # The in-flight client cannot switch the target for previously queued work.
    assert client.capture([_event()], session_id="a")["accepted"] == 1
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600
        path.chmod(0o644)
        with pytest.raises(RemoteError, match="private"):
            RemoteMemory.from_file(path, **CLIENT)
        link = tmp_path / "redirect"
        link.symlink_to(path)
        with pytest.raises(RemoteError, match="symlink"):
            RemoteMemory.write_file(link, URL, TOKEN)
    path.write_text("malformed")
    with pytest.raises(RemoteError):
        RemoteMemory.from_file(path, **CLIENT)


def test_private_capture_filters_metadata_and_separates_modes(transport):
    api = RemoteMemory(URL, TOKEN, **CLIENT, privacy={"redact_patterns": ["private-text"]})
    raw = _event(text="My choice is private-text. <think>hidden</think>")
    raw["payload"]["debug"] = "hidden"
    events = [raw, {"event_type": "tool_result", "content": "hidden"}, _event(text="<think>hidden</think>")]
    for extract in (True, True, False):
        api.capture(events, session_id="s", thread_id="t", extract=extract)
    first, again, disabled = transport.calls
    assert first == again and first[0] == "memory_capture"
    assert "hidden" not in str(first) and "private-text" not in str(first) and TOKEN not in str(first)
    assert first[1]["events"] == [_event(text="My choice is [REDACTED].")]
    assert first[1]["extract"] and not disabled[1]["extract"]
    assert first[1]["session_id"] != disabled[1]["session_id"]
    assert first[1]["thread_id"] != disabled[1]["thread_id"]
    assert first[1]["session_id"].startswith("hermes:server:")
    api = RemoteMemory(URL, TOKEN, **CLIENT, privacy={"store_raw_content": False})
    assert api.capture(events, session_id="s")["accepted"] == 0
    assert len(transport.calls) == 3


def test_receipts_and_event_identity(transport):
    api = RemoteMemory(URL, TOKEN, **CLIENT)
    with pytest.raises(RemoteError, match="session"):
        api.capture([_event()], session_id="")
    with pytest.raises(RemoteError, match="source keys"):
        api.capture([_event(key="")], session_id="s")
    assert not transport.calls
    transport.body = json.dumps(_result(accepted=0, skipped_duplicates=1))
    assert api.capture([_event()], session_id="s")["skipped_duplicates"] == 1
    for bad in (-1, 2, True, None):
        transport.body = json.dumps(_result(accepted=bad))
        with pytest.raises(RemoteError, match="receipt"):
            api.capture([_event()], session_id="s")


def test_rpc_handshake_search_capture_and_review_boundary(transport):
    client = RemoteMemory(URL, TOKEN, source="openclaw", namespace="test")
    bridge = RemoteBridge(client, "test", {"include_roles": ["user"], "extract_on_agent_end": False})

    def call(name, **params):
        return bridge.handle({"id": 9, "method": name, "params": params})

    assert call("handshake")["result"]["backend"] == "remote"
    for name in ("memory_promote", "extract", "reindex", "memory_raws", "stats", "memory_save"):
        assert call(name)["error"]["code"] == -32601
    assert not transport.calls
    hit = {"layer": "atom", "path": "atom/atlas.md", "snippet": "Atlas database"}
    transport.mime = "text/event-stream; charset=utf-8"
    transport.body = (
        ": keepalive\n\nevent: message\ndata: " + json.dumps(_result(hits=[hit, {"layer": "raw"}])) + "\n\n"
    )
    assert call("memory_search", query="Atlas", corpus="all", atomOnly=True, maxResults=4)["result"]["hits"] == [hit]
    assert transport.calls[-1][1] == {"query": "Atlas", "corpus": "atom", "max_results": 4}
    transport.mime = "application/json"
    transport.body = json.dumps(_result(excerpt="Atlas"))
    assert call("memory_get", path=hit["path"], lines=3, **{"from": 2})["result"]["excerpt"] == "Atlas"
    assert transport.calls[-1][1] == {"path": hit["path"], "from_line": 2, "lines": 3}
    transport.body = json.dumps(_result(accepted=1))
    other = {"event_type": "assistant_message", "content": "excluded", "payload": {"role": "assistant"}}
    assert call("capture", session_id="s", extract=True, events=[_event(), other])["result"]["accepted"] == 1
    assert transport.calls[-1][1]["events"] == [_event()]
    assert transport.calls[-1][1]["extract"] is False
    assert transport.calls[0][2] < transport.calls[-1][2]


@pytest.mark.parametrize(
    "status,body",
    [
        (307, "redirect"),
        (401, "no access"),
        (500, "failed"),
        (200, "broken"),
        (200, '{"id":1,"error":{"message":"PRIVATE"}}'),
        (200, '{"id":1,"result":{"isError":true}}'),
        (200, '{"id":1,"result":{}}'),
        (200, '{"id":2,"result":{"structuredContent":{}}}'),
    ],
)
def test_rpc_errors_are_sanitized_and_do_not_retry_or_redirect(transport, status, body):
    transport.status = status
    transport.body = body.replace("PRIVATE", TOKEN)
    stream = io.StringIO()
    bridge = RemoteBridge(RemoteMemory(URL, TOKEN, **CLIENT), "test", {})
    serve(
        bridge,
        stdin=io.StringIO(json.dumps({"id": 9, "method": "memory_search", "params": {"query": "Atlas"}})),
        stdout=stream,
    )
    assert json.loads(stream.getvalue())["error"]["code"] == -32603
    assert len(transport.calls) == 1 and TOKEN not in stream.getvalue()


def test_remote_process_cannot_open_local_db(tmp_path, monkeypatch, capsys, transport):
    path = tmp_path / "connection.json"
    local = tmp_path / "must-not-exist"
    monkeypatch.setenv("OCTOPMEMORY_HOME", str(local))
    opts = ["--namespace", "example"]
    config = ["--remote-config", str(path)]
    mode = ["--backend", "remote"]
    for flags in (config, mode, mode + config, mode + config + ["--db-path", str(local)]):
        with pytest.raises(SystemExit):
            main(opts + flags)
    RemoteMemory.write_file(path, URL, TOKEN)
    transport.body = json.dumps(_result(hits=[]))
    stream = io.StringIO('{"id":1,"method":"memory_search","params":{"query":"hello"}}\n')
    monkeypatch.setattr(sys, "stdin", stream)
    assert main(opts + mode + config) == 0
    assert json.loads(capsys.readouterr().out)["result"]["hits"] == []
    assert not local.exists()


def test_offline_request_has_no_local_fallback_or_disclosed_credentials(transport, monkeypatch):
    def offline(self, *args, **kwargs):
        raise OSError("test failed " + TOKEN)

    monkeypatch.setattr(transport, "request", offline)
    bridge = RemoteBridge(RemoteMemory(URL, TOKEN, **CLIENT), "test", {})
    result = bridge.handle({"method": "memory_search", "params": {"query": "atlas"}})
    assert result["error"]["code"] == -32603
    assert TOKEN not in str(result)


def test_explicit_save_uses_current_source_and_privacy(transport):
    client = RemoteMemory(URL, TOKEN, **CLIENT, privacy={"redact_patterns": ["private-text"]})
    transport.body = json.dumps(_result(node_id="n"))
    assert client.memory_save("Hello private-text", topic="private-text")["node_id"] == "n"
    assert transport.calls[0][:2] == (
        "memory_save",
        {"source": "hermes", "content": "Hello [REDACTED]", "topic": "[REDACTED]"},
    )


def test_raw_ban_applies_to_explicit_tools_and_corpus_fallback(tmp_path, transport):
    path = tmp_path / "secret.json"
    RemoteMemory.write_file(path, URL, TOKEN)
    client = RemoteMemory.from_file(path, **CLIENT, raw_policy="never")
    for corpus in ("sessions", "raw", "evidence"):
        assert client.memory_search("Atlas", corpus=corpus)["empty_reason"] == "raw_disabled"
    with pytest.raises(RemoteError, match="disabled"):
        client.memory_get("raw/2001-01-01/test.md")
    assert not transport.calls
    transport.body = json.dumps(
        _result(hits=[{"layer": "atom", "path": "raw/fake"}, {"layer": "raw", "path": "atom/fake"}])
    )
    for corpus in ("memory", "all", "wiki"):
        assert client.memory_search("Atlas", corpus=corpus)["hits"] == []
        assert transport.calls[-1][1]["corpus"] == "atom"


def test_bare_space_credentials_do_not_cross_as_content(transport):
    api = RemoteMemory(URL, TOKEN, **CLIENT)
    pasted = "Bearer omcp_" + "x" * 43
    api.capture([_event(text=pasted)], session_id="s")
    api.memory_save(pasted, topic=pasted)
    transport.body = json.dumps(_result(hits=[]))
    api.memory_search(pasted)
    assert all("Bearer [REDACTED]" in str(args) and pasted not in str(args) for _, args, _ in transport.calls)
