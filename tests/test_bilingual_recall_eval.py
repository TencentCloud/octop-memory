"""Synthetic recall report checks and per-case regression guards."""

import json
import runpy
import subprocess
import sys
from pathlib import Path

import pytest


def _source_projects():
    """Load the synthetic source ownership contract directly from the repository file."""
    fixture_path = Path(__file__).resolve().parents[1] / "evals" / "recall" / "negative_cases.py"
    namespace = runpy.run_path(str(fixture_path))
    return {source_id: project for source_id, project, _ in namespace["FACTS"]}


def _assert_positive_recall(row, expected, source_project):
    """Require the expected source in top five and reject every foreign-project hit."""
    qid = row["qid"]
    assert row["gold"] == expected
    assert expected in row["hits"][:5], f"{qid}: expected {expected!r} in top five, got {row['hits'][:5]!r}"
    expected_project = source_project[expected]
    off_project = [source_id for source_id in row["hits"] if source_project.get(source_id) != expected_project]
    assert not off_project, f"{qid}: off-project hits alongside positive recall: {off_project!r}"


@pytest.fixture(scope="module")
def recall_report():
    result = subprocess.run(
        [sys.executable, "-m", "evals.recall.negative_cases"],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        encoding="utf-8",
        check=True,
        timeout=120,
    )
    return json.loads(result.stdout)


def test_bilingual_recall_runner(recall_report):
    report = recall_report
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


class KnownFalseInjection(AssertionError):
    """The specific same-project weekly-report recall reported in issue #85."""


KNOWN_FAILURES = {"n07", "n09"}


@pytest.mark.parametrize(
    "qid",
    [
        pytest.param(
            f"n{i:02}",
            marks=pytest.mark.xfail(
                reason="Issue #85: same-project weekly-report false injection (a1)",
                raises=KnownFalseInjection,
                strict=True,
            ),
        )
        if f"n{i:02}" in KNOWN_FAILURES
        else f"n{i:02}"
        for i in range(1, 13)
    ],
)
def test_negative_recall_abstains(recall_report, qid):
    """All negative cases still expect no memory; only the reported symptom is allowed."""
    matching = [row for row in recall_report["questions"] if row["qid"] == qid]
    assert len(matching) == 1
    row = matching[0]
    assert row["gold"] is None
    if qid in KNOWN_FAILURES and row["hits"] == ["a1"] and not row["off_project"]:
        raise KnownFalseInjection(f"{qid}: unexpected weekly-report recall")
    assert row["hits"] == [], f"{qid}: expected no memory, got {row['hits']!r}"


@pytest.mark.parametrize(
    "qid, expected",
    [
        ("p01", "a1"),
        ("p02", "a2"),
        ("p03", "a3"),
        ("p04", "b1"),
        ("p05", "b2"),
        ("p06", "b3"),
    ],
)
def test_positive_recall_top5(recall_report, qid, expected):
    """Each positive fixture must have only same-project hits, not just its gold hit."""
    matching = [row for row in recall_report["questions"] if row["qid"] == qid]
    assert len(matching) == 1
    _assert_positive_recall(matching[0], expected, _source_projects())


@pytest.mark.parametrize(
    "qid, expected",
    [
        ("p01", "a1"),
        ("p02", "a2"),
        ("p03", "a3"),
        ("p04", "b1"),
        ("p05", "b2"),
        ("p06", "b3"),
    ],
)
def test_positive_guard_rejects_foreign_atom_and_accepts_rank_five(qid, expected):
    """Each positive guard catches a foreign Atom and permits a same-project rank-five hit."""
    source_project = _source_projects()
    project = source_project[expected]
    foreign_id = next(source_id for source_id, owner in source_project.items() if owner != project)
    contaminated = {
        "qid": qid,
        "gold": expected,
        "hits": [expected, foreign_id],
    }
    with pytest.raises(AssertionError, match="off-project hits"):
        _assert_positive_recall(contaminated, expected, source_project)

    valid_owners = dict(source_project)
    preceding_hits = [f"{qid}-same-project-{index}" for index in range(4)]
    valid_owners.update({source_id: project for source_id in preceding_hits})
    rank_five = {
        "qid": qid,
        "gold": expected,
        "hits": [*preceding_hits, expected],
    }
    _assert_positive_recall(rank_five, expected, valid_owners)
