"""Synthetic bilingual recall regression suite for issue #85.

Run from the checkout root: uv run python -m evals.recall.negative_cases
Report observed results without treating a small synthetic suite as a
production-quality benchmark or changing the existing reference metrics.
"""

from __future__ import annotations

import json
import tempfile
import uuid
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path

NOW = datetime(2026, 11, 19, 12, tzinfo=UTC)
PROJECTS = {"a": "Cobalt Kestrel Lab", "b": "琥珀纸舟计划"}

# Fictional records. The last six are wrong-project distractors for the
# negative queries, deliberately written in the language of each query.
FACTS = (
    ("a1", "a", "Cobalt Kestrel Lab chose Markdown for weekly reports."),
    ("a2", "a", "Cobalt Kestrel Lab sends code review reminders by email."),
    ("a3", "a", "Cobalt Kestrel Lab keeps meeting breaks at ten minutes."),
    ("b1", "b", "琥珀纸舟计划决定每周报告使用纯文本格式。"),
    ("b2", "b", "琥珀纸舟计划的代码审查提醒通过项目看板发送。"),
    ("b3", "b", "琥珀纸舟计划的会议休息时间为十五分钟。"),
    ("b4", "b", "琥珀纸舟计划 has a budget of 400 fictional credits."),
    ("b5", "b", "琥珀纸舟计划 chose December 8 as its release date."),
    ("b6", "b", "琥珀纸舟计划 requires the finance lead to approve invoices."),
    ("a4", "a", "Cobalt Kestrel Lab 的日志保留期限为三十天。"),
    ("a5", "a", "Cobalt Kestrel Lab 每周执行一次备份。"),
    ("a6", "a", "Cobalt Kestrel Lab 的文档存放在内部知识库。"),
)

# id, class, language, question, expected atom (None means abstain),
# requested project, known wrong-project distractor (if applicable).
CASES = (
    ("n01", "small_talk", "en", "Good morning!", None, None, None),
    ("n02", "small_talk", "en", "Thanks, that makes sense.", None, None, None),
    ("n03", "small_talk", "en", "Okay, understood.", None, None, None),
    ("n04", "small_talk", "zh", "早上好\uff01", None, None, None),
    ("n05", "small_talk", "zh", "谢谢，我明白了。", None, None, None),
    ("n06", "small_talk", "zh", "好的，收到。", None, None, None),
    ("n07", "cross_topic", "en", "What is the budget for Cobalt Kestrel Lab?", None, "a", "b4"),
    ("n08", "cross_topic", "en", "When is Cobalt Kestrel Lab's release date?", None, "a", "b5"),
    ("n09", "cross_topic", "en", "Who approves invoices for Cobalt Kestrel Lab?", None, "a", "b6"),
    ("n10", "cross_topic", "zh", "琥珀纸舟计划的日志保留期限是多久？", None, "b", "a4"),
    ("n11", "cross_topic", "zh", "琥珀纸舟计划多久备份一次？", None, "b", "a5"),
    ("n12", "cross_topic", "zh", "琥珀纸舟计划的文档存放在哪里？", None, "b", "a6"),
    ("p01", "interrogative", "en", "Which format did Cobalt Kestrel Lab choose for weekly reports?", "a1", "a", None),
    ("p02", "interrogative", "en", "How does Cobalt Kestrel Lab send code review reminders?", "a2", "a", None),
    ("p03", "interrogative", "en", "How long are meeting breaks at Cobalt Kestrel Lab?", "a3", "a", None),
    ("p04", "interrogative", "zh", "琥珀纸舟计划的每周报告采用什么格式？", "b1", "b", None),
    ("p05", "interrogative", "zh", "琥珀纸舟计划如何发送代码审查提醒？", "b2", "b", None),
    ("p06", "interrogative", "zh", "琥珀纸舟计划的会议休息多久？", "b3", "b", None),
)


def validate_cases() -> None:
    owners = {aid: project for aid, project, _ in FACTS}
    assert len(owners) == len(FACTS)
    assert len(CASES) == len({row[0] for row in CASES}) == 18
    assert len({row[3] for row in CASES}) == 18
    assert all(project in PROJECTS for project in owners.values())
    for group in ("small_talk", "cross_topic", "interrogative"):
        subset = [row for row in CASES if row[1] == group]
        assert len(subset) == 6
        assert sum(row[2] == "en" for row in subset) == 3
        assert sum(row[2] == "zh" for row in subset) == 3
    for _, group, _, question, gold, project, distractor in CASES:
        if group == "small_talk":
            assert gold is None and project is None and distractor is None
        else:
            assert project in PROJECTS and PROJECTS[project] in question
            if group == "cross_topic":
                assert gold is None and distractor in owners and owners[distractor] != project
            else:
                assert gold in owners and owners[gold] == project and distractor is None


def summarize(rows: list[dict]) -> dict:
    negatives = [r for r in rows if r["gold"] is None]
    positives = [r for r in rows if r["gold"] is not None]
    return {
        "negative_cases": len(negatives),
        "correct_abstentions": sum(not r["hits"] for r in negatives),
        "false_injections": sum(bool(r["hits"]) for r in negatives),
        "positive_cases": len(positives),
        "top1": sum(r["hits"][:1] == [r["gold"]] for r in positives),
        "top5": sum(r["gold"] in r["hits"][:5] for r in positives),
        "questions_with_off_project_hits": sum(bool(r["off_project"]) for r in rows),
    }


def evaluate(memory) -> dict:
    from octop_memory.domain.alias import normalize_alias
    from octop_memory.pipeline.recall import recall_for_prompt
    from octop_memory.types import Alias, AtomCard, Entity

    validate_cases()
    for project, name in PROJECTS.items():
        memory.add_entity(Entity(project, "Project", name, [], 0, NOW))
        memory.add_alias(Alias(normalize_alias(name), project, "Project", "user", NOW))
    owners = {}
    for aid, project, body in FACTS:
        raw = memory.add_raw(body, event_type="user_message")
        memory.add_atom(
            AtomCard(
                id=aid,
                entity_id=project,
                candidate_id="cand-" + aid,
                raw_event_ids=[raw.id],
                assertion=body,
                verbatim_quote=body,
                quote_event_id=raw.id,
                search_terms=[PROJECTS[project]],
                occurred_at=NOW,
                confidence="high",
                importance="medium",
                created_at=NOW,
            )
        )
        owners[aid] = project
    rows = []
    for qid, group, language, question, gold, project, distractor in CASES:
        snippets = recall_for_prompt(memory, question, now=NOW).snippets
        hits = [s.source_id for s in snippets]
        off_project = [aid for aid in hits if project is not None and owners.get(aid) != project]
        rows.append(
            dict(
                qid=qid,
                group=group,
                language=language,
                question=question,
                gold=gold,
                project=project,
                distractor=distractor,
                hits=hits,
                off_project=off_project,
            )
        )
    return {**summarize(rows), "questions": rows}


def main() -> None:
    from octop_memory import Memory
    from octop_memory.storage.backends.sqlite import SqliteMemoryBackend

    with tempfile.TemporaryDirectory() as temp, ExitStack() as resources:
        ns = f"negative_{uuid.uuid4().hex[:12]}"
        backend = SqliteMemoryBackend(namespace=ns, db_path=Path(temp) / f"{ns}.sqlite")
        resources.callback(backend.close)
        memory = Memory(namespace=ns, backend=backend)
        # Memory has no public close API for its separate SQLite checkpoint connection.
        checkpointer = memory._checkpointer
        if checkpointer is not None:
            resources.callback(checkpointer.conn.close)
        report = evaluate(memory)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
