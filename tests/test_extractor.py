"""End-to-end tests for ``CandidateExtractor`` (with ``MockLLMClient``)."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime

import pytest

from octop_memory.pipeline.extractor import (
    CandidateExtractor,
    ExtractionResult,
)
from octop_memory.ports.llm import (
    DEFAULT_EXTRACT_MAX_TOKENS,
    LLMClientError,
    LLMOutputLimitError,
    MockLLMClient,
    NoopLLMClient,
)
from octop_memory.types import RawEvent

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(UTC)


def _make_event(
    event_id: str,
    content: str,
    *,
    event_type: str = "user_message",
    session_id: str | None = "sess-1",
) -> RawEvent:
    return RawEvent(
        id=event_id,
        host="manual",
        session_id=session_id,
        thread_id=None,
        user=None,
        timestamp=_now(),
        event_type=event_type,  # type: ignore[arg-type]
        content=content,
        payload={},
    )


def _candidate_payload(**overrides: object) -> str:
    base: dict[str, object] = {
        "candidate_id": "",
        "candidate_type": "Decision",
        "status": "pending",
        "title": "test",
        "assertion": "decided to use Augment first, NOT replace",
        "verbatim_quote": "decided to use Augment first, NOT replace",
        "quote_event_id": "raw-1",
        "subject": {"name": "Project X", "entity_type": "Project", "entity_id_hint": ""},
        "target_entities": [],
        "source_refs": ["raw-1"],
        "confidence": "high",
        "importance": "high",
        "recommended_action": "promote",
        "promotion_reason": "explicit",
    }
    base.update(overrides)
    return json.dumps({"candidates": [base]})


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


class TestExtractHappyPath:
    def test_basic_extraction(self) -> None:
        events = [_make_event("raw-1", "decided to use Augment first, NOT replace")]
        mock = MockLLMClient(default_response=_candidate_payload())
        extractor = CandidateExtractor(llm=mock)

        result = extractor.extract(events)

        assert isinstance(result, ExtractionResult)
        assert len(result.candidates) == 1
        assert result.failure_reason is None
        assert result.llm_calls == 1
        c = result.candidates[0]
        assert c.id  # worker-assigned uuid
        assert c.session_id == "sess-1"  # auto-detected from events
        assert c.assertion == c.verbatim_quote  # high importance preserved

    def test_empty_event_list_short_circuits(self) -> None:
        # Should not call the LLM at all.
        mock = MockLLMClient(raise_on_call=True)
        extractor = CandidateExtractor(llm=mock)

        result = extractor.extract([])

        assert result.candidates == []
        assert result.llm_calls == 0
        assert mock.calls == []

    def test_default_output_budget_passed_to_llm(self) -> None:
        # A bounded completion budget travels with every call so a
        # reasoning-heavy model cannot run past the client read timeout.
        events = [_make_event("raw-1", "decided to use Augment first, NOT replace")]
        mock = MockLLMClient(default_response=_candidate_payload())
        extractor = CandidateExtractor(llm=mock)

        extractor.extract(events)

        assert len(mock.calls) == 1
        assert mock.calls[0].max_tokens == DEFAULT_EXTRACT_MAX_TOKENS

    def test_explicit_output_budget_override(self) -> None:
        events = [_make_event("raw-1", "decided to use Augment first, NOT replace")]
        mock = MockLLMClient(default_response=_candidate_payload())
        extractor = CandidateExtractor(llm=mock, max_tokens=512)

        extractor.extract(events)

        assert mock.calls[0].max_tokens == 512

    def test_explicit_none_falls_back_to_default_budget(self) -> None:
        # A config layer that resolves "unset" to None must not erase the
        # built-in budget by threading it down as an explicit argument.
        events = [_make_event("raw-1", "decided to use Augment first, NOT replace")]
        mock = MockLLMClient(default_response=_candidate_payload())
        extractor = CandidateExtractor(llm=mock, max_tokens=None)

        extractor.extract(events)

        assert mock.calls[0].max_tokens == DEFAULT_EXTRACT_MAX_TOKENS

    def test_explicit_session_id_overrides_event_session(self) -> None:
        events = [_make_event("raw-1", "x", session_id="auto-detected")]
        mock = MockLLMClient(default_response=_candidate_payload())
        extractor = CandidateExtractor(llm=mock)

        result = extractor.extract(events, session_id="explicit-sess")

        assert result.candidates[0].session_id == "explicit-sess"

    def test_session_id_left_none_when_events_span_sessions(self) -> None:
        events = [
            _make_event("raw-1", "x", session_id="s1"),
            _make_event("raw-2", "y", session_id="s2"),
        ]
        # Use 2 candidates so both source_refs are valid; quote stays raw-1.
        payload = _candidate_payload(source_refs=["raw-1", "raw-2"])
        mock = MockLLMClient(default_response=payload)
        extractor = CandidateExtractor(llm=mock)

        result = extractor.extract(events)

        assert result.candidates[0].session_id is None  # cross-session => no auto

    def test_prompt_includes_event_payload(self) -> None:
        events = [_make_event("raw-1", "memorable thing happened")]
        mock = MockLLMClient(default_response=_candidate_payload())
        extractor = CandidateExtractor(llm=mock)

        extractor.extract(events)

        # The mock recorded the prompt — check our event made it through.
        assert "raw-1" in mock.calls[0].prompt
        assert "memorable thing happened" in mock.calls[0].prompt
        assert mock.calls[0].response_format == "json"
        assert mock.calls[0].tier == "light"


# ---------------------------------------------------------------------------
# Retry logic
# ---------------------------------------------------------------------------


class TestRetry:
    def test_first_response_unparseable_retries_and_succeeds(self) -> None:
        events = [_make_event("raw-1", "x")]
        # Use a key_fn that returns a constant; queue both responses against it
        # via call sequence — easier: use a counter side-effect.

        responses_iter = iter(
            [
                "I cannot comply with that request.",  # bad: not JSON
                _candidate_payload(),  # good
            ]
        )

        class StubLLM:
            calls = 0

            def call_llm(self, prompt: str, **_: object) -> str:
                self.calls += 1
                return next(responses_iter)

        stub = StubLLM()
        extractor = CandidateExtractor(llm=stub)  # type: ignore[arg-type]

        result = extractor.extract(events)

        assert len(result.candidates) == 1
        assert result.llm_calls == 2
        assert any("attempt 1" in w and "parse failed" in w for w in result.warnings)

    def test_retry_exhaustion_returns_failure(self) -> None:
        events = [_make_event("raw-1", "x")]
        mock = MockLLMClient(default_response="completely garbage non-json {{{ ")
        extractor = CandidateExtractor(llm=mock, max_retries=1)

        result = extractor.extract(events)

        assert result.candidates == []
        assert result.failure_reason is not None
        assert "parse failed after 2 attempts" in result.failure_reason
        assert result.llm_calls == 2

    def test_max_retries_zero_means_one_attempt(self) -> None:
        events = [_make_event("raw-1", "x")]
        mock = MockLLMClient(default_response="garbage")
        extractor = CandidateExtractor(llm=mock, max_retries=0)

        result = extractor.extract(events)

        assert result.llm_calls == 1
        assert result.failure_reason is not None


@pytest.mark.parametrize(
    ("bad", "field"),
    [
        ({"subject": {"name": "Project X", "entity_type": "Project", "role": "owner"}}, "subject.role"),
        ({"recommended_action": "untrusted-secret"}, "recommended_action"),
        ({"recommended_action": None}, "recommended_action"),
    ],
)
def test_invalid_field_retries_from_evidence_once(bad: dict[str, object], field: str) -> None:
    responses = iter(["bad", "good"])
    client = MockLLMClient(
        key_fn=lambda _: next(responses),
        responses={"bad": _candidate_payload(**bad), "good": _candidate_payload(recommended_action="needs_review")},
    )
    result = CandidateExtractor(llm=client).extract([_make_event("raw-1", "decided to use Augment first, NOT replace")])
    assert result.failure_reason is None and result.llm_calls == len(client.calls) == 2
    assert any(field in warning for warning in result.warnings)
    retry = client.calls[1].prompt
    assert client.calls[0].prompt in retry and field in retry[len(client.calls[0].prompt) :]
    assert "untrusted-secret" not in retry and "not valid JSON" not in retry
    [candidate] = result.candidates
    assert not candidate.subject_is_owner
    assert candidate.payload["model_deferred"] is True


@pytest.mark.parametrize(
    "reply",
    [
        _candidate_payload(recommended_action="store"),
        _candidate_payload(source_refs=["unknown"]),
        '{"candidates":[]}',
        '{"candidates":[{"retention":"private"}]}',
        "broken",
    ],
    ids=["invalid-again", "fabricated-ref", "empty", "private", "bad-json"],
)
def test_field_retry_requires_a_valid_candidate_and_never_loops(reply: str) -> None:
    responses = iter(["bad", "retry"])
    client = MockLLMClient(
        key_fn=lambda _: next(responses),
        responses={"bad": _candidate_payload(recommended_action="store"), "retry": reply},
    )
    result = CandidateExtractor(llm=client, max_retries=4).extract([_make_event("raw-1", "x")])
    assert not result.candidates and result.failure_reason and result.llm_calls == len(client.calls) == 2


@pytest.mark.parametrize(
    "invalid",
    [
        {"subject": {"name": "Riley", "entity_type": "User", "role": "participant"}},
        {"subject": {"name": "Riley", "entity_type": "Person", "role": "admin"}},
        {"subject": {"name": "Atlas", "entity_type": "Project", "role": "owner"}, "source_refs": ["fabricated"]},
        {"recommended_action": "store", "quote_event_id": "fabricated"},
        {"recommended_action": "store", "retention": "unknown"},
    ],
)
def test_field_retry_never_repairs_bad_identity_evidence_or_retention(invalid: dict[str, object]) -> None:
    client = MockLLMClient(default_response=_candidate_payload(**invalid))
    result = CandidateExtractor(llm=client).extract([_make_event("raw-1", "x")])
    assert result.failure_reason and not result.candidates and result.llm_calls == len(client.calls) == 1


def test_field_retry_respects_disabled_retries_and_preserves_valid_siblings() -> None:
    bad = _candidate_payload(recommended_action="store")
    events = [_make_event("raw-1", "x")]
    result = CandidateExtractor(llm=MockLLMClient(default_response=bad), max_retries=0).extract(events)
    assert result.failure_reason and result.llm_calls == 1
    both = json.loads(bad)["candidates"] + json.loads(_candidate_payload())["candidates"]
    mixed = MockLLMClient(default_response=json.dumps({"candidates": both}))
    result = CandidateExtractor(llm=mixed).extract(events)
    assert result.failure_reason is None and len(result.candidates) == result.llm_calls == 1


@pytest.mark.parametrize("length_first", [True, False])
def test_field_retry_cannot_multiply_growth_or_split(length_first: bool) -> None:
    class Client:
        calls = 0

        def call_llm(self, prompt: str, **options: object) -> str:
            self.calls += 1
            if (self.calls == 1) == length_first:
                raise LLMOutputLimitError()
            return _candidate_payload(recommended_action="store")

    result = CandidateExtractor(llm=Client()).extract([_make_event("raw-1", "x" * 1000)])
    assert result.failure_reason and result.llm_calls == 2
    assert not any("split 1 event" in warning for warning in result.warnings)


# ---------------------------------------------------------------------------
# LLM unavailability
# ---------------------------------------------------------------------------


class TestLLMUnavailable:
    def test_noop_llm_returns_failure_no_raise(self) -> None:
        events = [_make_event("raw-1", "x")]
        extractor = CandidateExtractor(llm=NoopLLMClient())

        result = extractor.extract(events)

        # Must NOT raise — main reply path should never be aborted.
        assert result.candidates == []
        assert result.failure_reason is not None
        assert "no LLM backend" in result.failure_reason
        assert result.llm_calls == 1

    def test_raise_on_call_mock_caught_gracefully(self) -> None:
        events = [_make_event("raw-1", "x")]
        mock = MockLLMClient(raise_on_call=True)
        extractor = CandidateExtractor(llm=mock)

        result = extractor.extract(events)

        assert result.candidates == []
        assert result.failure_reason is not None

    def test_unexpected_provider_error_degrades(self) -> None:
        class _Expired:
            def call_llm(self, prompt: str, **_: object) -> str:
                raise OSError("InvalidSubscription")

        result = CandidateExtractor(llm=_Expired()).extract([_make_event("raw-1", "x")])  # type: ignore[arg-type]
        assert result.candidates == []
        assert result.failure_reason is not None
        assert "InvalidSubscription" in result.failure_reason


# ---------------------------------------------------------------------------
# Cap warning passthrough
# ---------------------------------------------------------------------------


class TestCapWarningPassthrough:
    def test_cap_warning_surfaced_in_extraction_result(self) -> None:
        events = [_make_event("raw-1", "x")]
        cap_payload = json.dumps(
            {
                "candidates": [
                    json.loads(_candidate_payload())["candidates"][0],
                    {
                        "candidate_id": "",
                        "candidate_type": "Fact",
                        "status": "pending",
                        "title": "__cap_warning__",
                        "assertion": "batch truncated, 99 original candidates",
                        "verbatim_quote": "__cap_warning__",
                        "quote_event_id": "raw-1",
                        "subject": {"name": "n", "entity_type": "Fact", "entity_id_hint": ""},
                        "source_refs": ["raw-1"],
                        "confidence": "low",
                        "importance": "low",
                        "recommended_action": "reject",
                        "promotion_reason": "cap",
                    },
                ]
            }
        )
        mock = MockLLMClient(default_response=cap_payload)
        extractor = CandidateExtractor(llm=mock)

        result = extractor.extract(events)

        assert len(result.candidates) == 1
        assert result.cap_warning is not None
        assert "99" in result.cap_warning


def test_model_deferral_is_preserved_without_reprompting() -> None:
    text = "这次周报暂时用英文，下周照旧。"
    mock = MockLLMClient(
        default_response=_candidate_payload(
            assertion="这次周报暂时用英文",
            verbatim_quote=text,
            recommended_action="needs_review",
            promotion_reason="temporary exception",
        )
    )
    result = CandidateExtractor(llm=mock).extract([_make_event("raw-1", text)])
    assert result.llm_calls == 1 and not result.warnings
    (candidate,) = result.candidates
    assert candidate.payload["model_deferred"] is True
    assert candidate.promotion_reason == "temporary exception"


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


class TestExtractorConfig:
    def test_extractor_version_property(self) -> None:
        extractor = CandidateExtractor(llm=MockLLMClient(), extractor_version="v3.x")
        assert extractor.extractor_version == "v3.x"

    def test_max_candidates_propagated_to_prompt(self) -> None:
        events = [_make_event("raw-1", "x")]
        mock = MockLLMClient(default_response='{"candidates": []}')
        extractor = CandidateExtractor(llm=mock, max_candidates=7)

        extractor.extract(events)

        assert "at most 7 candidates" in mock.calls[0].prompt


# ---------------------------------------------------------------------------
# Batching (issue #25): a session backlog must not go into one LLM call
# ---------------------------------------------------------------------------


class TestBatching:
    def test_splits_by_event_count(self) -> None:
        events = [_make_event(f"raw-{i}", "x") for i in range(5)]
        mock = MockLLMClient(default_response='{"candidates": []}')
        extractor = CandidateExtractor(llm=mock, max_events_per_batch=2, max_chars_per_batch=10_000_000)

        result = extractor.extract(events)

        assert len(mock.calls) == 3  # 2 + 2 + 1
        assert result.llm_calls == 3
        assert result.failure_reason is None

    def test_splits_by_char_budget(self) -> None:
        # 3 events of 100 chars each (~300 with overhead); a 700-char budget
        # fits two per batch, so the third starts a new batch.
        events = [_make_event(f"raw-{i}", "x" * 100) for i in range(3)]
        mock = MockLLMClient(default_response='{"candidates": []}')
        extractor = CandidateExtractor(llm=mock, max_events_per_batch=100, max_chars_per_batch=700)

        result = extractor.extract(events)

        assert len(mock.calls) == 2
        assert result.llm_calls == 2

    def test_single_batch_is_unchanged(self) -> None:
        events = [_make_event("raw-1", "decided to use Augment first, NOT replace")]
        mock = MockLLMClient(default_response=_candidate_payload())
        extractor = CandidateExtractor(llm=mock)

        result = extractor.extract(events)

        assert len(mock.calls) == 1
        assert len(result.candidates) == 1
        assert result.failure_reason is None

    def test_candidates_accumulate_across_batches(self) -> None:
        events = [_make_event(f"raw-{i}", "a") for i in range(4)]
        stub = _PerBatchStub()
        extractor = CandidateExtractor(llm=stub, max_events_per_batch=2, max_chars_per_batch=10_000_000)

        result = extractor.extract(events)

        assert len(stub.calls) == 2
        assert len(result.candidates) == 2
        assert result.failure_reason is None
        assert result.llm_calls == 2

    def test_batch_failure_fails_fast_and_reports(self) -> None:
        events = [_make_event(f"raw-{i}", "x") for i in range(4)]

        class _FailSecond:
            calls = 0

            def call_llm(self, prompt: str, **_: object) -> str:
                self.calls += 1
                if self.calls == 2:
                    raise OSError("boom")
                return '{"candidates": []}'

        stub = _FailSecond()
        extractor = CandidateExtractor(llm=stub, max_events_per_batch=1, max_chars_per_batch=10_000_000)

        result = extractor.extract(events)

        # Stops after the failing batch instead of burning the rest.
        assert stub.calls == 2
        assert result.failure_reason is not None
        assert "boom" in result.failure_reason

    def test_rejects_non_positive_batch_limits(self) -> None:
        with pytest.raises(ValueError, match="max_events_per_batch"):
            CandidateExtractor(llm=MockLLMClient(), max_events_per_batch=0)
        with pytest.raises(ValueError, match="max_chars_per_batch"):
            CandidateExtractor(llm=MockLLMClient(), max_chars_per_batch=0)


class _PerBatchStub:
    """Returns one candidate quoting the first event id in the prompt."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def call_llm(self, prompt: str, **_: object) -> str:
        self.calls.append(prompt)
        match = re.search(r'"event_id": "(raw-\d+)"', prompt)
        assert match is not None, "event id missing from prompt"
        event_id = match.group(1)
        return json.dumps(
            {
                "candidates": [
                    {
                        "candidate_id": "",
                        "candidate_type": "Fact",
                        "status": "pending",
                        "title": "t",
                        "assertion": "a",
                        "verbatim_quote": "a",
                        "quote_event_id": event_id,
                        "subject": {"name": "n", "entity_type": "Fact", "entity_id_hint": ""},
                        "target_entities": [],
                        "source_refs": [event_id],
                        "confidence": "high",
                        "importance": "high",
                        "recommended_action": "promote",
                        "promotion_reason": "explicit",
                    }
                ]
            }
        )


class TestLengthRecovery:
    def test_nested_splits_validate_sources_and_keep_budget(self) -> None:
        seen: list[list[str]] = []
        events = [_make_event(f"raw-{i}", f"decision number {i}") for i in range(4)]

        class Client:
            def call_llm(self, prompt: str, **options: object) -> str:
                assert options["max_tokens"] == 333
                assert "retain team decisions" in prompt
                batch, _ = json.JSONDecoder().raw_decode(
                    prompt.rsplit("INPUT (raw events to extract from):", 1)[1].strip()
                )
                ids = [item["event_id"] for item in batch]
                seen.append(ids)
                if len(ids) > 1:
                    raise LLMClientError("TokenHub completion reached the output token limit")
                return _candidate_payload(quote_event_id=ids[0], source_refs=ids)

        result = CandidateExtractor(llm=Client(), max_tokens=333, keep_rules="retain team decisions").extract(events)
        assert result.failure_reason is None
        assert result.llm_calls == len(seen) == 7
        assert [c.quote_event_id for c in result.candidates] == [e.id for e in events]
        assert sum("output length limit: split" in w for w in result.warnings) == 3

    def test_splits_only_the_failed_batch_and_counts_parse_attempts(self) -> None:
        responses = iter(['{"candidates":[]}', "bad JSON", None, '{"candidates":[]}', '{"candidates":[]}'])

        class Client:
            def call_llm(self, prompt: str, **options: object) -> str:
                raw = next(responses)
                if raw is None:
                    raise LLMOutputLimitError("truncated")
                return raw

        result = CandidateExtractor(llm=Client(), max_events_per_batch=2).extract(
            [_make_event(f"e{i}", "abc") for i in range(4)]
        )
        assert result.failure_reason is None
        assert result.llm_calls == 5
        assert any("parse failed" in w for w in result.warnings)

    def test_single_event_split_is_lossless_and_preserves_original(self) -> None:
        original = '城市 "上海"。第一段\\n' + "x" * 280 + "\n\n" + "🌊" * 320
        event = _make_event("same-id", original)
        seen: list[str] = []

        class Client:
            def call_llm(self, prompt: str, **options: object) -> str:
                batch, _ = json.JSONDecoder().raw_decode(
                    prompt.rsplit("INPUT (raw events to extract from):", 1)[1].strip()
                )
                assert len(batch) == 1 and batch[0]["event_id"] == event.id
                seen.append(batch[0]["content"])
                if len(seen) == 1:
                    raise LLMOutputLimitError()
                return '{"candidates":[]}'

        result = CandidateExtractor(llm=Client(), max_tokens=2048).extract([event])
        assert result.failure_reason is None and result.llm_calls == 3
        assert event.content == seen[0] == seen[1] + seen[2] == original

    @pytest.mark.parametrize(
        "error",
        [
            "HTTP 503",
            "HTTP 503 finish_reason=length",
            "HTTP 401 finish_reason=length",
            "timeout",
            "bad token",
            "context_length_exceeded",
        ],
    )
    def test_non_truncation_is_not_split(self, error: str) -> None:
        class Client:
            def call_llm(self, prompt: str, **options: object) -> str:
                raise LLMClientError(error)

        result = CandidateExtractor(llm=Client()).extract([_make_event("a", "a"), _make_event("b", "b")])
        assert result.llm_calls == 1 and result.failure_reason

    @pytest.mark.parametrize(("count", "retries", "calls"), [(1, 1, 2), (2, 0, 1), (64, 1, 6)])
    def test_unrecoverable_is_bounded(self, count: int, retries: int, calls: int) -> None:
        class Client:
            def call_llm(self, prompt: str, **options: object) -> str:
                raise LLMClientError("finish_reason=length")

        result = CandidateExtractor(llm=Client(), max_retries=retries).extract(
            [_make_event(f"e{i}", "hi") for i in range(count)]
        )
        assert result.llm_calls == calls
        assert result.failure_reason and "finish_reason=length" in result.failure_reason
        assert result.candidates == []

    def test_split_budget_is_shared_by_all_initial_batches(self) -> None:
        class Client:
            def call_llm(self, prompt: str, **options: object) -> str:
                if prompt.count('"event_id": "split-id-') > 1:
                    raise LLMOutputLimitError()
                return '{"candidates":[]}'

        result = CandidateExtractor(llm=Client(), max_tokens=2048, max_events_per_batch=2).extract(
            [_make_event(f"split-id-{i}", "hi") for i in range(40)]
        )
        assert result.failure_reason and result.llm_calls == 15 * 3 + 1


def test_auto_grows_on_length_and_keeps_next_batch_warm() -> None:
    budgets: list[object] = []

    class Client:
        def call_llm(self, prompt: str, **options: object) -> str:
            budgets.append(options["max_tokens"])
            if len(budgets) == 1:
                raise LLMOutputLimitError()
            return '{"candidates":[]}'

    llm = Client()
    first = CandidateExtractor(llm=llm, max_tokens="auto").extract([_make_event("e", "short")])
    second = CandidateExtractor(llm=llm).extract([_make_event("e2", "short")])
    assert budgets == [2048, 4096, 4096]
    assert first.llm_calls == 2 and first.failure_reason is None
    assert second.llm_calls == 1
    assert any("budget 2048 -> 4096" in w for w in first.warnings)


def test_budget_growth_shares_json_repair_allowance() -> None:
    class Client:
        calls = 0

        def call_llm(self, prompt: str, **options: object) -> str:
            self.calls += 1
            if self.calls == 1:
                raise LLMOutputLimitError()
            return "bad JSON"

    result = CandidateExtractor(llm=Client(), max_retries=1).extract([_make_event("e", "short")])
    assert result.llm_calls == 2 and "parse failed" in (result.failure_reason or "")


@pytest.mark.parametrize(
    ("speaker", "is_owner"),
    [
        ({"name": "Riley", "entity_type": "Person"}, False),
        ({"name": "RILEY", "entity_type": "Person", "role": "participant"}, False),
        ({"name": "Riley", "entity_type": "User"}, True),
        ({"name": "Riley", "entity_type": "Person", "role": "owner"}, True),
        ({"name": "Another", "entity_type": "Person"}, True),
        ({"name": "Riley"}, True),
        ("Riley", True),
        (None, True),
    ],
)
def test_named_transcript_speaker_corrects_legacy_user_role(speaker: object, is_owner: bool) -> None:
    event = _make_event("raw-1", "Riley: I am a bus driver.")
    if speaker is not None:
        event.payload["speaker"] = speaker
    client = MockLLMClient(
        default_response=_candidate_payload(
            subject={"name": "Riley", "entity_type": "User"},
            verbatim_quote="I am a bus driver.",
            assertion="Riley is a bus driver.",
        )
    )
    item = CandidateExtractor(llm=client).extract([event]).candidates[0]
    assert item.subject_entity_type == "Person" and item.subject_is_owner is is_owner
    assert item.subject_name == "Riley" and item.target_entity_id is None


def test_speaker_projection_excludes_private_payload_and_unknown_roles() -> None:
    from octop_memory.pipeline.extractor import _serialize_events_for_prompt

    event = _make_event("raw-1", "I work at a library.")
    event.payload = {"speaker": {"name": "Riley", "entity_type": "Person", "id": "private-id"}, "token": "secret"}
    projected = json.loads(_serialize_events_for_prompt([event]))[0]
    assert projected["speaker"] == {"name": "Riley", "entity_type": "Person", "role": "participant"}
    assert "secret" not in str(projected) and "private-id" not in str(projected)
    for unknown in ("Person", {"entity_type": [], "name": "Riley"}, {"entity_type": "Project", "name": "Riley"}):
        event.payload["speaker"] = unknown
        assert "speaker" not in json.loads(_serialize_events_for_prompt([event]))[0]


def test_transcript_metadata_cannot_reassign_the_account_or_an_unverified_quote() -> None:
    event = _make_event("raw-1", "Riley: I am a bus driver.")
    for subject, quote in [("User", "I am a bus driver."), ("Riley", "I am a pilot.")]:
        event.payload["speaker"] = {"name": subject, "entity_type": "Person"}
        client = MockLLMClient(
            default_response=_candidate_payload(subject={"name": subject, "entity_type": "User"}, verbatim_quote=quote)
        )
        candidate = CandidateExtractor(llm=client).extract([event]).candidates[0]
        assert candidate.subject_entity_type == "Person" and candidate.subject_is_owner
