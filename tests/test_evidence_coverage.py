"""An unused lexical fact can only complete an explicit, personal request."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from octop_memory import Memory, MemoryService
from octop_memory.pipeline.recall import coverage
from octop_memory.pipeline.recall.budget import estimate_tokens, make_budget_state
from octop_memory.pipeline.recall.diversify import select_for_prompt
from octop_memory.pipeline.recall.parser import parse_query, topic_terms
from octop_memory.pipeline.recall.rerank import RankedSnippet, RerankCandidate, rerank
from octop_memory.pipeline.recall.scope import PromptScope
from octop_memory.pipeline.recall.timeout import Stopwatch, TimeoutExceededError
from octop_memory.types import AtomCard, Entity

DURATION = "How many days passed between when I opened the room reservation and when I finished the mural painting?"
ZH_DURATION = "我从开始木工测试到完成布料绘画之间相隔多少天？"
ZH_EVENTS = (
    "我在3月2日开始木工测试。",
    "木工测试的工具和布料绘画的材料一起购买。",
    "我买了布料绘画的颜料。",
    "我在3月14日完成布料绘画。",
)
EVENTS = (
    "I opened the room reservation on March 2.",
    "I printed the room reservation for the mural painting.",
    "I bought supplies for the mural painting.",
    "I finished the mural painting on March 14.",
)
COUNT = "How many parcels have I packed in total?"
PARCELS = (
    "I packed 3 parcels on January 5, 2025.",
    "I replaced the labels on the parcels.",
    "I prefer packing parcels on weekends.",
    "I packed 6 parcels on January 5, 2025.",
)
REQUEST = "How should I format the shift calendar?"
CALENDAR = (
    "I made a new shift calendar last week.",
    "The printed format of my shift calendar looked odd.",
    "I saved the shift calendar to disk.",
    "Always include hours worked when I ask about the shift calendar.",
)
CHECKS = (
    "我在2025年3月2日完成了3次仓库巡检。",
    "我为仓库巡检准备了清单。",
    "我打印了仓库巡检记录。",
    "我在2025年3月2日完成了6次仓库巡检。",
)


def _rank(memory: Memory, texts: tuple[str, ...], *, owner: bool = True) -> list[RankedSnippet]:
    """Supply a deterministic score order, using real independent, revocable sources."""
    ranked = []
    for i, text in enumerate(texts):
        atom, _, _ = memory.create_atom(text, entity_name="Pat", entity_type="Person", is_owner=owner)
        candidate = RerankCandidate(
            source_id=atom.id,
            layer="atom",
            text=text,
            entity_id=atom.entity_id,
            raw_payload=atom,
            occurred_at=atom.occurred_at,
            lexical_rank=i,
        )
        ranked.append(RankedSnippet(candidate, 0.9 - 0.1 * i))
    return ranked


def _select(
    memory: Memory,
    ranked: list[RankedSnippet],
    query: str = DURATION,
    *,
    participants: tuple[str, ...] = (),
    freeze_budget: bool = False,
    now: datetime | None = None,
    stopwatch: Stopwatch | None = None,
) -> list[RankedSnippet]:
    parsed = parse_query(query)
    budget = make_budget_state()
    selected = select_for_prompt(ranked, cap=3, limit=3, threshold=0.85, budget=budget, origins={})
    assert selected == ranked[:3]
    if freeze_budget:
        budget.bucket_caps["atom"] = budget.total_used
    coverage.complete_coverage(
        memory,
        selected,
        ranked=ranked,
        parsed=parsed,
        terms=topic_terms(parsed),
        scope=PromptScope.parse(query, parsed.topic or query),
        participants=participants,
        sw=stopwatch or Stopwatch(),
        budget=budget,
        threshold=0.85,
        now=now or datetime.now(UTC),
    )
    assert sum(estimate_tokens(h.candidate.text) for h in selected) <= budget.total_used
    return selected


@pytest.mark.parametrize(
    ("query", "texts"),
    [
        (DURATION, EVENTS),
        (COUNT, PARCELS),
        (REQUEST, CALENDAR),
        (REQUEST, (*CALENDAR[:3], "I prefer a two-column shift calendar with weekends shaded.")),
        (
            "What are my options for gardening?",
            (
                "I stopped gardening in winter.",
                "I moved the gardening equipment to the shed.",
                "I bought new gardening gloves.",
                "Always include price ranges when I ask about gardening tools.",
            ),
        ),
        ("我一共完成了多少次仓库巡检？", CHECKS),
        (ZH_DURATION, ZH_EVENTS),
        (
            "How long passed between when I started the pottery workshop and when I submitted the bronze sculpture?",
            (
                "I submitted the bronze sculpture on August 7.",
                "I bought clay for the pottery workshop.",
                "I picked up the pottery workshop schedule.",
                "I joined the pottery workshop starting June 4.",
            ),
        ),
    ],
)
def test_tail_fills_one_gap_under_the_original_owner_cap(
    dual_memory: Memory, query: str, texts: tuple[str, ...]
) -> None:
    ranked = _rank(dual_memory, texts)
    owner = ranked[0].candidate.entity_id
    assert owner
    assert _select(dual_memory, ranked, query, participants=(owner,)) == [*ranked[:2], ranked[3]]


@pytest.mark.parametrize(
    ("query", "texts", "candidate"),
    [
        (DURATION, EVENTS, "I finished the mural painting."),
        (DURATION, EVENTS, "I booked the mural painting on March 14."),
        (DURATION, EVENTS, "I did not finish the mural painting on March 14."),
        (DURATION, EVENTS, "My friend finished the mural painting on March 14."),
        (DURATION, EVENTS, "I finished the mural painting on March 14 with my colleague."),
        (DURATION, EVENTS, "I opened the room reservation on March 1."),
        (DURATION, EVENTS, "I heard someone finished the mural painting on March 14."),
        (DURATION, EVENTS, "The user's daughter finished the mural painting on March 14."),
        (DURATION, EVENTS, "I watched an assistant finish the mural painting on March 14."),
        (DURATION, EVENTS, "I failed to finish the mural painting on March 14."),
        (DURATION, EVENTS, "I finished the mural painting rehearsal on March 14."),
        (ZH_DURATION, ZH_EVENTS, "我在3月14日没完成布料绘画。"),
        (ZH_DURATION, ZH_EVENTS, "我预计在3月14日完成布料绘画。"),
        (ZH_DURATION, ZH_EVENTS, "我在3月14日完成布料绘画的草图。"),
        (COUNT, PARCELS, "I packed 6 parcels on January 5, 2024."),
        (COUNT, PARCELS, "I unpacked 6 parcels on January 5, 2025."),
        (COUNT, PARCELS, "I packed 6 envelopes on January 5, 2025."),
        (COUNT, PARCELS, "I packed 6 parcels for the workshop on January 5, 2025."),
        ("我一共完成了多少次仓库巡检？", CHECKS, "我在2024年3月2日完成了6次仓库巡检。"),
        ("我一共完成了多少次仓库巡检？", CHECKS, "我在2025年3月2日完成了6次楼道巡检。"),
        (COUNT, PARCELS, "I packed 3 parcels on January 5, 2025 at the depot."),
        (REQUEST, CALENDAR, "Always include hours worked when I ask about the holiday calendar."),
        (REQUEST, CALENDAR, "Always include hours worked when I ask about the holiday shift calendar."),
        (REQUEST, CALENDAR, "Always include hours worked when I ask about the shift calendar for holidays."),
        (REQUEST, CALENDAR, "Always include the secret token when I ask about the shift calendar."),
        (REQUEST, CALENDAR, "I might prefer a different shift calendar."),
    ],
)
def test_related_words_are_not_a_missing_fact(
    dual_memory: Memory, query: str, texts: tuple[str, ...], candidate: str
) -> None:
    ranked = _rank(dual_memory, (*texts[:3], candidate))
    assert _select(dual_memory, ranked, query) == ranked[:3]


def test_does_not_substitute_for_a_distinct_requested_term(dual_memory: Memory) -> None:
    ranked = _rank(dual_memory, (*CALENDAR[:2], "I mark holidays in red on the shift calendar.", CALENDAR[-1]))
    question = "How should I format holidays on the shift calendar?"
    assert _select(dual_memory, ranked, question) == ranked[:3]


def test_explicit_query_time_is_never_inferred_from_an_unrelated_pair(dual_memory: Memory) -> None:
    ranked = _rank(dual_memory, PARCELS)
    for suffix in ("on March 5, 2025", "in 2024", "in July", "last week"):
        question = f"How many parcels have I packed {suffix}?"
        assert _select(dual_memory, ranked, question) == ranked[:3]


def test_owner_identity_alone_does_not_authorize_replacement(dual_memory: Memory) -> None:
    ranked = _rank(dual_memory, EVENTS)
    owner = ranked[0].candidate.entity_id
    assert owner
    for question in (
        "What do I know about the mural painting?",
        "How long did I spend on the mural painting?",
        DURATION.replace("I finished", "my friend finished"),
        DURATION.replace("I finished", "we finished"),
    ):
        assert _select(dual_memory, ranked, question) == ranked[:3]
    assert _select(dual_memory, ranked, participants=(owner, "other")) == ranked[:3]
    assert _select(dual_memory, ranked, participants=("other",)) == ranked[:3]


def test_self_reference_does_not_convert_an_arbitrary_person_into_the_owner(dual_memory: Memory) -> None:
    ranked = _rank(dual_memory, EVENTS, owner=False)
    assert _select(dual_memory, ranked) == ranked[:3]


def test_multiple_owner_records_do_not_authorize_an_identity_guess(dual_memory: Memory) -> None:
    ranked = _rank(dual_memory, EVENTS)
    dual_memory.add_entity(Entity("another", "User", "Robin", [], 0, datetime.now(UTC)))
    assert _select(dual_memory, ranked) == ranked[:3]


def test_referenced_people_cannot_supply_evidence_for_the_owner(dual_memory: Memory) -> None:
    dual_memory.create_atom("Morgan usually works alone.", entity_name="Morgan", entity_type="Person")
    ranked = _rank(dual_memory, (*EVENTS[:3], "I finished the mural painting for Morgan on March 14."))
    assert _select(dual_memory, ranked) == ranked[:3]


def test_recheck_includes_the_anchor_of_the_comparison(dual_memory: Memory) -> None:
    dual_memory.create_atom("Morgan usually works alone.", entity_name="Morgan", entity_type="Person")
    ranked = _rank(dual_memory, ("I opened the room reservation for Morgan on March 2.", *EVENTS[1:]))
    assert _select(dual_memory, ranked) == ranked[:3]


def test_an_existing_endpoint_is_never_replaced_by_another_version(dual_memory: Memory) -> None:
    ranked = _rank(dual_memory, (*EVENTS[:2], "I finished the mural painting on April 20.", EVENTS[-1]))
    assert _select(dual_memory, ranked) == ranked[:3]


def test_matching_condition_does_not_bypass_near_duplicate_suppression(dual_memory: Memory) -> None:
    ranked = _rank(dual_memory, ("Earlier, " + CALENDAR[-1], *CALENDAR[1:]))
    timer = Stopwatch()
    assert _select(dual_memory, ranked, REQUEST, stopwatch=timer) == ranked[:3]
    assert "coverage" not in timer.splits


def test_no_crossing_rank_time_budget_or_source_limits(dual_memory: Memory) -> None:
    ranked = _rank(dual_memory, CALENDAR)
    hit = ranked[3]
    c = hit.candidate
    atom = c.raw_payload
    shown = ranked[0].candidate.raw_payload
    assert isinstance(atom, AtomCard) and isinstance(shown, AtomCard)
    assert _select(dual_memory, ranked, REQUEST, freeze_budget=True) == ranked[:3]
    before = c.occurred_at - timedelta(microseconds=1)
    assert _select(dual_memory, ranked, REQUEST, now=before) == ranked[:3]
    assert _select(dual_memory, [*ranked[:3], replace(hit, score=0.3)], REQUEST) == ranked[:3]
    for change in (
        replace(c, lexical_rank=None),
        replace(c, vector_rank=0),
        replace(c, confidence="low"),
        replace(c, text=c.text + " New material."),
        replace(c, raw_payload=replace(atom, raw_event_ids=[shown.quote_event_id])),
        replace(c, raw_payload=replace(atom, quote_event_id=shown.quote_event_id)),
        replace(c, entity_id="other"),
        replace(c, topic_scope="other"),
        replace(c, layer="episode"),
    ):
        timer = Stopwatch()
        altered = [*ranked[:3], replace(hit, candidate=change)]
        assert _select(dual_memory, altered, REQUEST, stopwatch=timer) == ranked[:3]
        assert "coverage" not in timer.splits


def test_rechecks_retirement_of_both_incoming_and_retained_evidence(dual_memory: Memory) -> None:
    ranked = _rank(dual_memory, EVENTS)
    dual_memory.deprecate_atom(ranked[3].candidate.source_id)
    assert _select(dual_memory, ranked) == ranked[:3]
    dual_memory.deprecate_atom(ranked[0].candidate.source_id)
    assert _select(dual_memory, ranked) == ranked[1:3]


def test_timeout_signals_the_outer_visibility_recheck(dual_memory: Memory, monkeypatch: pytest.MonkeyPatch) -> None:
    ranked = _rank(dual_memory, EVENTS)
    timer = Stopwatch()

    def timeout(*args: Any, **kwargs: Any) -> None:
        raise TimeoutExceededError(kwargs["stage"], kwargs["budget_ms"])

    monkeypatch.setattr(coverage, "with_deadline", timeout)
    assert _select(dual_memory, ranked, stopwatch=timer) == ranked[:3]
    assert timer.incomplete and "coverage_timeout" in timer.splits


def test_public_recall_respects_existing_prompt_suppression_and_limit(dual_memory: Memory) -> None:
    ranked = _rank(dual_memory, CALENDAR)
    target = ranked[-1].candidate
    service = MemoryService(dual_memory)
    visible = service.recall(REQUEST)
    assert len(visible.snippets) == 3
    assert target.text in visible.rendered
    assert len(service.recall(REQUEST, limit=2).snippets) == 2
    suppressed = service.recall(REQUEST, manual_context={"MEMORY.md": target.text})
    assert target.source_id not in {s.source_id for s in suppressed.snippets}


def test_public_recall_rechecks_visibility_after_completion_timeout(
    dual_memory: Memory, monkeypatch: pytest.MonkeyPatch
) -> None:
    ranked = _rank(dual_memory, CALENDAR)

    def same_order(*args: Any, **kwargs: Any) -> list[RankedSnippet]:
        # FTS rank varies by driver. Keep real admitted candidates and only
        # force the condition below the cap so both drivers take this branch.
        admitted = {h.candidate.source_id: h for h in rerank(*args, **kwargs)}
        return [replace(admitted[h.candidate.source_id], score=h.score) for h in ranked]

    def withdraw(*args: Any, **kwargs: Any) -> None:
        assert kwargs["stage"] == "coverage"
        for hit in ranked:
            dual_memory.deprecate_atom(hit.candidate.source_id)
        raise TimeoutExceededError(kwargs["stage"], kwargs["budget_ms"])

    monkeypatch.setattr("octop_memory.pipeline.recall.rerank.rerank", same_order)
    monkeypatch.setattr(coverage, "with_deadline", withdraw)
    result = MemoryService(dual_memory).recall(REQUEST)
    assert not result.snippets and not result.rendered
