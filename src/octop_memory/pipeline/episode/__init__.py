"""Episode Extractor — turns raw events into L2.5 user-diary episodes.

Episodes capture **what happened to the user** and **how they felt**, the
exact category that the candidate extractor explicitly filters out as
"transient emotion / casual chat". This module runs in parallel with the
candidate pipeline so the agent can remember day-to-day life events
("I had a fight with my wife last weekend") without polluting the atom
layer that holds stable facts ("my wife's name is XiaoLi").

Pipeline:
1. Render the episode prompt against a batch of raw events.
2. Call ``LLMClient.call_llm(tier="light", response_format="json")``.
3. Parse the JSON into ``Episode`` dataclasses.
4. Return an :class:`EpisodeExtractionResult`.

The extractor is side-effect-free; the caller persists episodes via
``Memory.add_episodes``.
"""

from __future__ import annotations

import contextlib
import json
import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from octop_memory.domain.datetime import as_utc
from octop_memory.domain.identity import transcript_speaker
from octop_memory.domain.retention import extraction_evidence
from octop_memory.pipeline._length_recovery import LengthRecovery, Truncated
from octop_memory.pipeline.episode.prompts import (
    EPISODE_EXTRACTOR_VERSION,
    render_episode_prompt,
)
from octop_memory.ports.llm import LLMClient
from octop_memory.ports.llm._protocol import LLMClientError, is_output_limit
from octop_memory.ports.llm.budget import ExtractionBudget, InputLimitError
from octop_memory.types import Episode, EpisodeEmotion, RawEvent

logger = logging.getLogger("octop_memory.pipeline.episode")

DEFAULT_MAX_EPISODES = 10

_VALID_EMOTIONS: set[str] = {
    "neutral",
    "happy",
    "sad",
    "angry",
    "anxious",
    "excited",
    "frustrated",
    "grateful",
    "tired",
    "reflective",
}


@dataclass
class EpisodeExtractionResult:
    """Outcome of running the episode extractor on one batch."""

    episodes: list[Episode]
    warnings: list[str] = field(default_factory=list)
    failure_reason: str | None = None
    llm_calls: int = 0


def _diary_evidence(event: RawEvent) -> bool:
    """A user_message may come from another participant in a transcript."""
    if event.event_type != "user_message":
        return False
    if event.payload.get("speaker") is None:
        return True  # ordinary single-account messages, including old captures
    speaker = transcript_speaker(event)
    return speaker is not None and speaker["role"] == "owner"


def _serialize_events_for_prompt(events: list[RawEvent]) -> str:
    """Compact JSON of raw events for the episode prompt.

    Compact JSON of raw events for the prompt; we keep only what the
    LLM needs (event_id / event_type / content / timestamp).

    We deliberately filter to user_message + assistant_message — episodes
    are about user life, tool calls and host writes are noise.
    """
    payload = [
        {
            "event_id": e.id,
            "event_type": e.event_type,
            "content": e.content,
            "timestamp": e.timestamp.isoformat(),
        }
        for e in events
        if e.event_type in ("user_message", "assistant_message")
    ]
    return json.dumps(payload, ensure_ascii=False, indent=2)


class EpisodeExtractor:
    """Stateless orchestrator that turns raw events into Episodes."""

    def __init__(
        self,
        *,
        llm: LLMClient,
        max_episodes: int = DEFAULT_MAX_EPISODES,
        extractor_version: str = EPISODE_EXTRACTOR_VERSION,
        temperature: float = 0.0,
        max_tokens: int | Literal["auto"] | None = None,
        keep_rules: str | None = None,
        skip_rules: str | None = None,
    ) -> None:
        self._llm = llm
        self._max_episodes = max_episodes
        self._extractor_version = extractor_version
        self._temperature = temperature
        self._max_tokens = None if max_tokens == "auto" else max_tokens
        if self._max_tokens is not None and (isinstance(self._max_tokens, bool) or self._max_tokens <= 0):
            raise ValueError("max_tokens must be a positive integer or auto")
        self._keep_rules = keep_rules
        self._skip_rules = skip_rules

    @property
    def extractor_version(self) -> str:
        return self._extractor_version

    def extract(
        self,
        events: list[RawEvent],
        *,
        session_id: str | None = None,
    ) -> EpisodeExtractionResult:
        """Run extraction on a batch of raw events."""
        events = extraction_evidence(events)
        if not events:
            return EpisodeExtractionResult(episodes=[])

        # Best-effort session tag.
        if session_id is None:
            sids = {e.session_id for e in events if e.session_id}
            if len(sids) == 1:
                session_id = sids.pop()

        events = [event for event in events if _diary_evidence(event) or event.event_type == "assistant_message"]
        if not events:
            return EpisodeExtractionResult(episodes=[])

        def merge(parts: list[EpisodeExtractionResult]) -> EpisodeExtractionResult:
            return EpisodeExtractionResult(
                episodes=[episode for part in parts for episode in part.episodes],
                warnings=[warning for part in parts for warning in part.warnings],
                llm_calls=sum(part.llm_calls for part in parts),
            )

        result = LengthRecovery().run(events, lambda batch, depth: self._attempt(batch, session_id, depth), merge)
        # A retry must not multiply the public limit for one extract() call.
        if len(result.episodes) > self._max_episodes:
            result.warnings.append(f"episode list truncated: {len(result.episodes)} > cap {self._max_episodes}")
            result.episodes = result.episodes[: self._max_episodes]
        return result

    def _attempt(
        self, events: list[RawEvent], session_id: str | None, depth: int
    ) -> EpisodeExtractionResult | Truncated[EpisodeExtractionResult]:
        # Assistant messages can give context, but cannot be cited as the
        # owner's words. This also guards assistant-only retries after a split.
        raw_event_index = {e.id: e for e in events if _diary_evidence(e)}
        if not raw_event_index:
            return EpisodeExtractionResult(episodes=[])
        events_json = _serialize_events_for_prompt(events)
        prompt = render_episode_prompt(
            events_json,
            max_episodes=self._max_episodes,
            keep_rules=self._keep_rules,
            skip_rules=self._skip_rules,
        )

        budget = ExtractionBudget(
            self._llm, "episode", sum(len(event.content) for event in events), self._max_tokens, retry=depth == 0
        )
        try:
            raw_output = budget.call(prompt, self._temperature)
        except InputLimitError as e:
            return Truncated(
                EpisodeExtractionResult(episodes=[], failure_reason=str(e)), budget.split, "input context limit"
            )
        except LLMClientError as e:
            if is_output_limit(e):
                return Truncated(
                    EpisodeExtractionResult(
                        episodes=[],
                        warnings=budget.warnings,
                        failure_reason="LLM call failed: finish_reason=length",
                        llm_calls=1 + budget.extra_calls,
                    ),
                    budget.split,
                )
            return EpisodeExtractionResult(
                episodes=[],
                warnings=budget.warnings,
                failure_reason=f"LLM call failed: {e}",
                llm_calls=1 + budget.extra_calls,
            )

        try:
            episodes, warnings = _parse_episode_output(
                raw_output,
                raw_event_index=raw_event_index,
                session_id=session_id,
                extractor_version=self._extractor_version,
                max_episodes=self._max_episodes,
            )
        except _EpisodeParseError as e:
            return EpisodeExtractionResult(
                episodes=[],
                warnings=budget.warnings,
                failure_reason=f"parse failed: {e}",
                llm_calls=1 + budget.extra_calls,
            )

        return EpisodeExtractionResult(
            episodes=episodes,
            warnings=budget.warnings + warnings,
            llm_calls=1 + budget.extra_calls,
        )


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


class _EpisodeParseError(Exception):
    """Internal parse-failure signal."""


def _parse_episode_output(
    raw_output: str,
    *,
    raw_event_index: dict[str, RawEvent],
    session_id: str | None,
    extractor_version: str,
    max_episodes: int,
) -> tuple[list[Episode], list[str]]:
    """Parse LLM JSON into ``Episode`` dataclasses with referential checks."""
    text = raw_output.strip()
    # Strip markdown fences if the model decided to add them despite the prompt.
    if text.startswith("```"):
        first_nl = text.find("\n")
        text = text[first_nl + 1 :] if first_nl != -1 else text
        text = text.removesuffix("```")
        text = text.strip()

    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise _EpisodeParseError(f"invalid JSON: {e}") from e

    if not isinstance(data, dict) or "episodes" not in data:
        raise _EpisodeParseError("missing top-level 'episodes' array")

    raw_episodes = data["episodes"]
    if not isinstance(raw_episodes, list):
        raise _EpisodeParseError("'episodes' must be a list")

    warnings: list[str] = []
    episodes: list[Episode] = []
    now = datetime.now(UTC)

    if len(raw_episodes) > max_episodes:
        warnings.append(f"episode list truncated: {len(raw_episodes)} > cap {max_episodes}")
        raw_episodes = raw_episodes[:max_episodes]

    for idx, item in enumerate(raw_episodes):
        if not isinstance(item, dict):
            warnings.append(f"episode[{idx}] is not an object — skipped")
            continue
        try:
            episode = _coerce_episode(
                item,
                raw_event_index=raw_event_index,
                session_id=session_id,
                extractor_version=extractor_version,
                now=now,
            )
        except _EpisodeParseError as e:
            warnings.append(f"episode[{idx}] dropped: {e}")
            continue
        episodes.append(episode)

    return episodes, warnings


def _coerce_episode(
    item: dict[str, Any],
    *,
    raw_event_index: dict[str, RawEvent],
    session_id: str | None,
    extractor_version: str,
    now: datetime,
) -> Episode:
    summary = _require_str(item, "summary", max_len=400)
    verbatim = _require_str(item, "verbatim_quote", max_len=400)

    quote_event_id = item.get("quote_event_id")
    if not isinstance(quote_event_id, str) or quote_event_id not in raw_event_index:
        raise _EpisodeParseError(f"quote_event_id {quote_event_id!r} not in batch")
    quote_event = raw_event_index[quote_event_id]
    if quote_event.payload.get("speaker") is not None and verbatim not in quote_event.content:
        raise _EpisodeParseError("owner quote does not match the cited message")

    source_refs = item.get("source_refs") or [quote_event_id]
    if not isinstance(source_refs, list):
        raise _EpisodeParseError("source_refs must be a list")
    valid_refs: list[str] = []
    for ref in source_refs:
        if isinstance(ref, str) and ref in raw_event_index:
            valid_refs.append(ref)
    if quote_event_id not in valid_refs:
        valid_refs.append(quote_event_id)

    emotion_raw = item.get("emotion", "neutral")
    emotion: EpisodeEmotion = "neutral"
    if isinstance(emotion_raw, str) and emotion_raw in _VALID_EMOTIONS:
        emotion = emotion_raw  # type: ignore[assignment]

    intensity_raw = item.get("intensity", 1)
    try:
        intensity = int(intensity_raw)
    except (TypeError, ValueError):
        intensity = 1
    intensity = max(1, min(5, intensity))

    people = _coerce_str_list(item.get("people"))
    topics = _coerce_str_list(item.get("topics"))

    occurred_at = as_utc(quote_event.timestamp)
    occurred_raw = item.get("occurred_at")
    if isinstance(occurred_raw, str):
        with contextlib.suppress(ValueError):
            occurred_at = as_utc(datetime.fromisoformat(occurred_raw))

    return Episode(
        id=str(uuid.uuid4()),
        raw_event_ids=valid_refs,
        occurred_at=occurred_at,
        summary=summary,
        verbatim_quote=verbatim,
        quote_event_id=quote_event_id,
        emotion=emotion,
        intensity=intensity,
        people=people,
        topics=topics,
        extractor_version=extractor_version,
        session_id=session_id,
        digest_ids=[],
        created_at=now,
    )


def _require_str(item: dict[str, Any], key: str, *, max_len: int) -> str:
    val = item.get(key)
    if not isinstance(val, str) or not val.strip():
        raise _EpisodeParseError(f"missing or empty {key!r}")
    return val[:max_len]


def _coerce_str_list(val: Any) -> list[str]:
    if not isinstance(val, list):
        return []
    out: list[str] = []
    for x in val:
        if isinstance(x, str) and x.strip():
            out.append(x.strip()[:50])
    return out[:10]


# ---------------------------------------------------------------------------
# Convenience: glue extractor + Memory storage
# ---------------------------------------------------------------------------


def extract_episodes_for_session(
    *,
    memory: object,
    extractor: EpisodeExtractor,
    session_id: str,
    persist: bool = True,
    new_event_ids: set[str] | None = None,
) -> EpisodeExtractionResult:
    """Run the episode extractor against a session's raw events.

    ``new_event_ids`` lets the caller restrict extraction to the events
    captured this turn (incremental mode) — same approach the candidate
    extractor uses via ``Bridge._seen_ids_for``.
    """
    raw_events: list[RawEvent] = memory.list_raw(session_id=session_id, limit=10_000)  # type: ignore[attr-defined]
    if new_event_ids is not None:
        raw_events = [e for e in raw_events if e.id in new_event_ids]
    if not raw_events:
        return EpisodeExtractionResult(episodes=[])

    result = extractor.extract(raw_events, session_id=session_id)

    if persist and result.episodes:
        memory.add_episodes(result.episodes)  # type: ignore[attr-defined]
        logger.info(
            "memory.trigger episodes ns=%s session=%s wrote=%d",
            getattr(memory, "namespace", "?"),
            session_id,
            len(result.episodes),
        )

    return result


__all__ = [
    "DEFAULT_MAX_EPISODES",
    "EpisodeExtractionResult",
    "EpisodeExtractor",
    "extract_episodes_for_session",
]
