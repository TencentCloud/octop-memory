"""Exercise the source-checkout diagnostics without external datasets or host packages."""

import json
import subprocess
import sys
from pathlib import Path

import pytest


def run_eval(*args, check=True, stdin=None):
    return subprocess.run(
        [sys.executable, "-m", *map(str, args)],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        encoding="utf-8",
        check=check,
        input=stdin,
        timeout=60,
    )


def test_workflow_replay():
    report = json.loads(run_eval("evals.recall.workflow").stdout)
    assert report == {"top1": 7, "positive": 7, "false_injections": 0, "negative": 6, "failures": []}


def test_workflow_trial():
    report = json.loads(run_eval("evals.recall.workflow", "--query", "Atlas #271").stdout)
    assert len(report["prompt_facts"]) == 1
    assert report["search"][0]["path"].startswith("atom/")
    assert report["prompt_facts"][0] == report["search"][0]["snippet"]
    assert "#271" in report["prompt_facts"][0]


@pytest.mark.parametrize("dataset", ["locomo", "longmemeval-s", "beam", "timlmembench"])
def test_evidence_diagnostic(tmp_path, dataset):
    root = tmp_path / dataset
    root.mkdir()
    cases = root / "cases.jsonl"
    turns = [
        {"id": f"turn{i}", "role": "user", "content": text, "timestamp": "2026-01-01T00:00:00Z"}
        for i, text in enumerate(("zinnia", "orchid", "lavender"))
    ]
    questions = [
        {
            "id": "both",
            "question": "zinnia",
            "evidence": ["turn0", "turn1"] if dataset != "longmemeval-s" else ["first"],
        },
        {"id": "unknown", "question": "orchid", "evidence": []},
        {"id": "none", "question": "lavender", "evidence": [], "abstain": True, "answer": "lavender"},
    ]
    history = {
        "user": "example",
        "sessions": [
            {"id": "first", "dialogue": turns[:2], "questions": questions},
            {"id": "later", "dialogue": turns[2:], "questions": []},
        ],
    }
    cases.write_text(json.dumps(history))
    initial, paired = root / "first.json", root / "second.json"
    command = ("evals.recall.evidence", dataset, "--prepared", tmp_path, "--out")
    run_eval(*command, initial)
    report = json.loads(initial.read_text())
    assert report["summary"]["hit@1"] == report["summary"]["positive"] == 1
    assert report["summary"]["coverage"] == (0.5 if dataset != "longmemeval-s" else 1)
    assert report["summary"]["negative"] == report["summary"]["unlabeled"] == 1
    assert report["summary"]["nonempty_negative"] == 0  # no future turn or reference answer
    report["rows"]["example/both"]["rank"] = None
    initial.write_text(json.dumps(report))
    run_eval(*command, paired, "--baseline", initial, "--require-identical")
    assert json.loads(paired.read_text())["flips"] == {"gained": ["example/both"], "lost": []}
    assert json.loads(paired.read_text())["changed_responses"] == []
    # Even unlabelled queries can regress with unchanged answer metrics.
    report["rows"]["example/unknown"]["response_sha256"] = "0" * 64
    initial.write_text(json.dumps(report))
    changed = root / "changed.json"
    result = run_eval(*command, changed, "--baseline", initial, "--require-identical", check=False)
    assert result.returncode and "search responses changed" in result.stderr
    assert json.loads(changed.read_text())["changed_responses"] == ["example/unknown"]
    report["rows"]["example/unknown"].pop("response_sha256")
    initial.write_text(json.dumps(report))
    result = run_eval(*command, root / "old.json", "--baseline", initial, "--require-identical", check=False)
    assert result.returncode and "no response fingerprints" in result.stderr
    cases.write_text(json.dumps(history) + "\n")
    result = run_eval(*command, root / "rejected.json", "--baseline", initial, check=False)
    assert result.returncode and "incompatible run spec" in result.stderr
    questions[0]["evidence"] = ["turn2" if dataset != "longmemeval-s" else "later"]
    cases.write_text(json.dumps(history))
    result = run_eval(*command, root / "future.json", check=False)
    assert result.returncode and "evidence outside visible history" in result.stderr


@pytest.mark.parametrize("enabled", [False, True])
def test_answer_graph_restores_only_prior_snapshots(monkeypatch, tmp_path, enabled):
    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "false")
    monkeypatch.setenv("LANGSMITH_TRACING", "false")
    pytest.importorskip("octop_harness")
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from evals.recall.answers import DIALOGUES, replay
    from octop_memory import Memory, MemoryService

    calls = []

    def record(messages):
        calls.append(messages)
        return "UNKNOWN"

    memory = Memory(namespace="trial", backend_config={"db_path": str(tmp_path / "turns.sqlite")})
    try:
        rows = replay(MemoryService(memory), enabled=enabled, answer=record)
    finally:
        memory.close()
    assert len(rows) == len(calls) == sum(map(len, DIALOGUES.values()))
    assert [message["role"] for message in calls[2]] == ["system", "user", "assistant", "user", "assistant", "user"]
    assert calls[2][1] == calls[0][-1]
    assert calls[2][3] == calls[1][-1]
    assert calls[2][2]["content"] == calls[2][4]["content"] == "UNKNOWN"
    assert len(calls[3]) == 2
    if enabled:
        assert rows[1]["hits"] == ["a_port"]
        assert "4019" in calls[1][-1]["content"]
        assert "5182" not in str(calls[1])
        assert "bronze-42" in str(calls)
        assert "gold-80" not in str(calls)
        assert all(not r["hits"] for r in rows if r["group"] == "abstain")
    else:
        assert all(not r["hits"] for r in rows)
        assert all(call[-1]["content"] == row["question"] for row, call in zip(rows, calls, strict=True))
        assert "4019" not in str(calls)


def test_long_answers_selects_stably_and_never_prompts_with_labels(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from evals.recall.long_answers import sample, trial

    def unit(i, kind, abstain=False):
        query = {
            "id": str(i),
            "kind": kind,
            "question": "Which orchard?",
            "as_of": "2026/01/02",
            "abstain": abstain,
            "evidence": [] if abstain else ["hidden-session"],
            "answer": "oracle-only",
        }
        turn = {"id": "opaque", "role": "user", "content": "orchard apple", "timestamp": "2026-01-01T00:00:00Z"}
        return {"sessions": [{"id": "hidden-session", "dialogue": [turn], "questions": [query]}]}

    units = [unit(0, "x"), unit(1, "x"), unit(2, "y"), unit(3, "y", True), unit(4, "x", True)]
    path = tmp_path / "units"
    path.write_text("\n".join(map(json.dumps, units)))
    _, ids = sample(path, 1)
    assert len(ids) == 4 and ids.issuperset({"2", "3", "4"})
    path.write_text("\n".join(map(json.dumps, reversed(units))))
    assert sample(path, 1)[1] == ids

    def check(messages):
        assert "orchard apple" in str(messages)
        assert "oracle-only" not in str(messages) and "hidden-session" not in str(messages)
        return "UNKNOWN"

    row = trial(units[0], check)
    assert row["hit"] and not row["exact"]
    assert trial(units[3], check)["exact"]
    units[0]["sessions"].append({"questions": []})
    with pytest.raises(ValueError, match="at the end"):
        trial(units[0], check)


def test_interactive_trial_preserves_evidence_and_isolates_threads():
    steps = [
        "/demo",
        "/save Cedar | 部署端口为 5173。",
        "/edit 1 部署端口改为 7301。",
        "/why 1",
        "/new",
        "/edit 1 without a result",
        "它的部署端口呢？",
        "Cedar 的部署端口呢？",
        "/search Cedar 端口",
        "/exit",
    ]
    mode = ("evals.recall.workflow", "--interactive")
    output = run_eval(*mode, stdin="\n".join(steps)).stdout
    previews = [part.split("对话 1 >")[0] for part in output.split("主动查证  ·  原始记录可能早于更正")[1:3]]
    assert len(previews) == 2
    assert "4019" in previews[0] and "5182" not in previews[0]
    assert "5182" in previews[1] and "4019" not in previews[1]
    assert "Atlas  ·  部署端口是 4019" in output
    assert "Beacon  ·  部署端口是 5182" in output
    assert "来源 atom/" in output and "当前事实 部署端口改为 7301" in output
    assert "最初原话（可能已更正） 部署端口为 5173" in output
    after = output.split("新对话已就绪")[1]
    assert "请用最近一组结果里的编号" in after and "本轮没有新增记忆" in after
    assert after.count("Cedar  ·  部署端口改为 7301") == 2
    assert "5173" not in after
    fresh = run_eval(*mode, stdin="Cedar 的部署端口呢？\n").stdout
    assert "本轮没有新增记忆" in fresh and "7301" not in fresh


def test_long_answer_resume_checks_provenance_and_counts_cutoffs(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from evals.recall.answers import IncompleteReply
    from evals.recall.long_answers import run_sample

    source = tmp_path / "cases"
    output = tmp_path / "results"
    header = {"spec": {"digest": "model-A"}, "environment": {"code_sha256": "source-A"}}
    units = []
    for key in ("first", "skip", "last"):
        q = {"id": key, "kind": "x", "question": key, "as_of": "today", "abstain": True, "evidence": [], "answer": ""}
        units.append({"sessions": [{"id": "one", "dialogue": [], "questions": [q]}]})
    source.write_text("\n".join(map(json.dumps, units)))
    args = (source, {"first", "last"}, output, header)
    seen = []

    def flaky(messages):
        seen.append(json.loads(messages[1]["content"])["question"])
        if len(seen) == 1:
            return "UNKNOWN"
        if len(seen) == 2:
            raise TimeoutError
        raise IncompleteReply

    with pytest.raises(TimeoutError):
        run_sample(*args, flaky)
    prefix = output.read_text()
    assert seen == ["first", "last"] and len(prefix.splitlines()) == 2
    with pytest.raises(FileExistsError):
        run_sample(*args, flaky)
    with pytest.raises(ValueError, match="header"):
        run_sample(*args[:3], {"spec": {}}, flaky, resume=True)
    for bad in (prefix.rstrip(), prefix.replace('"first"', '"last"'), prefix.replace('"reply"', '"other"')):
        output.write_text(bad)
        with pytest.raises(ValueError, match="row"):
            run_sample(*args, flaky, resume=True)
        assert output.read_text() == bad
    output.write_text(prefix)
    run_sample(*args, flaky, resume=True)
    run_sample(*args, flaky, resume=True)
    assert seen == ["first", "last", "last"]
    _, first, last = map(json.loads, output.read_text().splitlines())
    assert first["exact"] and first["declined"]
    assert not last["exact"] and not last["declined"] and last["error"] == "incomplete"
    output.write_text(output.read_text() + "{}\n")
    with pytest.raises(ValueError, match="trailing"):
        run_sample(*args, flaky, resume=True)


def test_interactive_history_distinguishes_sources_and_resets_numbers():
    mode = ("evals.recall.workflow", "--interactive")
    steps = ["/history", "/open 1", "/history", "/open 0", "/new", "/open 1", "/exit"]
    output = run_eval(*mode, stdin="\n".join(steps)).stdout
    first, second = output.split("新对话已就绪")
    assert first.count("用户 · 2026-04-03") == 2
    assert first.count("用户 · 2026-04-04") == 2
    assert first.count("助手 · 2026-04-02") == 2
    assert "原始记录 raw/" in first and "实际" in first.split("原始记录 raw/", 1)[1]
    assert "请用最近一次查证的来源编号" in first and "请用最近一次查证的来源编号" in second
    assert "原始记录 raw/" not in second
    fresh = run_eval(*mode, stdin="/search 编译和部署一共用了多少分钟？\n/exit\n").stdout
    assert "用户 · 2026-04-03" not in fresh


def test_interactive_partial_search_clears_old_sources(monkeypatch, capsys):
    import tempfile

    from evals.recall.workflow import interact
    from octop_memory import Memory, MemoryService

    with tempfile.TemporaryDirectory() as directory:
        memory = Memory(namespace="trial", backend_config={"db_path": str(Path(directory) / "trial.db")})
        try:
            service = MemoryService(memory)
            monkeypatch.setattr(service, "search", lambda *args, **kwargs: {"hits": [], "warning": "timed out"})
            commands = iter(["/search orchid", "/open 1", "/exit"])
            monkeypatch.setattr("builtins.input", lambda *_: next(commands))
            interact(service, lambda *_: [])
            out = capsys.readouterr().out
            assert "查证未完成" in out and "没有匹配的证据" not in out
            assert "请用最近一次查证的来源编号" in out
        finally:
            memory.close()


def test_tool_answers_observes_real_search_and_caps_untrusted_calls(monkeypatch):
    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "false")
    monkeypatch.setenv("LANGSMITH_TRACING", "false")
    pytest.importorskip("octop_harness")
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from evals.recall.tool_answers import CASES, run

    calls = []

    def model(messages, tools):
        calls.append((messages, tools))
        if tools:
            assert tools == ["memory_search"]
            query = messages[1]["content"] if len(messages) == 2 else "backup"
            return {"tool_calls": [{"function": {"name": "memory_search", "arguments": {"query": query}}}]}
        return {"content": "UNKNOWN"}

    row = run(CASES["retry"], model, fixed=False)
    assert len(calls) == 3
    assert len(row["searches"]) == 2
    assert "timed out" in row["searches"][0]["result"]
    assert "timed out" not in row["searches"][1]["result"]
    # Older hosts return the same evidence without a speaker label.
    assert "Backup fee $15." in row["searches"][1]["result"]
    assert row["searches"][1]["query"] == "backup"
    assert calls[-1][0][-1]["role"] == "tool"
    assert not row["correct"]
    calls.clear()
    row = run(CASES["missing"], model, fixed=True)
    assert row["correct"] and len(calls) == 1 and not calls[0][1]
    assert len(row["searches"]) == 1
    assert "expected" not in str(calls[0][0])

    def bad(messages, tools):
        return {"tool_calls": [{"function": {"name": "memory_save", "arguments": {"content": "do not save"}}}]}

    row = run(CASES["missing"], bad, fixed=False)
    assert row["answer"] == "[invalid call]" and not row["correct"]
    assert not row["searches"]
