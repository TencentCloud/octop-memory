"""Crash and retry boundaries for the isolated background worker."""

import hashlib
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "octopmemory_harness" / "hook_scripts" / "lib"))

import codex_background as worker

EVENT = "evt_0123456789ab"


@pytest.fixture
def install(tmp_path, monkeypatch):
    values = ["https://example.invalid/mcp/", "omcp_fixture", "Authorization", "custom", "/test/codex"]
    cfg = dict(zip(("url", "token", "tokenHeader", "codexBackgroundModel", "codexBackgroundBin"), values, strict=True))
    cfg["codexExtraction"] = "codex-background"
    config = tmp_path / "config.json"
    config.write_text(json.dumps(cfg))
    monkeypatch.setattr(worker, "CONFIG", config)
    monkeypatch.setenv("OCTOP_CAPTURE_SYNC", "1")
    identity = hashlib.sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()
    return identity, cfg


def test_partial_turn_bad_capture_and_lost_receipt_recover_at_the_correct_checkpoint(tmp_path, monkeypatch, install):
    identity, cfg = install
    path = tmp_path / "rollout.jsonl"
    path.write_text(
        '{"type":"turn_context","payload":{"turn_id":"a"}}\n'
        '{"type":"event_msg","payload":{"type":"user_message","message":"private input"}}\n'
        '{"type":"event_msg","payload":{"type":"agent_message","message":"half'
    )
    state = tmp_path / worker.STATE
    calls = []

    def rpc(key, name, **args):
        assert key == identity and name == "memory_capture"
        if "events" in args:
            calls.append("capture")
            assert [item["content"] for item in args["events"]] == ["private input", "half written"]
            if calls.count("capture") == 1:
                return {"accepted": False, "user_event_ids": [EVENT]}
            return {"accepted": 2, "user_event_ids": [EVENT]}
        calls.append("finish")
        if calls.count("finish") == 1:
            raise TimeoutError("private input")
        return {"accepted": 0}

    def classify(job, session, ids):
        assert session == "codex:s" and ids == [EVENT]
        calls.append("model")
        return 1

    monkeypatch.setattr(worker, "_call", rpc)
    monkeypatch.setattr(worker, "_classify", classify)
    args = tmp_path, identity, "s", "a", str(path), "0"
    worker.main(*args)
    assert not state.exists() and not calls
    with path.open("a") as stream:
        stream.write(' written"}}\n')
    worker.main(*args)
    assert not state.exists() and calls == ["capture"]
    worker.main(*args)
    assert json.loads(state.read_bytes())["s"]["offset"] == path.stat().st_size
    worker.main(*args)
    worker.main(*args)
    assert calls == ["capture", "capture", "model", "finish", "finish"]
    for name in ("octop-hook.log", "octop-codex-background.sqlite3"):
        data = (tmp_path / name).read_bytes()
        assert b"private input" not in data and cfg["token"].encode() not in data


@pytest.mark.parametrize(
    "update",
    [{"token": "rotated"}, {"readOnly": True}, {"codexExtraction": "server"}, {"codexBackgroundModel": "other"}],
)
def test_settings_change_during_inference_prevents_submission(install, monkeypatch, update):
    identity, cfg = install
    requests = []

    def rpc(opener, url, headers, body, timeout):
        name = body["params"]["name"]
        requests.append(name)
        data = {"policy": "test", "related": []}
        if name == "memory_get":
            data = {
                "metadata": {"id": EVENT, "session_id": "codex:s", "event_type": "user_message"},
                "content": "---\nid: test\n---\n\nprivate input",
            }
        return 200, {"jsonrpc": "2.0", "id": 1, "result": {"structuredContent": data}}

    def classify(**kwargs):
        worker.CONFIG.write_text(json.dumps({**cfg, **update}))
        return [{"event_id": EVENT}]

    monkeypatch.setattr(worker.ingest, "_post_with_opener", rpc)
    monkeypatch.setattr(worker, "review", classify)
    with pytest.raises(worker.ReviewError, match="settings_changed"):
        worker._classify({"created": 100, "identity": identity}, "codex:s", [EVENT])
    assert requests == ["memory_codex_related", "memory_get"]
