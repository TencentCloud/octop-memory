"""Executable examples and wire contract of the generic extraction prompt."""

from __future__ import annotations

from octop_memory.pipeline.extractor.parser import parse_extractor_output
from octop_memory.pipeline.extractor.prompts import (
    EXTRACTOR_VERSION,
    render_field_retry_prompt,
    render_prompt,
    render_retry_prompt,
)
from octop_memory.pipeline.promotion.checks import build_atom_from_candidate


def test_render_prompt_embeds_events_and_max_cap() -> None:
    events_json = '[{"event_id": "raw-1", "content": "hello"}]'
    prompt = render_prompt(events_json, max_candidates=15)
    assert EXTRACTOR_VERSION == "v3.1"
    assert "at most 15 candidates" in prompt and "__cap_warning__" in prompt
    assert "Candidate Memory Extractor" in prompt
    assert prompt.endswith(f"INPUT (raw events to extract from):\n{events_json}\n\nOUTPUT:\n")


def test_mixed_language_examples_preserve_source_terms_in_atoms() -> None:
    example = render_prompt("[]").split("Example (format only):\n", 1)[1].split("\n\n", 1)[0]
    first, second, response = example.split("\n", 2)
    evidence = dict(line.split(": ", 1) for line in (first, second))
    result = parse_extractor_output(response, session_id=None, raw_event_ids=set(evidence), raw_contents=evidence)
    assert not result.warnings
    preference, fact = result.candidates
    assert preference.subject_entity_type == "Person" and preference.subject_is_owner
    assert fact.subject_entity_type == "Project" and not fact.subject_is_owner
    assert preference.assertion == "用户偏好单引号"
    assert fact.assertion == "Atlas runs on Linux."
    for candidate, event_id, title, topic, phrase in (
        (preference, "e1", "引号", "排版", "引号偏好"),
        (fact, "e2", "Platform", "Deployment", "operating system"),
    ):
        assert candidate.title == title
        assert candidate.quote_event_id == event_id and candidate.raw_event_ids == [event_id]
        assert candidate.verbatim_quote == evidence[event_id]
        assert candidate.payload == {"topics": [topic], "search_phrases": [phrase]}
        assert candidate.promotion_reason and candidate.recommended_action == "promote"
        atom = build_atom_from_candidate(candidate, atom_id="atom", entity_id="entity")
        assert atom.assertion == candidate.assertion
        assert phrase in atom.search_terms


def test_language_rule_survives_custom_selection_and_retries() -> None:
    events = '[{"event_id":"r1","content":"Je préfère Python pour les rapports."}]'
    original = render_prompt(events, keep_rules="保留常用工具")
    for prompt in (original, render_retry_prompt(original, "{"), render_field_retry_prompt(original, {"subject.role"})):
        instructions, data = prompt.split("INPUT (raw events to extract from):\n")
        assert data.startswith(events)
        _, marker, rule = instructions.partition("For each fact, write ")
        assert marker
        for field in ("title", "assertion", "topics", "search_phrases", "promotion_reason"):
            assert field in rule
        assert "source language of its supporting statement" in rule
        assert "Do not translate" in rule and "mixed-language" in rule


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
