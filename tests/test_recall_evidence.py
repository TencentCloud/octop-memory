"""Exercise the source-checkout diagnostics without external datasets or host packages."""

import json
import subprocess
import sys
from pathlib import Path

import pytest


def run_eval(*args, check=True):
    return subprocess.run(
        [sys.executable, "-m", *map(str, args)],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        encoding="utf-8",
        check=check,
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
    run_eval(*command, paired, "--baseline", initial)
    assert json.loads(paired.read_text())["flips"] == {"gained": ["example/both"], "lost": []}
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
