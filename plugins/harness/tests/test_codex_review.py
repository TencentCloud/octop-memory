"""The Codex background classifier receives only evidence and cannot invoke Memory."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "octopmemory_harness" / "hook_scripts" / "lib"))

import codex_review as review

_EVENT = "evt_0123456789ab"
_FACT = {
    "event_id": _EVENT,
    "kind": "Preference",
    "assertion": "用户希望周报使用中文。",
    "quote": "以后周报都用中文",
    "scope": "用户",
    "aspect": "周报语言",
    "value": "中文",
    "relation": "new",
    "target_id": None,
}
_MESSAGES = {_EVENT: "以后周报都用中文，可以吗？"}
_RELATED = {"policy": "Keep standing preferences.", "related": []}


@pytest.fixture
def fake_cli(tmp_path, monkeypatch):
    if os.name != "posix":
        pytest.skip("fake CLI uses a Python shebang")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "login"))
    binary = tmp_path / "fake codex"

    def install(body):
        binary.write_text("#!/usr/bin/env python3\nimport json, os, sys, time, pathlib\n" + body, encoding="utf-8")
        binary.chmod(0o700)
        return str(binary)

    return install


def test_classifier_isolated_from_parent_and_private_records(tmp_path, monkeypatch, fake_cli):
    for key in ("OCTOP_MEMORY_TOKEN", "OCTOP_HOOK_PAYLOAD_B64", "CODEX_THREAD_ID", "OPENAI_API_KEY"):
        monkeypatch.setenv(key, "parent-only")
    binary = fake_cli(
        """
root = pathlib.Path(__file__).parent
args = sys.argv[1:]
assert args[0] == "exec" and args[-1] == "-"
assert "--ephemeral" in args and "--ignore-user-config" in args
assert args[args.index("--model")+1] == "custom/sol-2"
assert args[args.index("--sandbox")+1] == "read-only"
assert "parent-only" not in os.environ.values()
assert os.environ["CODEX_HOME"] == str(root / "login")
assert os.environ["OCTOP_MEMORY_WORKER"] == "1"
disabled = {args[i+1] for i, arg in enumerate(args) if arg == "--disable"}
assert {"hooks", "memories", "apps", "shell_tool", "unified_exec", "multi_agent"} <= disabled
schema = pathlib.Path(args[args.index("--output-schema")+1])
assert schema.resolve().parent == pathlib.Path.cwd()
fields = json.loads(schema.read_text())["properties"]["facts"]["items"]
assert not fields["additionalProperties"] and set(fields["required"]) == set(fields["properties"])
data = json.loads(sys.stdin.read().splitlines()[-1])
(root / "observed").write_text(json.dumps([data, str(schema.parent)]))
print("model: custom/sol-2", file=sys.stderr)
"""
        + f"print({json.dumps({'facts': [_FACT]})!r})\n"
    )
    rows = [
        {"target_id": "old", "assertion": "可参考", "verbatim_quote": "private"},
        {"target_id": "private", "assertion": "password: hidden"},
    ]
    messages = {**_MESSAGES, "other": "Bearer private_token", "long": "x" * 16001}
    assert review.review(
        binary=binary, model="custom/sol-2", messages=messages, related={**_RELATED, "related": rows}
    ) == [_FACT]
    data, work = json.loads((tmp_path / "observed").read_text())
    assert not Path(work).exists()
    assert data["policy"] == _RELATED["policy"]
    assert data["messages"] == [{"event_id": _EVENT, "text": _MESSAGES[_EVENT]}]
    assert [r["target_id"] for r in data["existing_records"]] == ["old"]
    assert "private" not in json.dumps(data)


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ("print('private', file=sys.stderr); sys.exit(1)", "model_exit"),
        ("print('private')", "model_json"),
        ("print('model: wrong', file=sys.stderr)", "model_mismatch"),
        ("print('x' * 32001)", "model_output_size"),
        ("time.sleep(5)", "model_timeout"),
    ],
)
def test_cli_failure_never_includes_data(body, error, fake_cli, monkeypatch):
    if error == "model_timeout":
        monkeypatch.setattr(review, "_TIMEOUT", 0.2)
    with pytest.raises(review.ReviewError, match=f"^{error}$"):
        review.review(binary=fake_cli(body), model="gpt-6-sol", messages=_MESSAGES, related=_RELATED)


@pytest.mark.parametrize(
    "mutation",
    [
        {"event_id": "wrong"},
        {"quote": "周报用英文"},
        {"quote": " "},
        {"kind": "unknown"},
        {"assertion": "以后周报都用中文。"},
        {"assertion": "x" * 401},
        {"value": "x" * 161},
        {"relation": "change", "target_id": "old", "value": "英文"},
        {"relation": "repeat", "target_id": "unknown"},
        {"relation": "conflict", "target_id": None},
        {"target_id": "old"},
        {"aspect": "secret=confidential"},
        {"unrecognized": "field"},
    ],
)
def test_invalid_fact_rejects_the_whole_response(mutation):
    with pytest.raises(review.ReviewError):
        review._validate({"facts": [{**_FACT, **mutation}]}, _MESSAGES, {"old"})


def test_receipt_and_model_output_contract():
    repeat = {**_FACT, "relation": "repeat", "target_id": "old"}
    assert review._validate({"facts": [repeat]}, _MESSAGES, {"old"}) == [repeat]
    assert review._validate({"facts": []}, _MESSAGES, set()) == []
    for payload in (None, {}, {"facts": "none"}, {"facts": [_FACT, _FACT]}, {"facts": [_FACT] * 4}):
        with pytest.raises(review.ReviewError):
            review._validate(payload, _MESSAGES, set())


def test_skip_sensitive_messages_without_starting_codex():
    for text in ("api-key: example", "omcp_synthetic_example", "密钥：test-value", "x" * 16001):
        assert not review.review(binary="", model="gpt-6-sol", messages={_EVENT: text}, related=_RELATED)
    with pytest.raises(review.ReviewError, match="review_policy"):
        review.review(binary="", model="gpt-6-sol", messages=_MESSAGES, related={})
    with pytest.raises(review.ReviewError, match="model_config"):
        review.review(binary=sys.executable, model="--cloud", messages=_MESSAGES, related=_RELATED)
