"""Explicit history lookup. Results are untrusted quotations, never prompt facts."""

from __future__ import annotations

import math
import re
from collections import defaultdict
from collections.abc import Iterator
from typing import TYPE_CHECKING

from octop_memory.domain.datetime import as_utc
from octop_memory.domain.raw_search import raw_search_text
from octop_memory.domain.retention import eligible_history, withdrawal_target
from octop_memory.pipeline.recall.observations import ScreenQuery, is_observation
from octop_memory.pipeline.recall.parser import parse_query, tokenize_text, topic_terms
from octop_memory.pipeline.recall.relevance import asks_for_multiple
from octop_memory.pipeline.recall.scope import identifiers
from octop_memory.pipeline.recall.suppress import manual_recall_policy
from octop_memory.types import RawEvent

if TYPE_CHECKING:
    from octop_memory.core import Memory

_HISTORY_WORDS = (
    "remind reminder remembering remember recall previous previously prior earlier specific specifically "
    "wondering wanted trying asked ask help mentioned looking going back told said tell conversation "
    "conversations discussion discussions chat chats talked discussed talking know something use using "
    "上次 我们 之前 聊过 告诉 记得 还记 提到"
)
_HISTORY_FILLER = frozenset(_HISTORY_WORDS.split())
_TERM_LIMIT = 14
_HITS_PER_TERM = 32
_EXCERPT_LENGTH = 360
_ASSISTANT_SPEECH = re.compile(
    r"\b(?:you (?:previously |originally |once )?(?:said|suggested|recommended|mentioned|advised|"
    r"listed|shared|provided|explained|told|gave|created|wrote|drafted)|"
    r"did you (?:say|suggest|recommend|mention|advise|list|share|provide|explain|tell|give|create|write|draft)|"
    r"your (?:recommendations?|suggestions?|advice|answer|response))\b"
    r"|你(?:上次|之前|刚才|曾经|当时)?(?:说|建议|提过|推荐|提到|回答|给出|列出|写|起草)",
    re.I,
)
_SHARED_HISTORY = re.compile(
    r"\b(?:our|the) (?:earlier|prior|last|previous) (?:chat|conversation|discussion|exchange)\b"
    r"|\bwe (?:talked|spoke|discussed)\b|我们(?:之前|上次|刚才)(?:讨论|聊|说)|上次对话",
    re.I,
)
_SELF_REPORT = re.compile(
    r"\b(?:did|do|have|was|am|will|would|could) i\b|\bi (?:said|chose|decided|asked|mentioned)\b"
    r"|我(?:上次|之前|当时)?(?:说|决定|选|提|问)",
    re.I,
)
_FIRST_PERSON = re.compile(r"\b(?:i|my|mine|myself)\b|我(?!们)", re.I)


def _speaker_hint(query: str) -> str | None:
    """Distinguish advice from the requester's decision. Never exclude the other speaker."""
    if _ASSISTANT_SPEECH.search(query):
        return "assistant_message"
    # "I am revisiting our previous chat" identifies neither speaker.
    if _SHARED_HISTORY.search(query) and not _SELF_REPORT.search(query):
        return None
    if _FIRST_PERSON.search(query):
        return "user_message"
    return None


def _screen_query(query: str) -> ScreenQuery | None:
    """Past dialogue takes precedence over a screen lookup."""
    plan = ScreenQuery.parse(query)
    if (
        not plan
        or _SHARED_HISTORY.search(query)
        or re.search(
            r"\b(?:did i (?:say|ask|tell)|i (?:said|asked|told))\b|我(?:上次|之前|当时)(?:说|问|提到)", query, re.I
        )
    ):
        return None
    for hint in _ASSISTANT_SPEECH.finditer(query):
        # "Keep your answer brief" is an output request. "What did you
        # recommend?" and "your answer to my question" refer to the speaker.
        if hint[0].lower() in {"your answer", "your response"} and (
            "?" in query[: hint.start()]
            or re.search(r"\b(?:format|keep|give|write|provide)\s+$", query[: hint.start()], re.I)
            or re.match(r"\s+(?:should|must|needs to|has to)\b", query[hint.end() :], re.I)
        ):
            continue
        return None
    return plan


def _excerpt(text: str, key: str) -> str:
    """Show a contiguous excerpt near a discriminating match, preserving the original words."""
    if len(text) <= _EXCERPT_LENGTH:
        return text
    index = text.lower().find(key)
    start = min(max(0, index - 100), len(text) - _EXCERPT_LENGTH)
    return text[start : start + _EXCERPT_LENGTH]


def _term_hits(memory: Memory, terms: list[str], *, depth: int) -> Iterator[tuple[str, list[RawEvent]]]:
    """Use the full index first. Some tokenizers keep a whole Han run as one word.

    On a missing Han term, inspect a bounded recent tail once, using the
    same image-free text projection. The full history is never enumerated.
    """
    recent: list[tuple[RawEvent, str]] | None = None
    for term in terms:
        hits = memory.search_raw(term, limit=depth)
        if not hits and re.search("[㐀-鿿]", term):
            if recent is None:
                recent = [(event, raw_search_text(event.content)) for event in memory.list_raw(limit=128)]
            hits = [event for event, text in recent if term in text][:depth]
        yield term, hits


def search_evidence(
    memory: Memory,
    query: str,
    *,
    scope: frozenset[str],
    limit: int,
    min_coverage: float,
) -> list[tuple[RawEvent, str]]:
    """Rank individual user and assistant turns, with a small same-session vote.

    All counts are local to bounded keyword results. No raw text goes to an
    embedding service. Retrieval strength says nothing about factual validity.
    """
    if withdrawal_target(query):
        return []
    parsed = parse_query(query)
    terms = [t for t in topic_terms(parsed) if 1 < len(t) <= 80 and t not in _HISTORY_FILLER][:_TERM_LIMIT]
    screen = _screen_query(query)
    if screen:
        # Observations may be hundreds of kilobytes. Search the most
        # discriminating field terms first within a smaller read budget.
        terms = list(screen.weights)[:7]
    if not terms or limit <= 0:
        return []

    excluded = set(manual_recall_policy(memory).get("demoted_raw_ids", ()))
    handles = identifiers(query)
    window = parsed.time_window
    events: dict[str, RawEvent] = {}
    ranks: dict[str, dict[str, int]] = defaultdict(dict)
    for term, hits in _term_hits(memory, terms, depth=16 if screen else _HITS_PER_TERM):
        for rank, event in enumerate(hits):
            if event.id in excluded or event.event_type not in {"user_message", "assistant_message"}:
                continue
            if event.thread_id in scope or event.session_id in scope:
                continue
            if window:
                when = as_utc(event.timestamp)
                if (window.start and when < window.start) or (window.end and when >= window.end):
                    continue
            events[event.id] = event
            ranks[event.id][term] = rank
    if not events:
        return []

    clean = eligible_history(memory.backend, list(events.values()))
    words = set(tokenize_text(query)) if min_coverage else set()
    sessions: dict[tuple[str, str], set[str]] = defaultdict(set)
    matches: dict[str, str] = {}
    for event in clean:
        text = raw_search_text(event.content)
        if not text or (screen and not screen.permits(text)):
            continue
        if handles and handles.isdisjoint(identifiers(text)):
            continue
        if words and len(words.intersection(tokenize_text(text))) / len(words) < min_coverage:
            continue
        matches[event.id] = text
        if event.session_id:
            sessions[event.host, event.session_id].update(ranks[event.id])

    if screen and any(is_observation(text) for text in matches.values()):
        return screen.select(events, matches, ranks, limit=limit, length=_EXCERPT_LENGTH)

    weights = {t: 1 + math.log((1 + _HITS_PER_TERM) / (1 + sum(t in ranks[k] for k in matches))) for t in terms}

    speaker = _speaker_hint(query)

    def score(key: str) -> tuple[float, str, str]:
        event = events[key]
        direct = sum(weights[t] * (0.5 + 0.5 * 5 / (5 + rank)) for t, rank in ranks[key].items())
        support = sessions.get((event.host, event.session_id or ""), set())
        total = direct + 0.18 * sum(weights[t] for t in sorted(support))
        if event.event_type == speaker:
            total *= 1.8
        return total, as_utc(event.timestamp).isoformat(), key

    scores = {k: score(k) for k in matches}
    ordered = sorted(matches, key=scores.__getitem__, reverse=True)
    if asks_for_multiple(query):
        # Discount only repeats, preserving each session's best match.
        # Keep follow-ups if they substantially outrank other sessions.
        seen: set[tuple[str, str]] = set()
        for key in ordered:
            event = events[key]
            if event.session_id:
                session = (event.host, event.session_id)
                if session in seen:
                    value, stamp, _ = scores[key]
                    scores[key] = (0.8 * value, stamp, key)
                seen.add(session)
        ordered.sort(key=scores.__getitem__, reverse=True)
    return [(events[k], _excerpt(matches[k], max(ranks[k], key=weights.__getitem__))) for k in ordered[:limit]]
