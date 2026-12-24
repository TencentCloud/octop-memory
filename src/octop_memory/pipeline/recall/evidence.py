"""Explicit history lookup. Results are untrusted quotations, never prompt facts."""

from __future__ import annotations

import math
import re
from collections import defaultdict
from collections.abc import Iterator
from typing import TYPE_CHECKING

from octop_memory.domain.datetime import as_utc
from octop_memory.domain.raw_search import raw_search_text
from octop_memory.domain.retention import OriginReader, extraction_evidence, withdrawal_target
from octop_memory.pipeline.recall.parser import parse_query, tokenize_text, topic_terms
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


def _excerpt(text: str, key: str) -> str:
    """Show a contiguous excerpt near a discriminating match, preserving the original words."""
    if len(text) <= _EXCERPT_LENGTH:
        return text
    index = text.lower().find(key)
    start = min(max(0, index - 100), len(text) - _EXCERPT_LENGTH)
    return text[start : start + _EXCERPT_LENGTH]


def _term_hits(memory: Memory, terms: list[str]) -> Iterator[tuple[str, list[RawEvent]]]:
    """Use the full index first. Some tokenizers keep a whole Han run as one word.

    On a missing Han term, inspect a bounded recent tail once, using the
    same image-free text projection. The full history is never enumerated.
    """
    recent: list[tuple[RawEvent, str]] | None = None
    for term in terms:
        hits = memory.search_raw(term, limit=_HITS_PER_TERM)
        if not hits and re.search("[㐀-鿿]", term):
            if recent is None:
                recent = [(event, raw_search_text(event.content)) for event in memory.list_raw(limit=128)]
            hits = [event for event, text in recent if term in text][:_HITS_PER_TERM]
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
    if not terms:
        return []

    excluded = set(manual_recall_policy(memory).get("demoted_raw_ids", ()))
    handles = identifiers(query)
    window = parsed.time_window
    events: dict[str, RawEvent] = {}
    ranks: dict[str, dict[str, int]] = defaultdict(dict)
    for term, hits in _term_hits(memory, terms):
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

    hidden = set()
    if isinstance(memory.backend, OriginReader):
        hidden = {key for key, origin in memory.backend.recall_origins(list(events)).items() if origin.withdrawn}
    clean = extraction_evidence(list(events.values()), hidden_ids=hidden)
    words = set(tokenize_text(query)) if min_coverage else set()
    sessions: dict[tuple[str, str], set[str]] = defaultdict(set)
    matches: dict[str, str] = {}
    for event in clean:
        text = raw_search_text(event.content)
        if not text or (handles and handles.isdisjoint(identifiers(text))):
            continue
        if words and len(words.intersection(tokenize_text(text))) / len(words) < min_coverage:
            continue
        matches[event.id] = text
        if event.session_id:
            sessions[event.host, event.session_id].update(ranks[event.id])

    weights = {t: 1 + math.log((1 + _HITS_PER_TERM) / (1 + sum(t in ranks[k] for k in matches))) for t in terms}

    def score(key: str) -> tuple[float, str, str]:
        event = events[key]
        direct = sum(weights[t] * (0.5 + 0.5 * 5 / (5 + rank)) for t, rank in ranks[key].items())
        support = sessions.get((event.host, event.session_id or ""), set())
        total = direct + 0.18 * sum(weights[t] for t in sorted(support))
        return total, as_utc(event.timestamp).isoformat(), key

    best = sorted(matches, key=score, reverse=True)[:limit]
    return [(events[k], _excerpt(matches[k], max(ranks[k], key=weights.__getitem__))) for k in best]
