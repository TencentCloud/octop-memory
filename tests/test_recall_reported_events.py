"""Conservative fallback for retrospective activity reports."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import Mock, patch

import pytest

from octop_memory.pipeline.recall import multi_source as ms
from octop_memory.pipeline.recall.parser import parse_query
from octop_memory.pipeline.recall.scope import PromptScope
from octop_memory.storage.vector.managed import revision
from octop_memory.types import AtomCard

NOW = datetime(2025, 5, 28, 13, tzinfo=UTC)
QUERY = "How many hours did I spend hiking last month?"
FACT = "I spent 12 hours hiking last month."


@pytest.mark.parametrize(
    "case",
    [
        "event",
        "zh",
        "off",
        "strict",
        "speech",
        "wrong",
        "future",
        "stale",
        "sentences",
        "hints",
        "third_party",
        "wrong_activity",
        "observer",
        "other_object",
        "ambiguous_time",
        "participant",
        "multiple_owners",
        "two_clauses",
        "two_dates",
        "retelling",
        "scoped",
        "topic",
        "field",
        "withdrawn",
        "unmanaged",
        "failed",
        "lexical",
        "in_window",
    ],
)
def test_relative_reports_only_fill_an_empty_automatic_event_lookup(case: str) -> None:
    question, text = QUERY, FACT
    if case == "speech":
        question = "What did I say about hiking last month?"
    if case == "zh":
        question, text = "我上个月徒步多久？", "我上个月徒步了十二小时。"
    if case == "sentences":
        text = "I spent 12 hours hiking. I rested last month."
    if case == "hints":
        text = "I rested last month."
    if case == "third_party":
        text = "Someone else spent 12 hours hiking last month."
    if case == "wrong_activity":
        text = "I spent 12 hours studying last month."
    if case == "observer":
        question, text = "Did I bake a cake last month?", "I saw someone bake a cake last month."
    if case == "other_object":
        question, text = "Did I bake a cake last month?", "I baked bread last month."
    if case == "ambiguous_time":
        question, text = "我上个月徒步多久？", "我上个月打网球今天去徒步。"
    if case == "two_clauses":
        text = "I practiced tennis last month but went hiking today."
    if case == "two_dates":
        question, text = "我上个月徒步多久？", "我上个月打网球，今天去徒步。"
    if case == "retelling":
        text = "I discussed hiking last month."
    if case == "field":
        question, text = (
            "Which phone number did I save last month?",
            "I saved a phone number last month.",
        )
    stamp = NOW - timedelta(days=2)
    if case == "wrong":
        stamp = NOW - timedelta(days=80)
    if case == "future":
        stamp = NOW + timedelta(hours=1)
    atom = AtomCard("a", "u", "c", ["r"], text, FACT, "r", ["hiking"], stamp, "high", "high", stamp)
    prior = replace(atom, id="b", occurred_at=NOW - timedelta(days=30), assertion="April hike")
    memory = Mock()
    memory.list_entities.return_value = [Mock(id="other" if case == "participant" else "u")]
    if case == "multiple_owners":
        memory.list_entities.return_value.append(Mock(id="other"))
    memory.get_meta.return_value = "{}"
    memory._embedding_provider.embed_query.return_value = [1.0]
    managed = memory.managed_embedding
    managed.min_similarity, managed.query_budget_ms = 0.32, 2000
    managed.contextual_query = case != "off"
    hits = [("a", "stale" if case == "stale" else revision(atom.assertion))]
    if case == "in_window":
        hits.append(("b", revision(prior.assertion)))
    managed.index.semantic_hits.return_value = hits
    if case == "failed":
        managed.index.semantic_hits.side_effect = ValueError("index unavailable")
    if case == "unmanaged":
        memory.managed_embedding = None
        memory._vector_index.search.return_value = ["a"]
    memory.live_atoms_by_id.return_value = {"a": atom, "b": prior}
    visible = {} if case == "withdrawn" else {"a": "s1", "b": "s2"}
    with (
        patch.object(ms, "_gather_atoms", return_value=[prior] if case == "lexical" else []),
        patch.object(ms, "eligible_origins", return_value=visible),
        patch.object(ms, "vector_errors", return_value=(ValueError,)),
    ):
        result = ms.gather_candidates(
            memory,
            parse_query(question, now=NOW),
            sources=("atom", "vector"),
            prompt_scope=PromptScope.parse(question, question),
            report_clock=None if case == "strict" else NOW,
            entity_anchor_ids=("u",) if case == "scoped" else (),
            topic_ids=("project",) if case == "topic" else (),
        )
    expected = ["a"] if case in {"event", "zh"} else ["b"] if case in {"lexical", "in_window"} else []
    assert [r.source_id for r in result] == expected
    memory._embedding_provider.embed_query.assert_called_once()
    if case != "unmanaged":
        managed.index.semantic_hits.assert_called_once()
