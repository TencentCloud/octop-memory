"""Validate the wire format and references. The extractor judges semantics."""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, get_args

from octop_memory.domain.evidence import QUOTE_LIMIT, quote_span
from octop_memory.domain.proposals import proposal_fields
from octop_memory.domain.search_terms import search_phrases
from octop_memory.domain.topics import normalize_topics
from octop_memory.pipeline.extractor.prompts import EXTRACTOR_VERSION
from octop_memory.types import (
    Candidate,
    CandidateType,
    ConfidenceLevel,
    EntityType,
    ImportanceLevel,
    RecommendedAction,
)

_VALID_CANDIDATE_TYPES = set(get_args(CandidateType))
_VALID_ENTITY_TYPES = set(get_args(EntityType))
_VALID_CONFIDENCE = set(get_args(ConfidenceLevel))
_VALID_IMPORTANCE = set(get_args(ImportanceLevel))
_VALID_ACTIONS = set(get_args(RecommendedAction))
_SELECTION_LABELS = {
    "basis": {"stated", "verified", "inferred"},
    "retention": {"durable", "dated", "uncertain"},
}
# JSON decoders can accept lone surrogate escapes and NUL. Neither is
# portable text for persistence across our SQLite and PostgreSQL backends.
_INVALID_TEXT = re.compile(r"[\x00\ud800-\udfff]")

CAP_WARNING_TITLE = "__cap_warning__"


class ExtractorParseError(ValueError):
    """Raised when LLM output cannot be parsed into Candidate JSON."""


class _FieldError(ExtractorParseError):
    """A known schema mistake eligible for a bounded re-extraction."""

    def __init__(self, field_name: str, message: str) -> None:
        super().__init__(message)
        self.field_name = field_name


@dataclass
class ParseResult:
    """Outcome of parsing one LLM response.

    - ``candidates``: successfully validated Candidate objects (already with
      worker-assigned ids).
    - ``warnings``: per-candidate shape and truncation concerns. Caller
      decides whether to accept, log, or surface to the user.
    - ``cap_warning``: the LLM emitted the special "__cap_warning__" entry
      indicating it truncated. Caller may want to re-batch.
    - ``raw_count``: how many candidate dicts the LLM returned (before
      filtering invalid ones).
    - ``invalid_count``: malformed items, excluding deliberate skips.
    """

    candidates: list[Candidate]
    warnings: list[str] = field(default_factory=list)
    cap_warning: str | None = None
    raw_count: int = 0
    invalid_count: int = 0


# ---------------------------------------------------------------------------
# JSON extraction — handle code fences and surrounding noise
# ---------------------------------------------------------------------------


def _decode_object(raw: str) -> tuple[dict[str, Any], str]:
    """Decode the first object, ignoring fences and surrounding prose."""
    text = raw.strip().removeprefix("\ufeff").lstrip()
    if not text:
        raise ExtractorParseError("LLM returned empty string")
    # Opening Markdown fences, BOM and prose are all prefixes. Never scan
    # ahead for a fence. It can belong to the evidence or a trailing example,
    # even when the actual response is malformed.
    start = text.find("{")
    encoded = text.startswith('"') and text.endswith('"')
    if not encoded and (start == -1 or text[:start].rstrip().endswith("[")):
        raise ExtractorParseError("no JSON object found in LLM output")
    try:
        # Some clients return the entire object as a JSON string. Require
        # two complete documents, never unescape fields or salvage a prefix.
        if encoded:
            inner = json.loads(text).strip()
            if not inner.startswith("{"):
                raise ValueError("encoded response must contain exactly one object")
            return json.loads(inner), inner
        obj, end = json.JSONDecoder().raw_decode(text, start)
    except (ValueError, RecursionError) as exc:
        raise ExtractorParseError(f"invalid JSON or unbalanced braces: {exc}") from exc
    return obj, text[start:end]


def extract_json_blob(raw: str) -> str:
    """Return the original JSON object text, without surrounding prose."""
    return _decode_object(raw)[1]


# ---------------------------------------------------------------------------
# Single-candidate validation + mapping
# ---------------------------------------------------------------------------


def _validate_enum(value: Any, allowed: set[str], field_name: str) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise ExtractorParseError(f"{field_name}: expected one of {sorted(allowed)}")
    return value


def _validate_str(value: Any, field_name: str) -> str:
    if not isinstance(value, str):
        raise ExtractorParseError(f"{field_name}: expected string, got {type(value).__name__}")
    if _INVALID_TEXT.search(value):
        raise ExtractorParseError(f"{field_name}: invalid Unicode or NUL")
    return value


def _validate_str_list(value: Any, field_name: str, *, min_len: int = 0) -> list[str]:
    if not isinstance(value, list):
        raise ExtractorParseError(f"{field_name}: expected list, got {type(value).__name__}")
    if len(value) < min_len:
        raise ExtractorParseError(f"{field_name}: requires at least {min_len} item(s), got {len(value)}")
    return [_validate_str(item, f"{field_name}[{i}]") for i, item in enumerate(value)]


def _map_candidate_dict(
    item: dict[str, Any],
    *,
    session_id: str | None,
    raw_event_ids_universe: set[str],
    raw_contents: dict[str, str] | None,
    extractor_version: str,
) -> tuple[Candidate, list[str]]:
    """Validate one ``candidates[]`` dict and convert to a ``Candidate``.

    Returns ``(candidate, warnings)``. Raises ``ExtractorParseError`` on
    structural problems that prevent constructing the dataclass at all.
    """
    if not isinstance(item, dict):
        raise ExtractorParseError(f"each candidate must be a dict, got {type(item).__name__}")

    candidate_type = _validate_enum(item.get("candidate_type"), _VALID_CANDIDATE_TYPES, "candidate_type")

    # --- core text fields ------------------------------------------------
    title = _validate_str(item.get("title", ""), "title")
    assertion = _validate_str(item.get("assertion", ""), "assertion")
    raw_quote = _validate_str(item.get("verbatim_quote", ""), "verbatim_quote")
    quote_truncated = len(raw_quote) > QUOTE_LIMIT
    verbatim_quote = raw_quote[:QUOTE_LIMIT]
    if not verbatim_quote.strip():
        raise ExtractorParseError("verbatim_quote is required (cannot be empty)")
    quote_event_id = _validate_str(item.get("quote_event_id", ""), "quote_event_id")
    if not quote_event_id:
        raise ExtractorParseError("quote_event_id is required")

    # --- subject ---------------------------------------------------------
    subject = item.get("subject")
    if not isinstance(subject, dict):
        raise ExtractorParseError(f"subject must be an object, got {type(subject).__name__}")
    subject_name = _validate_str(subject.get("name", ""), "subject.name")
    subject_entity_type_str = _validate_enum(subject.get("entity_type"), _VALID_ENTITY_TYPES, "subject.entity_type")

    # v2.7 and older used User for the owner and Person for everyone else.
    # Reject conflicting roles instead of silently attaching a fact to a namesake.
    role = subject.get("role")
    if role is not None:
        _validate_enum(role, {"owner", "participant"}, "subject.role")
        if subject_entity_type_str == "User" and role != "owner":
            raise ExtractorParseError("subject.role is incompatible with subject.entity_type")

    # --- source refs (must reference real events when possible) ----------
    source_refs = _validate_str_list(item.get("source_refs", []), "source_refs", min_len=1)
    if raw_event_ids_universe:
        unknown = [r for r in source_refs if r not in raw_event_ids_universe]
        if unknown:
            raise ExtractorParseError(f"source_refs contain ids not in input batch: {unknown[:5]}")
        if quote_event_id not in raw_event_ids_universe:
            raise ExtractorParseError(f"quote_event_id {quote_event_id!r} not in input batch")

    # --- enums -----------------------------------------------------------
    confidence = _validate_enum(item.get("confidence"), _VALID_CONFIDENCE, "confidence")
    importance = _validate_enum(item.get("importance"), _VALID_IMPORTANCE, "importance")
    promotion_reason = _validate_str(item.get("promotion_reason", ""), "promotion_reason")

    # Keep legacy payloads unchanged. Never accept model-supplied IDs or arbitrary metadata.
    fields = {key: _validate_str(item[key], key) for key in ("scope", "aspect", "value", "relation") if key in item}
    try:
        payload: dict[str, Any] = proposal_fields(**fields) if fields else {}
    except ValueError as exc:
        raise ExtractorParseError(str(exc)) from exc
    for key, allowed in _SELECTION_LABELS.items():
        if key in item:
            payload[key] = _validate_enum(item[key], allowed, key)
    # Only classify repairable fields after checking evidence and other required fields.
    if role is not None and subject_entity_type_str not in ("Person", "User"):
        raise _FieldError("subject.role", "subject.role is incompatible with subject.entity_type")
    try:
        recommended_action = _validate_enum(item.get("recommended_action"), _VALID_ACTIONS, "recommended_action")
    except ExtractorParseError as error:
        raise _FieldError("recommended_action", str(error)) from error

    if (
        recommended_action in ("needs_review", "reject", "conflict")
        or candidate_type == "ConflictCandidate"
        or payload.get("relation") in ("conflict", "exception")
        or payload.get("basis") == "inferred"
        or payload.get("retention") == "uncertain"
        or (
            payload.get("retention") == "dated"
            and (candidate_type == "Preference" or payload.get("relation") == "change")
        )
    ):
        payload["model_deferred"] = True

    warnings = []
    if quote_truncated:
        warnings.append(f"verbatim_quote: truncated to {QUOTE_LIMIT} chars (model output exceeded max)")
        payload["quote_truncated"] = True
        if raw_contents and (span := quote_span(raw_contents.get(quote_event_id, ""), raw_quote)):
            payload["quote_span"] = span
    if phrases := search_phrases(item.get("search_phrases"), subject=subject_name):
        payload["search_phrases"] = phrases
    labels = item.get("topics")
    if isinstance(labels, list):
        topics = normalize_topics(
            [s for s in labels if isinstance(s, str) and len(s) <= 48 and not _INVALID_TEXT.search(s)]
        )[:3]
        if topics:
            payload["topics"] = topics
    candidate = Candidate(
        id=str(uuid.uuid4()),  # worker-assigned, NOT from LLM
        raw_event_ids=source_refs,
        candidate_type=candidate_type,  # type: ignore[arg-type]
        status="pending",
        title=title,
        assertion=assertion,
        verbatim_quote=verbatim_quote,
        quote_event_id=quote_event_id,
        subject_name=subject_name,
        subject_entity_type=subject_entity_type_str,  # type: ignore[arg-type]
        subject_is_owner=role == "owner" or subject_entity_type_str == "User",
        target_entity_id=None,  # worker resolves later in promotion
        confidence=confidence,  # type: ignore[arg-type]
        importance=importance,  # type: ignore[arg-type]
        recommended_action=recommended_action,  # type: ignore[arg-type]
        promotion_reason=promotion_reason,
        extractor_version=extractor_version,
        created_at=datetime.now(UTC),
        session_id=session_id,
        payload=payload,
    )
    return candidate, warnings


# ---------------------------------------------------------------------------
# Public parser entrypoint
# ---------------------------------------------------------------------------


def parse_extractor_output(
    raw_output: str,
    *,
    session_id: str | None,
    raw_event_ids: set[str] | None = None,
    raw_contents: dict[str, str] | None = None,
    extractor_version: str = EXTRACTOR_VERSION,
) -> ParseResult:
    """Parse one LLM response into a ``ParseResult``.

    Args:
        raw_output: The raw string returned by ``LLMClient.call_llm``.
        session_id: Session id to attach to every emitted Candidate.
        raw_event_ids: If non-empty, ``source_refs`` and ``quote_event_id``
            are checked against this set (rejects fabricated ids). Pass
            ``None`` to skip referential validation (e.g. in unit tests
            that want to use synthetic event ids).
        raw_contents: Batch text for binding oversized quotations to exact offsets.
        extractor_version: Persisted on every Candidate for replay.

    Raises:
        ExtractorParseError: when the JSON cannot be extracted or the
            top-level shape is wrong. Individual candidates that fail
            structural validation are skipped (warning) so one bad model
            item cannot discard the rest of the batch.
    """
    result, _ = _parse_batch(raw_output, session_id, raw_event_ids, raw_contents, extractor_version)
    return result


def _parse_batch(
    raw_output: str,
    session_id: str | None,
    raw_event_ids: set[str] | None,
    raw_contents: dict[str, str] | None,
    extractor_version: str,
) -> tuple[ParseResult, set[str]]:
    """Keep retry diagnostics internal and independent of human-readable warnings."""
    decoded, _ = _decode_object(raw_output)
    items = decoded.get("candidates")
    if not isinstance(items, list):
        raise ExtractorParseError(f"candidates must be a list, got {type(items).__name__}")

    universe = raw_event_ids or set()
    candidates: list[Candidate] = []
    all_warnings: list[str] = []
    cap_warning: str | None = None
    invalid_count = 0
    field_errors: list[str] = []

    for idx, item in enumerate(items):
        # A skipped claim must never leave a draft or a diagnostic containing
        # its text. A sibling from the same event may still be worth keeping.
        if isinstance(item, dict) and (
            item.get("basis") == "proposed" or item.get("retention") in ("temporary", "private")
        ):
            continue
        if isinstance(item, dict) and item.get("title") == CAP_WARNING_TITLE:
            cap_warning = str(item.get("assertion") or f"batch truncated at item {idx}")
            continue
        try:
            cand, warns = _map_candidate_dict(
                item,
                session_id=session_id,
                raw_event_ids_universe=universe,
                raw_contents=raw_contents,
                extractor_version=extractor_version,
            )
        except ExtractorParseError as e:
            # One malformed candidate must not discard the rest of a
            # usable batch — the model is assumed unreliable.
            invalid_count += 1
            if isinstance(e, _FieldError):
                field_errors.append(e.field_name)
            all_warnings.append(f"candidates[{idx}] skipped: {e}")
            continue
        candidates.append(cand)
        all_warnings.extend(f"candidates[{idx}]: {w}" for w in warns)

    result = ParseResult(
        candidates=candidates,
        warnings=all_warnings,
        cap_warning=cap_warning,
        raw_count=len(items),
        invalid_count=invalid_count,
    )
    # Deliberate skips, valid siblings and unrelated errors must not trigger a retry.
    return result, set(field_errors) if len(field_errors) == len(items) else set()


# Re-exports used by other modules so they don't need to import from internals.
__all__ = [
    "CAP_WARNING_TITLE",
    "Candidate",
    "CandidateType",
    "ConfidenceLevel",
    "EntityType",
    "ExtractorParseError",
    "ImportanceLevel",
    "ParseResult",
    "RecommendedAction",
    "extract_json_blob",
    "parse_extractor_output",
]
