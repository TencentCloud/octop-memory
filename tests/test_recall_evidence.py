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
