"""Claim-level selection and source fidelity of generic extraction."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from octop_memory import Memory, MemoryService
from octop_memory.domain.evidence import evidence_risk
from octop_memory.pipeline.extractor import CandidateExtractor, ExtractionResult
from octop_memory.pipeline.extractor.parser import ExtractorParseError, extract_json_blob, parse_extractor_output
from octop_memory.pipeline.extractor.prompts import render_prompt
from octop_memory.pipeline.promotion.fallback import run_fallback_pass
from octop_memory.ports.llm import LLMOutputLimitError, MockLLMClient
from octop_memory.types import RawEvent, RawEventType


def _event(text: str, event_type: RawEventType = "user_message", key: str = "e1") -> RawEvent:
    return RawEvent(
        id=key,
        host="test",
        session_id="demo",
        thread_id=None,
        user="owner",
        timestamp=datetime.now(UTC),
        event_type=event_type,
        content=text,
        payload={},
    )


def _item(event: RawEvent, **fields: object) -> dict[str, object]:
    return {
        "candidate_type": "Fact",
        "subject": {"name": "Studio", "entity_type": "Project"},
        "assertion": event.content,
        "verbatim_quote": event.content,
        "quote_event_id": event.id,
        "source_refs": [event.id],
        "confidence": "high",
        "importance": "medium",
        "recommended_action": "promote",
        **fields,
    }


def _extract(events: list[RawEvent], *items: dict[str, object]) -> ExtractionResult:
    reply = json.dumps({"candidates": items})
    return CandidateExtractor(llm=MockLLMClient(default_response=reply)).extract(events)


@pytest.fixture(params=["sqlite", "postgres"])
def memory(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Memory]:
    config = (
        {"db_path": str(tmp_path / "selection.sqlite")}
        if request.param == "sqlite"
        else {"dsn": request.getfixturevalue("postgres_dsn")}
    )
    with closing(Memory("selection_" + uuid4().hex, request.param, config)) as store:
        try:
            yield store
        finally:
            if request.param == "postgres":
                assert hasattr(store.backend, "purge_namespace")
                store.backend.purge_namespace()


def test_selection_is_per_claim_and_persists_only_reusable_details(memory: Memory) -> None:
    rule = "以后排练要提前发谱。"
    privacy = "不要向同事解释原因。"
    secret = "原因是我的私人安排。"
    once = "只限本次使用纸质版。"
    event = memory.add_raw(rule + privacy + secret + once, event_type="user_message", session_id="rehearsal")
    items = [
        _item(event, assertion=text, verbatim_quote=text, retention=policy, basis="stated")
        for text, policy in [(secret, "private"), (rule, "durable"), (once, "temporary"), (privacy, "durable")]
    ]
    llm = MockLLMClient(default_response=json.dumps({"candidates": items, "episodes": []}))
    service = MemoryService(memory, llm=llm)
    result = service.extract("rehearsal", promote=True, regen_pages=False)
    assert result["failure_reason"] is None and result["candidates"] == 2
    assert result["llm_calls"] == len(llm.calls) == 2  # One batch each for candidates and episodes.
    assert secret not in repr(result)
    assert {a.assertion for a in memory.list_atoms()} == {rule, privacy}
    assert secret not in repr(memory.list_candidates())
    assert service.extract("rehearsal", regen_pages=False)["events_extracted"] == 0
    assert len(llm.calls) == 2


def test_source_and_uncertainty_survive_storage_and_fallback(memory: Memory) -> None:
    event = memory.add_raw("Maybe we should use a shared calendar.", event_type="assistant_message")
    other = memory.add_raw("Show me the costs first.", event_type="user_message")
    proposal = _item(event, candidate_type="Decision", assertion="Studio chose a shared calendar.")
    unsupported = dict(proposal, source_refs=[event.id, other.id], basis="stated")
    items = [
        dict(proposal, basis="proposed"),
        unsupported,
        _item(other, basis="inferred"),
        _item(other, retention="uncertain"),
    ]
    result = _extract([event, other], *items)
    assert result.llm_calls == 1 and len(result.candidates) == 3
    assert all(c.payload["model_deferred"] for c in result.candidates)
    memory.add_candidates(result.candidates)
    assert memory.promote_candidates(result.candidates).needs_review == 3
    assert not run_fallback_pass(memory, now=other.timestamp + timedelta(days=10)).stale_promoted
    assert not memory.list_atoms()


def test_short_feedback_has_an_object_and_a_primary_human_quote() -> None:
    question = _event("是否每周安排两天集中培训？", "assistant_message")
    reply = _event("不合适，团队现在人手不够。", key="e2")
    item = _item(
        reply,
        assertion="团队目前人手不足，不适合每周安排两天集中培训。",
        source_refs=[question.id, reply.id],
        basis="stated",
        promotion_reason="以后安排培训时需考虑团队人手",
    )
    events = [question, reply]
    [draft] = _extract(events, item).candidates
    assert draft.verbatim_quote == reply.content and draft.raw_event_ids == [question.id, reply.id]
    assert draft.assertion == item["assertion"] and evidence_risk(draft, reply) is None


def test_short_confirmation_links_to_the_experiment_but_keeps_the_user_as_source() -> None:
    observation = _event("The offline build passed. Use it as the default?", "assistant_message")
    answer = _event("Yes.", key="e2")
    choice = _item(
        answer,
        candidate_type="Decision",
        assertion="Studio will use the offline build by default.",
        source_refs=[observation.id, answer.id],
    )
    verified = _item(observation, basis="verified", assertion="The offline build passed.")
    decision, result = _extract([observation, answer], choice, verified).candidates
    assert evidence_risk(decision, answer) is None and evidence_risk(result, observation) is None
    assert decision.raw_event_ids == [observation.id, answer.id]


@pytest.mark.parametrize(
    ("source", "quote", "kind", "review"),
    [
        ("Just for today, use large print.", "use large print", "Preference", True),
        ("手册换成横版，仅限本次。", "手册换成横版", "Decision", True),
        ("请用彩色打印，只是今天。", "请用彩色打印", "Preference", True),
        ("Use email this time only.", "Use email", "Fact", True),
        ("请记住今天系统已完成迁移。", "今天系统已完成迁移", "Fact", False),
        ("从今天起，报表默认按月归档。", "报表默认按月归档", "Preference", False),
        ("仅限本次拍照。以后会议要录音。", "以后会议要录音", "Preference", False),
        ("仅限本次用纸质版，以后用电子版。", "以后用电子版", "Preference", False),
        ("Use large print every week, not just for today.", "Use large print every week", "Preference", False),
    ],
)
def test_explicit_one_off_cannot_become_a_default_when_tags_are_missing(
    source: str, quote: str, kind: str, review: bool
) -> None:
    event = _event(source)
    item = _item(event, verbatim_quote=quote, assertion=quote, candidate_type=kind)
    [draft] = _extract([event], item).candidates
    assert evidence_risk(draft, event) == ("model_deferred" if review else None)


def test_verified_result_and_dated_fact_are_not_unconfirmed_preferences() -> None:
    event = _event("Import completed on 3 July.", "tool_result")
    items = [
        _item(event, basis="verified", retention="dated"),
        _item(event, basis="verified", candidate_type="Preference", assertion="Always import in July."),
    ]
    fact, preference = _extract([event], *items).candidates
    assert fact.payload == {"basis": "verified", "retention": "dated"}
    assert evidence_risk(fact, event) is None and evidence_risk(preference, event) == "model_deferred"


def test_a_dated_event_can_be_remembered_without_changing_a_setting() -> None:
    event = _event("Remember that the preview opened on June 7, for today only.")
    history = _item(event, retention="dated")
    fact, preference, change = _extract(
        [event], history, dict(history, candidate_type="Preference"), dict(history, relation="change")
    ).candidates
    assert evidence_risk(fact, event) is None
    assert evidence_risk(preference, event) == evidence_risk(change, event) == "model_deferred"


def test_invalid_labels_are_local_and_legacy_payloads_are_unchanged() -> None:
    old = _item(_event("Use rainproof cases."))
    items = [dict(old, basis=["stated"]), old, dict(old, retention="sensitive notes")]
    result = parse_extractor_output(json.dumps({"candidates": items}), session_id=None)
    [candidate] = result.candidates
    assert candidate.payload == {} and result.raw_count == 3
    assert len(result.warnings) == 2 and "sensitive notes" not in repr(result.warnings)


def test_bad_text_cannot_poison_storage_of_other_candidates(memory: Memory) -> None:
    event = memory.add_raw("Pin the panel.", event_type="user_message")
    result = _extract([event], _item(event, title="\ud800"), _item(event, value="a\0b"), _item(event))
    assert len(result.warnings) == 2 and result.llm_calls == 1
    [valid] = result.candidates
    memory.add_candidate(valid)
    assert memory.promote_candidates([valid]).promoted == 1


def test_v3_and_future_extractors_require_property_value_in_the_primary_quote() -> None:
    event = _event("Invoice currency is EUR.")
    item = _item(event, scope="invoices", aspect="currency", value="USD")
    [draft] = _extract([event], item).candidates
    for version in (draft.extractor_version, "v3.0", "v3.1", "v4.0", "v10.0"):
        assert evidence_risk(replace(draft, extractor_version=version), event) == "unquoted_value"
    for version in ("v2.8", "host-facts/v2"):
        assert evidence_risk(replace(draft, extractor_version=version), event) is None


def test_prompt_asks_for_selection_without_per_claim_questionnaires() -> None:
    prompt = render_prompt("[]")
    for term in ("basis", "retention", "private", "short reply", "feedback", "future use", "promotion_reason"):
        assert term in prompt
    assert len(prompt) < 4100


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("", ""),
        ("\ufeff", ""),
        ("Here is the result.\n", "\nDone."),
        ("Here is the result.\n", "\nExample\n```json\n{}\n```"),
        ("结果如下。\n```JSON\n", "\n```\n以上。"),
        ("```\n", "\n```"),
    ],
)
@pytest.mark.parametrize("escaped", [False, True])
def test_embedded_fences_and_escaped_values_preserve_the_entire_batch(start: str, end: str, escaped: bool) -> None:
    sample = '格式示例 ```json {"path":"C:\\\\tmp","value":"}"}```\n复核 "🪴"'
    events = [_event(f"{n}. {sample}", key=f"r{n}") for n in range(19)]
    body = json.dumps({"candidates": [_item(e) for e in events]}, ensure_ascii=escaped)
    response = start + body + end
    assert extract_json_blob(response) == body
    client = MockLLMClient(default_response=response)
    result = CandidateExtractor(llm=client).extract(events)
    assert result.llm_calls == len(client.calls) == 1 and not result.failure_reason
    assert not result.warnings and len(result.candidates) == len(events)
    for candidate, raw in zip(result.candidates, events, strict=True):
        assert candidate.verbatim_quote == raw.content == candidate.assertion
        assert candidate.quote_event_id == raw.id and candidate.raw_event_ids == [raw.id]
        assert evidence_risk(candidate, raw) is None


def test_broken_outer_json_never_falls_back_to_an_embedded_fence() -> None:
    item = _item(_event("Example ```json {}```"))
    body = json.dumps({"candidates": [item]})
    for bad in (body[:-1], body.replace('"high"', '"high" x'), body[:-1] + "\n```json\n{}\n```"):
        with pytest.raises(ExtractorParseError, match="invalid JSON"):
            parse_extractor_output("Result:\n" + bad, session_id=None)
    with pytest.raises(ExtractorParseError, match="no JSON object"):
        parse_extractor_output("[" + body + "]", session_id=None)


def test_one_complete_encoded_response_is_unwrapped_without_repairing_damaged_json() -> None:
    event = _event('The literal is {"name":"a\\b"}.\nKeep the quotes.')
    body = json.dumps({"candidates": [_item(event)]})
    encoded = json.dumps("\n" + body + "\n")
    client = MockLLMClient(default_response=encoded)
    result = CandidateExtractor(llm=client).extract([event])
    assert result.llm_calls == len(client.calls) == 1
    [candidate] = result.candidates
    assert candidate.verbatim_quote == event.content and evidence_risk(candidate, event) is None
    assert extract_json_blob(encoded.replace("{", r"\u007b")) == body
    for damaged in (encoded[:-1], json.dumps(body[:-1]), json.dumps(body + "{}"), json.dumps(encoded)):
        with pytest.raises(ExtractorParseError):
            parse_extractor_output(damaged, session_id=None)


def test_invalid_batch_preserves_the_cursor_without_retrying_or_discarding_good_siblings(memory: Memory) -> None:
    raw = memory.add_raw("Keep the original receipts.", event_type="user_message", session_id="records")
    bad = _item(raw, source_refs=["fabricated"])
    broken = MockLLMClient(default_response=json.dumps({"candidates": [bad, None], "episodes": []}))
    first = MemoryService(memory, llm=broken).extract("records", regen_pages=False)
    assert first["failure_reason"] and first["llm_calls"] == len(broken.calls) == 1
    assert not memory.list_candidates()
    good = MockLLMClient(default_response=json.dumps({"candidates": [bad, _item(raw)], "episodes": []}))
    service = MemoryService(memory, llm=good)
    second = service.extract("records", promote=False, regen_pages=False)
    assert second["events_extracted"] == second["candidates"] == 1 and not second["failure_reason"]
    assert service.extract("records", regen_pages=False)["events_extracted"] == 0
    assert len(memory.list_candidates()) == 1


@pytest.mark.parametrize("empty_repair", [False, True], ids=["still_invalid", "empty"])
def test_field_repair_commits_only_after_recovering_a_grounded_candidate(memory: Memory, empty_repair: bool) -> None:
    raw = memory.add_raw("Studio keeps the original receipts.", event_type="user_message", session_id="records")
    invalid = _item(raw, subject={"name": "Studio", "entity_type": "Project", "role": "owner"})
    fixed = _item(raw, recommended_action="needs_review")
    missing = fixed.copy()
    del missing["recommended_action"]
    steps = iter(("invalid", "retry", "missing", "fixed", "episode"))
    llm = MockLLMClient(
        key_fn=lambda _: next(steps),
        responses={
            "invalid": json.dumps({"candidates": [invalid]}),
            "retry": json.dumps({"candidates": [] if empty_repair else [invalid]}),
            "missing": json.dumps({"candidates": [missing]}),
            "fixed": json.dumps({"candidates": [fixed]}),
            "episode": '{"episodes":[]}',
        },
    )
    service = MemoryService(memory, llm=llm)
    failed = service.extract("records", promote=False, regen_pages=False)
    assert failed["failure_reason"] and failed["llm_calls"] == len(llm.calls) == 2
    assert not memory.list_candidates() and not memory.get_meta("extracted_ids/v1/records")

    result = service.extract("records", promote=False, regen_pages=False)
    assert not result["failure_reason"] and result["events_extracted"] == result["candidates"] == 1
    assert result["llm_calls"] == 3 and result["episodes"]["llm_calls"] == 1
    assert all(raw.id in call.prompt and raw.content in call.prompt for call in llm.calls[:4])
    restarted = MemoryService(memory, llm=llm)
    assert restarted.extract("records", promote=False, regen_pages=False)["events_extracted"] == 0
    assert len(llm.calls) == 5
    [candidate] = memory.list_candidates()
    assert candidate.recommended_action == "needs_review" and candidate.verbatim_quote == raw.content
    assert candidate.quote_event_id == raw.id and candidate.raw_event_ids == [raw.id]


@pytest.mark.parametrize("field", ["role", "action"])
def test_field_repair_cannot_authorize_automatic_promotion(memory: Memory, field: str) -> None:
    raw = memory.add_raw("Studio stores receipts in the archive.", event_type="user_message", session_id="archive")
    invalid = _item(raw, recommended_action="store")
    if field == "role":
        invalid = _item(
            raw,
            subject={"name": "Studio", "entity_type": "Project", "role": "owner"},
            recommended_action="needs_review",
        )
    repaired = _item(raw, recommended_action="promote", payload={"model_deferred": False})
    steps = iter(("invalid", "repaired", "episode"))
    llm = MockLLMClient(
        key_fn=lambda _: next(steps),
        responses={
            "invalid": json.dumps({"candidates": [invalid]}),
            "repaired": json.dumps({"candidates": [repaired]}),
            "episode": '{"episodes":[]}',
        },
    )
    result = MemoryService(memory, llm=llm).extract("archive", promote=True, regen_pages=False)
    assert not result["failure_reason"] and result["llm_calls"] == len(llm.calls) == 3
    assert result["promotion"]["needs_review"] == 1 and result["promotion"]["promoted"] == 0
    [held] = memory.list_candidates()
    assert held.status == "needs_review" and held.payload["model_deferred"] is True
    assert evidence_risk(held, raw) == "model_deferred" and not memory.list_atoms()


@pytest.mark.parametrize("items", [[], [{"basis": "proposed"}], [{"retention": "temporary"}, {"retention": "private"}]])
def test_deliberate_skips_are_successful_and_need_no_retry(items: list[dict[str, object]]) -> None:
    result = _extract([_event("A passing thought.")], *items)
    assert not result.failure_reason and result.llm_calls == 1
    assert not result.candidates and not result.warnings


@pytest.mark.parametrize("direction", ["chronological", "newest_first"])
def test_adjacent_question_and_answer_fit_in_the_same_existing_batch(direction: str) -> None:
    question = _event("Which day should we send the report?", "assistant_message", "q")
    reply = _event("Friday.", key="a")
    pair = [question, reply] if direction == "chronological" else [reply, question]
    events = [_event("x", key="other"), *pair]
    client = MockLLMClient(default_response='{"candidates":[]}')

    def batches(limit: int) -> list[list[str]]:
        client.reset()
        engine = CandidateExtractor(llm=client, max_events_per_batch=2, max_chars_per_batch=limit)
        result = engine.extract(events, question_ids={"a": "q"})
        assert result.llm_calls == len(client.calls) == 2
        views = [
            json.loads(call.prompt.split("INPUT (raw events to extract from):\n")[1].split("\n\nOUTPUT:")[0])
            for call in client.calls
        ]
        return [[e["event_id"] for e in view] for view in views]

    assert batches(500) == [["other"], [pair[0].id, pair[1].id]]
    # The answer and question together would exceed this budget.
    assert batches(440) == [["other", pair[0].id], [pair[1].id]]


def test_service_keeps_an_eligible_reply_with_its_question_across_the_character_limit(memory: Memory) -> None:
    question = _event("Which day should we send the report?", "assistant_message", "q")
    answer = replace(_event("Friday.", key="a"), timestamp=question.timestamp + timedelta(seconds=1))
    # The store returns the large, unrelated event first. Greedy packing
    # would put the seven-character answer in that batch without its question.
    later = replace(_event("x " * 9780, "tool_result", "other"), timestamp=answer.timestamp + timedelta(seconds=1))
    memory.add_raw_batch([question, answer, later])
    claim = _item(answer, assertion="Send the report on Friday.")

    def key(prompt: str) -> str:
        if "Candidate Memory Extractor" in prompt and question.content in prompt and answer.content in prompt:
            return "together"
        return "other"

    model = MockLLMClient(
        key_fn=key,
        responses={"together": json.dumps({"candidates": [claim]})},
        default_response='{"candidates":[],"episodes":[]}',
    )
    result = MemoryService(memory, llm=model).extract("demo", promote=False, regen_pages=False)
    assert not result["failure_reason"] and result["candidates"] == 1
    assert sum("Candidate Memory Extractor" in c.prompt for c in model.calls) == 2
    [candidate] = memory.list_candidates()
    assert candidate.quote_event_id == answer.id and set(candidate.raw_event_ids) == {question.id, answer.id}


def test_a_short_answer_cannot_authorize_a_claim_when_its_context_did_not_fit() -> None:
    question = _event("Should I prepare a cost estimate?", "assistant_message", "q")
    answer = _event("Yes.", key="a")
    claim = _item(answer, candidate_type="Decision", assertion="The budget is approved.")
    model = MockLLMClient(
        key_fn=lambda prompt: "answer" if answer.content in prompt else "other",
        responses={"answer": json.dumps({"candidates": [claim]})},
        default_response='{"candidates":[]}',
    )
    result = CandidateExtractor(llm=model, max_events_per_batch=1).extract(
        [question, answer], question_ids={answer.id: question.id}
    )
    assert result.llm_calls == 2 and result.failure_reason is None
    [draft] = result.candidates
    assert draft.raw_event_ids == [answer.id] and evidence_risk(draft, answer) == "model_deferred"


def test_split_long_quote_still_refers_to_the_original_raw_event() -> None:
    first = "Old plan. " + "a" * 290 + "\n"
    second = "b" * 290 + " deadline is Friday."
    event = _event(first + second)

    class Client:
        calls = 0

        def call_llm(self, prompt: str, **options: object) -> str:
            self.calls += 1
            if self.calls == 1:
                raise LLMOutputLimitError()
            if self.calls == 2:
                return '{"candidates":[]}'
            assert second in prompt and first.strip() not in prompt
            return json.dumps(
                {
                    "candidates": [
                        _item(event, assertion="Deadline is Friday.", verbatim_quote=second),
                        _item(event, assertion="Outside this fragment.", verbatim_quote=first),
                        _item(event, assertion="Old plan.", verbatim_quote="Old plan."),
                    ]
                }
            )

    result = CandidateExtractor(llm=Client(), max_tokens=1024).extract([event])
    assert result.llm_calls == 3
    valid, forged, unseen = result.candidates
    assert valid.payload["quote_span"]["start"] == len(first)
    assert evidence_risk(valid, event) is None
    assert evidence_risk(forged, event) == "quote_truncated"
    assert unseen.payload.get("model_deferred") is True
    assert evidence_risk(valid, replace(event, content=first + second[:-1] + "!")) == "quote_truncated"


def test_a_one_off_qualifier_beyond_the_display_preview_still_applies() -> None:
    event = _event("Use this cover " + "x" * 260 + ", this time only.")
    [draft] = _extract([event], _item(event, candidate_type="Decision", assertion="Always use this cover.")).candidates
    assert "only" not in draft.verbatim_quote
    assert evidence_risk(draft, event) == "model_deferred"


def test_a_loan_cannot_replace_an_independent_explicit_preference(memory: Memory) -> None:
    usual = "我一直喜欢用陶瓷杯"
    loan = "借同事的保温杯"
    raw = memory.add_raw(f"{usual}，但这次先{loan}，活动结束后还给她。", event_type="user_message")
    accepted = _item(raw, candidate_type="Preference", assertion=usual, verbatim_quote=usual)
    assumed = _item(
        raw,
        candidate_type="Preference",
        assertion="用户每次参加活动都偏好保温杯。",
        verbatim_quote=loan,
        retention="durable",
    )
    result = _extract([raw], accepted, assumed)
    assert result.llm_calls == 1 and len(result.candidates) == 2
    memory.add_candidates(result.candidates)
    batch = memory.promote_candidates(result.candidates)
    assert batch.promoted == batch.needs_review == 1
    assert not run_fallback_pass(memory, now=raw.timestamp + timedelta(days=10)).stale_promoted
    assert [a.assertion for a in memory.list_atoms()] == [usual]


@pytest.mark.parametrize(
    ("source", "quote", "assertion", "kind", "review"),
    [
        ("先借那把小提琴吧。演出后记得归还。", "借那把小提琴", "用户一直喜欢小提琴。", "Preference", True),
        ("从店里借一把折叠椅，用完还回去。", "折叠椅", "用户偏好折叠椅。", "Fact", True),
        ("借了那套工具，明天按时还。", "借了那套工具", "用户总是用这套工具。", "Preference", True),
        ("我每次都会借这台投影仪，用完归还。", "借这台投影仪", "我每次都借这台投影仪。", "Preference", False),
        (
            "I borrowed the mini projector, then returned it.",
            "I borrowed the mini projector",
            "I prefer mini projectors.",
            "Preference",
            True,
        ),
        (
            "Borrow a prime lens and return it by Monday.",
            "Borrow a prime lens",
            "I prefer prime lenses.",
            "Preference",
            True,
        ),
        (
            "I'd like to borrow the red jacket. I'll give it back tonight.",
            "borrow the red jacket",
            "I like red jackets.",
            "Preference",
            True,
        ),
        (
            "I prefer wired microphones. I'll borrow a wireless one and return it tomorrow.",
            "I prefer wired microphones.",
            "I prefer wired microphones.",
            "Preference",
            False,
        ),
        (
            "I always borrow the same bike and return it after each ride.",
            "I always borrow the same bike",
            "I usually borrow that bike.",
            "Preference",
            False,
        ),
        (
            "记住今天借了两套演出服，明天归还。",
            "借了两套演出服，明天归还",
            "今天借了两套演出服，明天归还。",
            "Fact",
            False,
        ),
        (
            "Borrow a reference and return it to the caller.",
            "Borrow a reference",
            "Use borrowed references.",
            "Preference",
            False,
        ),
        ("函数借用切片，然后把引用还给调用方。", "函数借用切片", "函数应当借用切片。", "Preference", False),
    ],
)
def test_loan_and_return_evidence_is_local_to_the_proposed_preference(
    source: str, quote: str, assertion: str, kind: str, review: bool
) -> None:
    event = _event(source)
    claim = _item(event, candidate_type=kind, verbatim_quote=quote, assertion=assertion)
    [draft] = _extract([event], claim).candidates
    assert evidence_risk(draft, event) == ("model_deferred" if review else None)


def test_permission_reversal_holds_only_the_bad_claim_in_a_mixed_message(memory: Memory) -> None:
    restriction = "禁止在木工教室摆放饮料。"
    other = "木工教室允许携带护目镜。"
    event = memory.add_raw(restriction + other, event_type="user_message", session_id="woodwork")
    proposals = [
        _item(event, candidate_type="Decision", verbatim_quote=restriction, assertion="木工教室允许摆放饮料。"),
        _item(event, candidate_type="Decision", verbatim_quote=other, assertion=other),
    ]
    llm = MockLLMClient(default_response=json.dumps({"candidates": proposals, "episodes": []}))
    result = MemoryService(memory, llm=llm).extract("woodwork", promote=True, regen_pages=False)
    assert not result["failure_reason"] and result["candidates"] == 2
    [held] = [c for c in memory.list_candidates() if c.status == "needs_review"]
    assert held.promotion_reason == "evidence review: permission_changed"
    assert held.verbatim_quote == restriction
    assert not run_fallback_pass(memory, now=event.timestamp + timedelta(days=10)).stale_promoted
    assert [atom.assertion for atom in memory.list_atoms()] == [other]


@pytest.mark.parametrize(
    ("source", "assertion"),
    [
        ("严禁在实验室使用明火。", "实验室可以使用明火。"),
        ("在档案室不允许扫描文件。", "档案室扫描文件。"),
        ("操场可以骑自行车。", "禁止在操场骑自行车。"),
        ("访客不得进入仓库。", "访客必须进入仓库。"),
        ("Do not copy the files.", "You can copy the files."),
        ("Guests cannot enter the booth.", "Guests may enter the booth."),
        ("The guides are allowed to record audio.", "The guides must not record audio."),
        ("Printing is prohibited in the lounge.", "Printing is permitted in the lounge."),
        ("We don't allow pets.", "We allow pets."),
        ("You must not edit the logs.", "Edit the logs."),
        ("No filming in the lobby.", "Filming is allowed in the lobby."),
        ("未经许可不得打开样品盒。", "允许打开样品盒。"),
        ("经主管批准后才允许复制记录。", "允许复制记录。"),
        ("Guests may record only with prior approval.", "Guests may record."),
    ],
)
def test_explicit_permission_reversals_and_lost_conditions_need_review(source: str, assertion: str) -> None:
    event = _event(source)
    [draft] = _extract([event], _item(event, assertion=assertion)).candidates
    assert evidence_risk(draft, event) == "permission_changed"


@pytest.mark.parametrize(
    ("source", "quote", "assertion", "review"),
    [
        ("禁止在迎宾区录音。", "录音", "迎宾区允许录音。", True),
        ("禁止开启加热器。", "开启加热器", "开启加热器", True),
        (
            "Visitors are not allowed to touch the exhibit.",
            "touch the exhibit",
            "Visitors can touch the exhibit.",
            True,
        ),
        ("禁止携带工具，允许携带相机。", "禁止携带工具，允许携带相机", "可以携带工具。", True),
        ("禁止携带工具，允许携带相机。", "禁止携带工具，允许携带相机", "可以携带相机。", False),
        ("不能录音，但允许摄影。", "允许摄影", "可以摄影。", False),
        ("北厅禁止录音。南厅允许录音。", "南厅允许录音", "可以在南厅录音。", False),
        ("不是不允许打印。", "不是不允许打印", "允许打印。", False),
        ("我并不禁止使用墨水。", "我并不禁止使用墨水", "我允许使用墨水。", False),
        ("Visitors are not forbidden to enter.", "not forbidden to enter", "Visitors may enter.", False),
        ("I don't like long queues. You may reserve a seat.", "reserve a seat", "You can reserve a seat.", False),
        ("仅经批准后可以查阅记录。", "经批准后可以查阅记录", "仅经批准后允许查阅记录。", False),
        ("Guests may record with approval.", "may record", "Guests are allowed to record with approval.", False),
    ],
)
def test_permission_scope_uses_the_cited_operation_not_nearby_negation(
    source: str, quote: str, assertion: str, review: bool
) -> None:
    event = _event(source)
    [draft] = _extract([event], _item(event, assertion=assertion, verbatim_quote=quote)).candidates
    assert evidence_risk(draft, event) == ("permission_changed" if review else None)
