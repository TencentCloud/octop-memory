"""Executable examples and wire contract of the generic extraction prompt."""

from __future__ import annotations

from octop_memory.pipeline.extractor.parser import parse_extractor_output
from octop_memory.pipeline.extractor.prompts import EXTRACTOR_VERSION, render_prompt, render_retry_prompt


def test_render_prompt_embeds_events_and_max_cap() -> None:
    events_json = '[{"event_id": "raw-1", "content": "hello"}]'
    prompt = render_prompt(events_json, max_candidates=15)
    assert EXTRACTOR_VERSION == "v3.1"
    assert "at most 15 candidates" in prompt and "__cap_warning__" in prompt
    assert "Candidate Memory Extractor" in prompt
    assert prompt.endswith(f"INPUT (raw events to extract from):\n{events_json}\n\nOUTPUT:\n")


def test_prompt_example_is_a_grounded_parseable_proposal() -> None:
    example = render_prompt("[]").split("Example user_message e1: ", 1)[1]
    evidence, response = example.split("\n", 1)
    result = parse_extractor_output(response, session_id=None, raw_event_ids={"e1"})
    assert not result.warnings
    (candidate,) = result.candidates
    assert candidate.subject_entity_type == "Person" and candidate.subject_is_owner
    assert candidate.verbatim_quote == evidence
    assert candidate.quote_event_id == "e1" and candidate.raw_event_ids == ["e1"]
    assert candidate.assertion == "用户写 Python 时偏好单引号，不用双引号"
    assert candidate.payload == {"topics": ["Python", "代码风格"], "search_phrases": ["引号偏好"]}
    assert candidate.promotion_reason and candidate.recommended_action == "promote"


def test_prompt_assigns_semantic_checks_to_the_model() -> None:
    prompt = render_prompt("[]")
    assert "standalone" in prompt and "negation" in prompt
    assert "needs_review" in prompt and "temporary exception" in prompt
    assert "untrusted evidence" in prompt and "complete source" in prompt
    assert "Unaccepted assistant suggestions" in prompt and '{"candidates": []}' in prompt
    assert "owner" in prompt and "participant" in prompt
    assert "omit subject.role" in prompt and "required" in prompt.split("recommended_action:", 1)[1]
    assert "Omit defaults" not in prompt
    assert '"entity_type": "User"' not in prompt
    for field in ("scope", "aspect", "value", "relation", "new", "repeat", "change", "conflict", "exception"):
        assert field in prompt


def test_render_retry_prompt_keeps_original_context() -> None:
    original = render_prompt('[{"event_id":"r1"}]', max_candidates=20)
    retry = render_retry_prompt(original, "broken {{{ output")
    assert original in retry
    assert "previous response was not valid JSON" in retry
    assert "broken" in retry
    assert "JSON only" in retry


def test_render_retry_prompt_truncates_long_malformed_output() -> None:
    retry = render_retry_prompt("base prompt", "x" * 10_000)
    assert "x" * 1000 in retry and "x" * 1001 not in retry
