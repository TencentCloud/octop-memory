"""Smoke test for the separate synthetic recall suite, not a quality threshold."""

import json
import subprocess
import sys
from pathlib import Path


def test_bilingual_recall_runner():
    result = subprocess.run(
        [sys.executable, "-m", "evals.recall.negative_cases"],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        encoding="utf-8",
        check=True,
        timeout=120,
    )
    report = json.loads(result.stdout)
    rows = report["questions"]
    negatives = [row for row in rows if row["gold"] is None]
    positives = [row for row in rows if row["gold"] is not None]
    assert len(rows) == len({row["qid"] for row in rows}) == 18
    assert report["negative_cases"] == len(negatives) == 12
    assert report["positive_cases"] == len(positives) == 6
    assert report["correct_abstentions"] == sum(not row["hits"] for row in negatives)
    assert report["false_injections"] == sum(bool(row["hits"]) for row in negatives)
    assert report["correct_abstentions"] + report["false_injections"] == 12
    assert report["top1"] == sum(row["hits"][:1] == [row["gold"]] for row in positives)
    assert report["top5"] == sum(row["gold"] in row["hits"][:5] for row in positives)
    assert report["questions_with_off_project_hits"] == sum(bool(row["off_project"]) for row in rows)
    cross_topic = [row for row in negatives if row["group"] == "cross_topic"]
    assert len(cross_topic) == 6
    assert all(row["distractor"] is not None for row in cross_topic)
    for group in ("small_talk", "cross_topic", "interrogative"):
        assert sum(row["group"] == group and row["language"] == "en" for row in rows) == 3
        assert sum(row["group"] == group and row["language"] == "zh" for row in rows) == 3
