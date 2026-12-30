"""Automatic atom recall and explicit multi-source search.

``recall_for_prompt`` defaults to canonical atoms only, including optional
vector atom hits. Explicit tool search sets ``atom_only=False`` to enable
multi-source routing with raw fallback. The output is a single
``RecallResult`` with each snippet tagged by the layer it came from, so adapters
can render or trace per-layer. A single-source raw FTS recall is still available
via ``sources=("raw",)``.

The legacy ``recall_multi_source`` helper keeps its existing behavior:
1. FTS5 search atoms; collect up to ``limit`` snippets, ranked by
   importance + BM25.
2. If atoms returned fewer than ``limit`` snippets, top up with raw
   events FTS, deduping against any raw event that already underlies
   the atom snippets (i.e. don't show a quote AND its raw twice).

Caller can opt into single-source via ``sources=("raw",)``
or ``sources=("atom",)`` (skip raw fallback). The set is small and
ordered: order in the tuple determines priority.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from typing import Literal

from octop_memory.core import Memory
from octop_memory.domain.disclosure import private_source, public_fact, public_request
from octop_memory.domain.identity import UNASSIGNED_ENTITY_ID
from octop_memory.domain.raw_search import focused_excerpt, raw_search_text
from octop_memory.domain.retention import (
    MANUAL_DOCUMENTS_RECALL_KEY,
    eligible_history,
    eligible_origins,
    is_runtime_error,
    withdrawal_target,
)
from octop_memory.domain.role_versions import ended_roles
from octop_memory.pipeline.page.regenerator import eligible_entity_page
from octop_memory.pipeline.recall.employment import outside_role_window
from octop_memory.pipeline.recall.evidence import PromptEvidencePolicy, render_quote, supplement_prompt
from octop_memory.pipeline.recall.focus import personal_taste
from octop_memory.pipeline.recall.rerank import RerankCandidate, from_raw
from octop_memory.pipeline.recall.schedule import outside_schedule_window
from octop_memory.pipeline.recall.suppress import manual_recall_policy
from octop_memory.pipeline.recall.timeout import Stopwatch
from octop_memory.storage.driver_errors import DRIVER_ERRORS
from octop_memory.types import AtomCard, RawEvent

_log = logging.getLogger(__name__)

RecallLayer = Literal["atom", "raw", "page", "episode"]
"""Which storage layer a snippet came from. Used by adapters / debug trace."""


@dataclass(frozen=True)
class RecallSnippet:
    """One unit of recalled content ready for injection.

    ``layer`` tags which source the snippet came from. It is a strictly
    additive field — callers that don't consume it keep working.
    """

    source_id: str
    timestamp_iso: str
    role_hint: str  # "user" | "assistant" | "tool" | host event_type | "atom"
    text: str
    layer: RecallLayer = "raw"


@dataclass(frozen=True)
class RecallResult:
    """End-to-end recall output.

    ``snippets`` is rank-ordered (most relevant first) up to ``limit``.
    ``rendered`` is a single markdown block ready to inject. Adapters
    that prefer their own formatting can ignore ``rendered`` and use
    ``snippets`` directly.
    """

    snippets: list[RecallSnippet]
    rendered: str


# Soft caps to avoid blowing up the host's prompt budget. M4 introduces
# real token budget allocation; here we just use char count as a proxy.
_DEFAULT_PER_SNIPPET_CHARS = 200
_DEFAULT_TOTAL_CHARS = 1500
_DEFAULT_SOURCES: tuple[Literal["atom", "raw"], ...] = ("atom", "raw")
"""Default recall composition: atom-first, raw fallback.

For raw-only recall explicitly: ``sources=("raw",)``.
"""

QUERY_PREVIEW_LEN = 60
"""Max characters of query text shown in the recall footer annotation."""


def _truncate(s: str, limit: int) -> str:
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)].rstrip() + "…"


def _role_for_raw(event: RawEvent) -> str:
    role = event.payload.get("role")
    if isinstance(role, str) and role:
        return role
    return event.event_type


def _role_for_atom(atom: AtomCard) -> str:
    """Atoms don't have a role per se; surface the importance level instead.

    Adapters can map ``"atom:high"`` → bold, etc. We keep the prefix so
    a renderer that strips role can still tell layer apart.
    """
    return f"atom:{atom.importance}"


def _atom_to_snippet(atom: AtomCard, *, per_snippet_chars: int) -> RecallSnippet:
    # Prefer assertion (which == verbatim_quote for high importance).
    text = _truncate(atom.assertion.strip(), per_snippet_chars)
    return RecallSnippet(
        source_id=atom.id,
        timestamp_iso=atom.occurred_at.isoformat(),
        role_hint=_role_for_atom(atom),
        text=text,
        layer="atom",
    )


def _raw_to_snippet(event: RawEvent, *, per_snippet_chars: int, terms: Sequence[str] = ()) -> RecallSnippet:
    text = raw_search_text(event.content)
    excerpt = _truncate(text, per_snippet_chars)
    if terms and len(text) > per_snippet_chars > 2:
        # Keep the original prefix when it is already the best match. Mark
        # omitted context on either side of an interior match within the cap.
        part = focused_excerpt(text, terms, per_snippet_chars - 2)
        if not text.startswith(part):
            excerpt = "…" + part + ("" if text.endswith(part) else "…")
    return RecallSnippet(
        source_id=event.id,
        timestamp_iso=event.timestamp.isoformat(),
        role_hint=_role_for_raw(event),
        text=excerpt,
        layer="raw",
    )


def recall_multi_source(
    memory: Memory,
    query: str,
    *,
    limit: int = 5,
    sources: Sequence[Literal["atom", "raw"]] = _DEFAULT_SOURCES,
    per_snippet_chars: int = _DEFAULT_PER_SNIPPET_CHARS,
    total_chars: int = _DEFAULT_TOTAL_CHARS,
) -> RecallResult:
    """Run multi-source FTS recall and return text ready for prompt injection.

    Args:
        memory: backing :class:`Memory` instance.
        query: user prompt or extracted query phrase. Empty input
            short-circuits to an empty result.
        limit: hard cap on total snippets across all sources.
        sources: source layers to consult, in priority order. The
            default ``("atom", "raw")`` returns atoms first and tops
            up with raw events. ``("raw",)`` consults raw only.
            ``("atom",)`` skips raw fallback entirely.
        per_snippet_chars / total_chars: budget caps. ``per_snippet_chars``
            truncates each unit; ``total_chars`` stops the loop once the
            sum of accepted snippet bodies would exceed it. Both are simple
            char-count caps (a token-budget allocator may replace them).

    Returns an empty result (``snippets=[]``, ``rendered=""``) when
    nothing matches — adapters MUST handle empty by injecting nothing,
    NOT by injecting a placeholder.
    """
    if not query.strip() or withdrawal_target(query):
        return RecallResult(snippets=[], rendered="")
    if not sources:
        return RecallResult(snippets=[], rendered="")

    snippets: list[RecallSnippet] = []
    consumed = 0
    # Track raw event ids already represented by an accepted atom so we
    # don't double-count when raw fallback runs next.
    raw_ids_in_atoms: set[str] = set(manual_recall_policy(memory).get("demoted_raw_ids", []))

    # Tokenize the query once so per-source FTS can do OR-match instead
    # of phrase-match (FTS5 phrase mode misses any natural-language
    # query, so the M2 baseline was effectively useless on real queries
    # — we share the tokenizer with the M4 parser for consistency).
    from octop_memory.pipeline.recall.parser import parse_query

    parsed_for_baseline = parse_query(query)
    or_tokens = parsed_for_baseline.raw_tokens or (query,)

    for source in sources:
        if len(snippets) >= limit:
            break

        if source == "atom":
            atoms = _multi_token_atoms(memory, or_tokens, limit=limit)
            allowed = eligible_origins(memory.backend, atoms)
            for a in atoms:
                if a.id not in allowed:
                    continue
                if len(snippets) >= limit:
                    break
                snippet = _atom_to_snippet(a, per_snippet_chars=per_snippet_chars)
                if consumed + len(snippet.text) > total_chars:
                    break
                consumed += len(snippet.text)
                snippets.append(snippet)
                # Atom backs one raw event (quote_event_id). Suppress
                # that exact event in the raw fallback so we don't echo.
                raw_ids_in_atoms.add(a.quote_event_id)
                raw_ids_in_atoms.update(a.raw_event_ids)
            continue

        if source == "raw":
            # Pull a few extra so we have headroom after dedup.
            wanted = max(0, limit - len(snippets))
            if wanted == 0:
                continue
            events = _multi_token_raw(memory, or_tokens, limit=wanted * 2)
            for e in eligible_history(memory.backend, events):
                if is_runtime_error(e) or e.payload.get("manual_document_evidence"):
                    continue
                if len(snippets) >= limit:
                    break
                if e.id in raw_ids_in_atoms:
                    continue  # already covered by an accepted atom
                snippet = _raw_to_snippet(e, per_snippet_chars=per_snippet_chars, terms=or_tokens)
                if not snippet.text:
                    continue
                if consumed + len(snippet.text) > total_chars:
                    break
                consumed += len(snippet.text)
                snippets.append(snippet)
            continue

        # Unknown source string — be loud rather than silent.
        raise ValueError(f"recall_multi_source: unknown source layer {source!r}")

    if not snippets:
        return RecallResult(snippets=[], rendered="")

    return RecallResult(snippets=snippets, rendered=_render(snippets, query))


def _render(
    snippets: list[RecallSnippet], query: str, *, topics: dict[str, str] | None = None, quote_raw: bool = False
) -> str:
    """Render snippets as a markdown block. Stable, ASCII-friendly.

    Each snippet line is prefixed by its layer in brackets so a quick
    glance at the prompt tells you which side the recall came from.
    """
    lines: list[str] = [
        "[memory] Earlier in this workspace, related to your question:",
    ]
    for s in snippets:
        prefix = topics.get(s.source_id, "") if topics else ""
        text = render_quote(s.text) if quote_raw and s.layer == "raw" else s.text
        lines.append(f"- [{s.layer}] ({s.role_hint} @ {s.timestamp_iso}) {prefix}{text}")
    footer = "[/memory] (recalled by FTS query: "
    preview = query[:QUERY_PREVIEW_LEN] + "…" if len(query) > QUERY_PREVIEW_LEN else query
    lines.append(footer + preview + ")")
    return "\n".join(lines)


def _multi_token_atoms(memory: Memory, tokens: tuple[str, ...] | Sequence[str], *, limit: int) -> list[AtomCard]:
    """Run :meth:`Memory.search_atoms` per token; merge + dedup atom by id.

    Order preserved: first-seen wins. Lower-ranked tokens still bring in
    their hits but rank below earlier-token hits.
    """
    seen: dict[str, AtomCard] = {}
    for token in tokens:
        if not token.strip():
            continue
        try:
            for atom in memory.search_atoms(token, limit=limit * 2):
                if atom.id not in seen:
                    seen[atom.id] = atom
                if len(seen) >= limit:
                    return list(seen.values())[:limit]
        except DRIVER_ERRORS:
            _log.warning(
                "recall multi-token atom search failed for token %r",
                token,
                exc_info=True,
            )
            continue
    return list(seen.values())[:limit]


def _multi_token_raw(memory: Memory, tokens: tuple[str, ...] | Sequence[str], *, limit: int) -> list[RawEvent]:
    """Same as :func:`_multi_token_atoms` for raw events."""
    seen: dict[str, RawEvent] = {}
    for token in tokens:
        if not token.strip():
            continue
        try:
            for event in memory.search_raw(token, limit=limit * 2):
                if event.id not in seen:
                    seen[event.id] = event
                if len(seen) >= limit:
                    return list(seen.values())[:limit]
        except DRIVER_ERRORS:
            _log.warning(
                "recall multi-token raw search failed for token %r",
                token,
                exc_info=True,
            )
            continue
    return list(seen.values())[:limit]


__all__ = [
    "DEFAULT_RECALL_LIMIT",
    "RecallLayer",
    "RecallResult",
    "RecallSnippet",
    "recall_for_prompt",
    "recall_multi_source",
]


DEFAULT_RECALL_LIMIT = 5
"""Default snippet count for the ``recall_for_prompt`` entry point —
exposed as a constant so dogfood scripts can reference it."""


# ---------------------------------------------------------------------------
# recall_for_prompt — full recall pipeline (router + multi-source + rerank +
#   diversify + suppress + budget + thread-state side-effects + cache + timeout)
# ---------------------------------------------------------------------------


RawPolicy = Literal["fallback", "never", "always", "adaptive"]
"""How raw transcript participates in ``recall_for_prompt``.

Only applies when ``atom_only=False``. ``fallback`` (default): keep raw only when no durable
(atom / page / episode) candidate exists. ``never`` drops raw always.
``always`` keeps raw mixed in — used by ``memory_search`` when the
runtime config asks for it. The eval baseline ``recall_multi_source``
does not use this flag and still tops up to ``limit``.
"""

_DURABLE_LAYERS = frozenset({"atom", "page_headline", "episode"})


def recall_for_prompt(
    memory: Memory,
    query: str,
    *,
    thread_id: str | None = None,
    session_id: str | None = None,
    limit: int = DEFAULT_RECALL_LIMIT,
    weights: tuple[float, float, float, float, float] | None = None,
    per_entity_cap: int = 3,
    suppress_threshold: float = 0.85,
    min_token_coverage: float = 0.0,
    total_budget_tokens: int = 1500,
    total_budget_ms: int = 200,
    stage_timings_ms: dict[str, float] | None = None,
    cache: object | None = None,
    now: datetime | None = None,
    context_entity_ids: tuple[str, ...] = (),
    raw_policy: str = "fallback",
    atom_only: bool = True,
    manual_context: dict[str, str] | None = None,
) -> RecallResult:
    """Recall canonical atoms for automatic prompt injection.

    ``atom_only=True`` restricts gathering to atoms (including optional
    vector atom hits). No raw, page, or episode fallback runs when there
    are no matching atoms. Explicit search callers use ``atom_only=False``
    to retain multi-source routing and the supplied ``raw_policy``.

    Stages:

    1. cache lookup (if ``cache`` provided and ``thread_id`` set)
    2. parse query → entity / time / co-reference hints
    3. route → pick sources, resolve co-reference from active stack
    4. push query mentions to active stack (D41a-C)
    5. gather candidates from each source under per-source timeouts.
       Apply the optional coverage floor before deduplication and fallback.
    5b. apply ``raw_policy`` and drop raw from the current session
        (event ``session_id`` / ``thread_id`` intersecting the current
        session scope) so auto-inject does not echo this conversation
    6. rerank with 5-factor scoring (D38-A)
    7. diversify: ≤ ``per_entity_cap`` per entity
    8. suppress near-duplicates via Jaccard (D44-A rule path)
    9. budget enforcement: token-count via static char proxy (D45-A)
    10. push recall hits to active stack (D41a-A)
    11. render markdown block + cache the result

    Returns a :class:`RecallResult` whose ``snippets`` list is bounded
    by ``limit`` AND the token budget. Empty query → empty result, no
    side effects, no cache pollution.
    """
    result, _ = recall_with_status(
        memory,
        query,
        thread_id=thread_id,
        session_id=session_id,
        limit=limit,
        weights=weights,
        per_entity_cap=per_entity_cap,
        suppress_threshold=suppress_threshold,
        min_token_coverage=min_token_coverage,
        total_budget_tokens=total_budget_tokens,
        total_budget_ms=total_budget_ms,
        stage_timings_ms=stage_timings_ms,
        cache=cache,
        now=now,
        context_entity_ids=context_entity_ids,
        raw_policy=raw_policy,
        atom_only=atom_only,
        manual_context=manual_context,
    )
    return result


def recall_with_status(
    memory: Memory,
    query: str,
    *,
    thread_id: str | None,
    limit: int,
    raw_policy: str,
    atom_only: bool,
    total_budget_ms: int,
    min_token_coverage: float,
    stage_timings_ms: dict[str, float] | None = None,
    session_id: str | None = None,
    weights: tuple[float, float, float, float, float] | None = None,
    per_entity_cap: int = 3,
    suppress_threshold: float = 0.85,
    total_budget_tokens: int = 1500,
    cache: object | None = None,
    now: datetime | None = None,
    context_entity_ids: tuple[str, ...] = (),
    manual_context: dict[str, str] | None = None,
    prompt_evidence: PromptEvidencePolicy | None = None,
    active_search: bool = False,
) -> tuple[RecallResult, bool]:
    """Return the current call's result and whether any source ran out of time."""
    if stage_timings_ms is not None:
        stage_timings_ms.clear()
    sw = Stopwatch(total_budget_ms=total_budget_ms, splits=stage_timings_ms if stage_timings_ms is not None else {})
    if not query or not query.strip() or limit <= 0 or withdrawal_target(query):
        return RecallResult(snippets=[], rendered=""), False

    try:
        result = _recall_for_prompt_impl(
            memory,
            query,
            thread_id=thread_id,
            session_id=session_id,
            limit=limit,
            weights=weights,
            per_entity_cap=per_entity_cap,
            suppress_threshold=suppress_threshold,
            min_token_coverage=min_token_coverage,
            total_budget_tokens=total_budget_tokens,
            sw=sw,
            cache=cache,
            now=now,
            context_entity_ids=context_entity_ids,
            raw_policy=raw_policy,
            atom_only=atom_only,
            manual_context=manual_context,
            prompt_evidence=prompt_evidence,
            active_search=active_search,
        )
    except DRIVER_ERRORS:
        _log.warning("recall_for_prompt failed; degrading to empty recall", exc_info=True)
        result = RecallResult(snippets=[], rendered="")
    return result, sw.incomplete


def _recall_for_prompt_impl(
    memory: Memory,
    query: str,
    *,
    thread_id: str | None,
    session_id: str | None,
    limit: int,
    weights: tuple[float, float, float, float, float] | None,
    per_entity_cap: int,
    suppress_threshold: float,
    min_token_coverage: float,
    total_budget_tokens: int,
    sw: Stopwatch,
    cache: object | None,
    now: datetime | None,
    context_entity_ids: tuple[str, ...],
    raw_policy: str,
    atom_only: bool,
    manual_context: dict[str, str] | None,
    prompt_evidence: PromptEvidencePolicy | None,
    active_search: bool,
) -> RecallResult:
    from datetime import UTC

    from octop_memory.domain.datetime import as_utc
    from octop_memory.pipeline.recall.budget import (
        DEFAULT_TOTAL_TOKENS,
        make_budget_state,
    )
    from octop_memory.pipeline.recall.cache import RecallCache
    from octop_memory.pipeline.recall.diversify import select_for_prompt
    from octop_memory.pipeline.recall.fields import dates_instead_of_count
    from octop_memory.pipeline.recall.multi_source import checked_origins, gather_candidates, scoped_origins
    from octop_memory.pipeline.recall.parser import focused_topic, local_only, needs_subject, parse_query, topic_terms
    from octop_memory.pipeline.recall.relevance import (
        TOPICAL_WEIGHTS,
        apply_relevance,
        asks_for_multiple,
    )
    from octop_memory.pipeline.recall.rerank import DEFAULT_WEIGHTS, refine_atoms, rerank
    from octop_memory.pipeline.recall.router import route
    from octop_memory.pipeline.recall.scope import PromptScope, competing_target
    from octop_memory.pipeline.recall.thread_state import (
        push_query_mentions,
        push_recall_hits,
        top_active_entity,
    )
    from octop_memory.pipeline.recall.timeout import DEFAULT_ATOM_BUDGET_MS, TimeoutExceededError, with_deadline

    clock = now or datetime.now(UTC)
    pin = as_utc(clock)
    parsed = parse_query(query, now=clock)
    if atom_only and local_only(parsed.text):
        return RecallResult(snippets=[], rendered="")
    # Re-resolve before accepting a cache hit. A newly ambiguous name
    # or a different thread focus must invalidate the previous result.
    resolve = partial(
        route,
        memory,
        parsed,
        thread_id=thread_id,
        context_entity_ids=context_entity_ids,
        atom_only=atom_only,
        state_clock=clock,
    )
    decision = resolve()
    external = atom_only and public_request(parsed.text)

    def applicable(atom: AtomCard, inactive: set[str]) -> bool:
        if decision.personal_preference and not personal_taste(atom.assertion):
            return False
        # The dedicated lookup already resolved the requested local instant.
        if decision.role_lookup or decision.schedule_lookup:
            return True
        return not (
            outside_schedule_window(atom, query, clock)
            or outside_role_window(atom, query, clock)
            or atom.id in inactive
        )

    # A quotation has no verified owner. It cannot disambiguate names or
    # pronouns or fill in a missing project. Tool search is a separate path.
    if (
        not atom_only
        or external
        or raw_policy not in ("fallback", "always")
        or decision.unresolved_subject
        or decision.contextual
        or decision.coref_resolved_entity_id
        or decision.ambiguous_names
    ):
        prompt_evidence = None

    if decision.unresolved_subject and thread_id:
        memory._clear_active_entities(thread_id)
    elif (
        atom_only
        and not thread_id
        and not decision.resolved_entity_ids
        and not decision.topic_ids
        and needs_subject(parsed.text)
    ):
        return RecallResult(snippets=[], rendered="")

    # Record the explicit turn before any model wait. A late completion
    # must not restore a subject cleared by a more recent project switch.
    if thread_id is not None and decision.labels:
        push_query_mentions(memory, thread_id, entity_ids=decision.resolved_entity_ids or decision.topic_ids, when=pin)

    parsed = replace(
        parsed,
        topic=focused_topic(query, decision.topic) if atom_only else decision.topic,
    )

    # 1. Cache lookup --------------------------------------------------
    # Comparisons embed owner labels in the rendered text. A merge can
    # change the correct label without changing either the route or fact.
    from octop_memory.pipeline.recall.adaptive import allocate, intent_for, visible_episode

    intent = intent_for(parsed) if raw_policy == "adaptive" and not atom_only else None
    typed_cache = (
        cache
        if isinstance(cache, RecallCache)
        and intent is None
        and prompt_evidence is None
        and memory.vector_index is None
        and not decision.topic_ids
        and len(decision.resolved_entity_ids) <= 1
        and decision.role_lookup is None
        and decision.schedule_lookup is None
        and decision.direct_save_at is None
        and not (parsed.time_window and parsed.time_window.label == "as_of_day")
        and not external
        else None
    )
    manual_policy = memory.get_meta(MANUAL_DOCUMENTS_RECALL_KEY)
    floor = min_token_coverage if min_token_coverage > 0 else 0.0
    cache_thread = thread_id
    if typed_cache is not None and thread_id is not None:
        cache_revision = json.dumps(
            {
                "atom_only": atom_only,
                "store": (memory.namespace, id(memory)),
                "route": (
                    decision.sources,
                    decision.resolved_entity_ids,
                    decision.topic,
                    decision.contextual,
                    decision.ambiguous_names,
                ),
                "tuning": (
                    weights,
                    per_entity_cap,
                    suppress_threshold,
                    total_budget_tokens,
                    sw.total_budget_ms,
                ),
                "clock": pin.isoformat() if now is not None else None,
                "window": str(parsed.time_window),
                "raw_policy": raw_policy,
                "min_token_coverage": floor,
                "limit": limit,
                "session_id": session_id or thread_id,
                "manual_policy": manual_policy,
                "manual_context": manual_context,
            },
            sort_keys=True,
        )
        suffix = hashlib.sha256(cache_revision.encode()).hexdigest()
        cache_thread = f"{thread_id}:recall:{suffix}"
    if typed_cache is not None and cache_thread is not None:
        hit = typed_cache.get(thread_id=cache_thread, query=query)
        if hit is not None and not atom_only and all(s.layer == "raw" for s in hit.snippets):
            # A direct caller may opt into caching a complete historical search.
            # Runtime tools bypass this cache. Never serve a removed quotation.
            keys = _session_scope_keys(thread_id=thread_id, session_id=session_id)
            archived = memory.get_raw_events_by_ids([s.source_id for s in hit.snippets])
            records = {e.id: e for e in eligible_history(memory.backend, archived)}
            if all(
                (event := records.get(s.source_id)) is not None
                and not is_runtime_error(event)
                and not event.payload.get("manual_document_evidence")
                and not keys.intersection((event.session_id, event.thread_id))
                and event.timestamp.isoformat() == s.timestamp_iso
                and _role_for_layer(raw := from_raw(event)) == s.role_hint
                and s.text.strip("…") in raw.text
                for s in hit.snippets
            ):
                return hit
        elif hit is not None and all(s.layer == "atom" for s in hit.snippets):
            live = memory.live_atoms_by_id([s.source_id for s in hit.snippets])
            inactive = ended_roles(memory, live.values(), clock.date()) if atom_only else set()
            eligible = scoped_origins(
                memory,
                list(live.values()),
                parsed,
                decision.resolved_entity_ids,
                decision.labels if decision.contextual else None,
            )
            if all(
                s.source_id in eligible
                and live[s.source_id].assertion.strip() == s.text
                and (not atom_only or applicable(live[s.source_id], inactive))
                and (not decision.resolved_entity_ids or live[s.source_id].entity_id in decision.resolved_entity_ids)
                for s in hit.snippets
            ):
                return hit

    sources = tuple(
        s
        for s in decision.sources
        if (not atom_only or s in {"atom", "vector"}) and (s != "raw" or raw_policy != "never")
    )

    # A diary search must never widen a resolved-owner-only or restricted route.
    if intent and intent.episodes and "raw" in sources and not decision.contextual:
        sources = tuple(x for s in sources for x in (("episode", "raw") if s == "raw" else (s,)))
    if not sources:
        return RecallResult(snippets=[], rendered="")

    # 5. Gather --------------------------------------------------------
    # Pull a wider candidate pool than the final limit so rerank /
    # diversify / suppress have headroom. 4x is generous but cheap
    # (single SQLite call returns rows in ms).
    scope = (
        PromptScope.parse(
            query,
            decision.topic if decision.topic is not None else query,
            resolved_labels=decision.labels,
            get_entity=memory.get_entity,
        )
        if atom_only
        else None
    )
    manual_evidence: set[str] = set()
    gather = partial(
        gather_candidates,
        memory,
        parsed,
        per_source_limit=max(limit * (12 if intent else 4), 10),
        intent=intent,
        sw=sw,
        entity_anchor_ids=decision.resolved_entity_ids,
        topic_ids=decision.topic_ids,
        resolved_labels=decision.labels if decision.contextual else None,
        ambiguous_names=decision.ambiguous_names,
        role_lookup=decision.role_lookup,
        schedule_lookup=decision.schedule_lookup,
        direct_save_at=decision.direct_save_at,
        report_clock=clock if atom_only and weights is None and parsed.time_window and not floor else None,
        prompt_scope=scope,
        raw_scope=_session_scope_keys(thread_id=thread_id, session_id=session_id),
        manual_context=manual_context,
        manual_evidence=manual_evidence,
        min_token_coverage=floor,
    )

    def collect(enabled: tuple[str, ...]) -> list[RerankCandidate]:
        candidates = gather(sources=enabled)
        if decision.contextual:
            # Do not re-introduce a namesake through cross-owner lexical hits.
            candidates = [
                c
                for c in candidates
                if c.entity_id in decision.resolved_entity_ids
                or (decision.project_owner_id and c.entity_id == decision.project_owner_id)
                or (decision.direct_save_at and c.entity_id == UNASSIGNED_ENTITY_ID and c.lexical_rank is not None)
            ]
        if external:
            # A rewrite or a short quote may omit "keep this confidential".
            # Inspect original instructions locally before optional reranking.
            candidates = _public_candidates(memory, candidates, parsed.text)
        if atom_only:
            atoms = [c.raw_payload for c in candidates if isinstance(c.raw_payload, AtomCard)]
            inactive = ended_roles(memory, atoms, clock.date()) if not decision.role_lookup else set()
            candidates = [
                c for c in candidates if isinstance(c.raw_payload, AtomCard) and applicable(c.raw_payload, inactive)
            ]
        return candidates

    managed = memory.managed_embedding
    if (
        atom_only
        and not active_search
        and "vector" in sources
        and "atom" in sources
        and managed is not None
        and managed.prompt_fallback_only
    ):
        # A timeout is not a lexical miss. Both passes share the original
        # deadline, eligibility checks, and prompt budget.
        candidates = collect(("atom",))
        if candidates:
            sw.split("vector_lexical")
        elif not sw.incomplete and not sw.expired:
            candidates = collect(sources)
    else:
        candidates = collect(sources)
    if not atom_only:
        # A suppressed manual fact may have arrived after raw search.
        # Visible Atom/Raw duplicates are handled later at selection time.
        events = [c.raw_payload for c in candidates if isinstance(c.raw_payload, RawEvent)]
        visible = {e.id for e in eligible_history(memory.backend, events)}
        visible.difference_update(manual_evidence)
        if visible:
            visible.difference_update(manual_recall_policy(memory).get("demoted_raw_ids", ()))
        if intent and intent.episodes:
            from octop_memory.types import Episode

            excluded = _session_scope_keys(thread_id=thread_id, session_id=session_id)
            candidates = [
                c
                for c in candidates
                if c.layer != "episode"
                or (isinstance(c.raw_payload, Episode) and visible_episode(memory, c.raw_payload, excluded))
            ]
        # A review can also retire a page's supporting facts during inference.
        candidates = [
            c
            for c in candidates
            if (c.layer != "raw" or c.source_id in visible)
            and (
                c.layer != "page_headline"
                or (c.entity_id and eligible_entity_page(memory, c.entity_id) == c.raw_payload)
            )
        ]
    candidates = _filter_prompt_raw(
        candidates,
        thread_id=thread_id,
        session_id=session_id,
        raw_policy="always" if intent else raw_policy,
    )
    # 6. Rerank --------------------------------------------------------
    use_weights = weights or DEFAULT_WEIGHTS
    terms = topic_terms(parsed) if atom_only and weights is None else ()
    if terms:
        apply_relevance(candidates, terms, parsed.text, now=clock)
        use_weights = TOPICAL_WEIGHTS
    elif not atom_only and weights is None:
        # Tool search mixes layers scored by 1/(1+rank). Use the same
        # scale for semantic hits. Agreement earns one bounded vote.
        for c in candidates:
            if c.vector_rank is not None:
                lexical = 0.0 if c.lexical_rank is None else 1 / (1 + c.lexical_rank)
                c.retrieval_score = lexical + (1 - lexical) / (1 + c.vector_rank)
    hybrid = atom_only and weights is None and any(c.vector_rank is not None for c in candidates)
    origins = {}
    if atom_only and weights is None and asks_for_multiple(parsed.text):
        origins = {c.source_id: c.origin_session for c in candidates if c.origin_session}
    ranked = rerank(candidates, weights=use_weights, now=pin)
    prior_ids: frozenset[str] = frozenset()
    if (
        hybrid
        and scope is not None
        and not scope.handles
        and len(ranked) > 1
        and memory.managed_embedding is not None
        and (model := memory.managed_embedding.reranker) is not None
    ):
        previous = ranked
        ranked = refine_atoms(previous, parsed.text, model, sw)
        # A slow local model opens another window for retirement, replacement
        # or withdrawal, even if it times out. Never display a stale result.
        allowed = checked_origins(
            memory,
            candidates,
            parsed=parsed,
            anchor_ids=decision.resolved_entity_ids,
            resolved_labels=decision.labels if decision.contextual else None,
        )
        if ranked is not previous:
            earlier = [hit.candidate.source_id for hit in previous if hit.candidate.source_id in allowed]
            prior_ids = frozenset(earlier[:per_entity_cap])
        ranked = [hit for hit in ranked if hit.candidate.source_id in allowed]

    # 7-9. Diversity, suppression and token budget share one accepted set.
    labels = {
        eid: f'[topic="{name}"] '
        for eid, name in decision.labels.items()
        if atom_only and len(decision.labels) > 1 and re.fullmatch(r"[\w. -]{1,64}", name)
    }
    budget = make_budget_state(total_tokens=total_budget_tokens or DEFAULT_TOTAL_TOKENS)
    selected = (
        allocate(ranked, intent, limit=limit, budget=budget, entity_cap=per_entity_cap, threshold=suppress_threshold)
        if intent
        else select_for_prompt(
            ranked,
            cap=per_entity_cap,
            limit=limit,
            threshold=suppress_threshold,
            budget=budget,
            origins=origins,
            labels=labels,
            prefer_independent=hybrid,
            named_owners=decision.resolved_entity_ids,
            prior_ids=prior_ids,
        )
    )
    if (
        terms
        and not floor
        and not hybrid
        and not external
        and scope is not None
        and not decision.resolved_entity_ids
        and not decision.topic_ids
        and not decision.ambiguous_names
        and not decision.contextual
        and not decision.unresolved_subject
        and 2 < len(selected) < len(ranked)
        and not sw.incomplete
        and not sw.expired
    ):
        from octop_memory.pipeline.recall.coverage import complete_coverage

        complete_coverage(
            memory,
            selected,
            ranked=ranked,
            parsed=parsed,
            terms=terms,
            scope=scope,
            participants=context_entity_ids,
            sw=sw,
            budget=budget,
            threshold=suppress_threshold,
            now=pin,
        )
    if (
        scope is not None
        and weights is None
        and not floor
        and not external
        and len(decision.resolved_entity_ids) == 1
        and decision.labels
        and not decision.contextual
        and not sw.incomplete
        and not sw.expired
    ):
        from octop_memory.pipeline.recall.continuation import complete_relation

        complete_relation(
            memory,
            selected,
            parsed=parsed,
            anchor=decision.resolved_entity_ids[0],
            participants=context_entity_ids,
            scope=scope,
            sw=sw,
            budget=budget,
            cap=per_entity_cap,
            limit=limit,
            threshold=suppress_threshold,
            now=pin,
            manual_context=manual_context,
        )

    # An abandoned vector reader may still hold the SQL lock. An empty
    # response needs no more reads unless it set a future pronoun target.
    pending_mention = bool(thread_id and decision.labels)
    if not selected and sw.incomplete and not pending_mention:
        return RecallResult(snippets=[], rendered="")

    # A detail lookup can outlive the name resolution used for the bridge.
    recheck_route = "vector" in sources or "continuation" in sw.splits or "coverage" in sw.splits
    if "continuation_timeout" in sw.splits or "coverage_timeout" in sw.splits:
        original = [s.candidate for s in selected]
        try:
            current, allowed = with_deadline(
                lambda: (resolve(), checked_origins(memory, original)),
                stage="continuation",
                budget_ms=min(15, sw.remaining_ms),
            )
        except TimeoutExceededError:
            if not pending_mention:
                return RecallResult(snippets=[], rendered="")
            # A failed recheck must not authorize a later pronoun. The
            # pinned-turn comparison below protects more recent mentions.
            current, allowed = None, {}
        selected = [s for s in selected if s.candidate.source_id in allowed]
    else:
        current = resolve() if recheck_route else decision
    if current != decision:
        # An ambiguous name invalidates this turn and any older pronoun
        # target. Leave a different turn's focus alone.
        if thread_id and decision.labels:
            with memory.backend.transaction():
                head = top_active_entity(memory, thread_id)
                if (
                    head
                    and head.last_seen_at == pin
                    and head.entity_id in decision.labels
                    and head.source == "query_mention"
                ):
                    memory._clear_active_entities(thread_id)
        return RecallResult(snippets=[], rendered="")

    # A high relative score cannot turn a different named target or a
    # calendar date into the requested fact. Leave tools and explicit
    # overrides alone. A timeout is not evidence of a mismatch.
    if (
        hybrid
        and selected
        and scope is not None
        and not scope.handles
        and not scope.products
        and not floor
        and not sw.incomplete
    ):
        visible_texts = [s.candidate.text for s in selected]
        if dates_instead_of_count(query, visible_texts) or (
            not decision.labels and not decision.resolved_entity_ids and competing_target(query, visible_texts)
        ):
            return RecallResult(snippets=[], rendered="")

    # Only supplement the final, revalidated Atom selection.
    if prompt_evidence is not None and scope is not None:
        supplement_prompt(
            memory,
            selected,
            policy=prompt_evidence,
            parsed=parsed,
            now=clock,
            scope=_session_scope_keys(thread_id=thread_id, session_id=session_id),
            prompt_scope=scope,
            names=set(decision.labels.values()),
            manual_context=manual_context,
            excluded=manual_evidence,
            min_coverage=floor,
            threshold=suppress_threshold,
            limit=limit,
            budget=budget,
            sw=sw,
        )
        # The history worker can outlive a retirement or withdrawal. Recheck
        # each Atom by its own ID, including any linked contact's answer.
        if any(stage.startswith("evidence") for stage in sw.splits):
            originals = [s.candidate for s in selected if s.candidate.layer == "atom"]
            if originals:
                try:
                    eligible_ids = with_deadline(
                        lambda: checked_origins(memory, originals),
                        stage="evidence_recheck",
                        budget_ms=min(DEFAULT_ATOM_BUDGET_MS, sw.remaining_ms),
                    )
                except TimeoutExceededError:
                    sw.split("evidence_recheck_timeout")
                    eligible_ids = {}
                selected = [s for s in selected if s.candidate.layer != "atom" or s.candidate.source_id in eligible_ids]

    accepted: list[RecallSnippet] = []
    topics: dict[str, str] = {}
    hit_entity_ids: list[str] = []
    inactive = set()
    if atom_only and not decision.role_lookup:
        final_atoms = (s.candidate.raw_payload for s in selected)
        inactive = ended_roles(memory, (a for a in final_atoms if isinstance(a, AtomCard)), clock.date())
    for ranked_snippet in selected:
        c = ranked_snippet.candidate
        text = c.text.strip()
        if atom_only and isinstance(c.raw_payload, AtomCard) and not applicable(c.raw_payload, inactive):
            continue
        if external and not public_fact(text, query=parsed.text):
            continue
        layer: RecallLayer = "page" if c.layer == "page_headline" else c.layer
        accepted.append(
            RecallSnippet(
                source_id=c.entity_id if layer == "page" and c.entity_id else c.source_id,
                timestamp_iso=c.occurred_at.isoformat(),
                role_hint=_role_for_layer(c),
                text=text,
                layer=layer,
            )
        )
        if layer == "atom" and (key := c.scope_key) in labels:
            topics[c.source_id] = labels[key]
        if (
            c.entity_id
            and c.entity_id != UNASSIGNED_ENTITY_ID
            and not decision.resolved_entity_ids
            and not decision.topic_ids
        ):
            hit_entity_ids.append(c.entity_id)

    # 10. Push recall hits --------------------------------------------
    # Keep the stronger explicit mention across successful retrieval and
    # chained follow-ups. A topical hit alone must never become a mention.
    if thread_id is not None and hit_entity_ids and not decision.unresolved_subject:
        # An older topical result must not demote a newer explicit mention
        # of the same person and break the next pronoun follow-up.
        with memory.backend.transaction():
            head = top_active_entity(memory, thread_id)
            if head is None or as_utc(head.last_seen_at) < pin:
                push_recall_hits(memory, thread_id, entity_ids=hit_entity_ids, when=pin)

    # 11. Render + cache ----------------------------------------------
    if not accepted:
        return RecallResult(snippets=[], rendered="")

    result = RecallResult(
        snippets=accepted, rendered=_render(accepted, query, topics=topics, quote_raw=prompt_evidence is not None)
    )
    if typed_cache is not None and cache_thread is not None and not sw.incomplete:
        typed_cache.set(thread_id=cache_thread, query=query, value=result)
    return result


def _role_for_layer(candidate: RerankCandidate) -> str:
    """Use the recorded event type, never role labels in raw content or payloads."""
    if candidate.layer == "page_headline":
        return "page"
    if candidate.layer == "episode":
        return "episode"
    if candidate.layer == "atom":
        return f"atom:{candidate.importance}"
    event = candidate.raw_payload
    if candidate.layer == "raw" and isinstance(event, RawEvent):
        return {
            "user_message": "user",
            "assistant_message": "assistant",
            "tool_call": "tool",
            "tool_result": "tool",
        }.get(event.event_type, "raw")
    return "raw"


def _filter_prompt_raw(
    candidates: list[RerankCandidate],
    *,
    thread_id: str | None,
    session_id: str | None,
    raw_policy: str,
) -> list[RerankCandidate]:
    """Tighten raw for prompt inject: last-resort only, never this session.

    ``fallback`` (default) drops every raw candidate once any durable
    atom / page / episode hit exists — do not top up to ``limit``.
    ``never`` drops raw always. ``always`` keeps the mix.

    Regardless of policy, raw whose ``session_id`` or ``thread_id``
    intersects the current session scope is dropped. Scope keys are
    ``{session_id, thread_id}``; when ``session_id`` is omitted it
    falls back to ``thread_id`` (same convention as capture).
    """
    policy = raw_policy if raw_policy in {"fallback", "never", "always"} else "fallback"
    drop_raw = policy == "never" or (policy == "fallback" and any(c.layer in _DURABLE_LAYERS for c in candidates))
    kept = [c for c in candidates if c.layer != "raw"] if drop_raw else list(candidates)

    scope = _session_scope_keys(thread_id=thread_id, session_id=session_id)
    if not scope:
        return kept
    return [c for c in kept if not _raw_from_current_session(c, scope)]


def _session_scope_keys(*, thread_id: str | None, session_id: str | None) -> frozenset[str]:
    sid = session_id or thread_id
    return frozenset(key for key in (thread_id, sid) if key)


def _raw_from_current_session(candidate: RerankCandidate, scope: frozenset[str]) -> bool:
    if candidate.layer != "raw" or not scope:
        return False
    payload = candidate.raw_payload
    if not isinstance(payload, RawEvent):
        return False
    event_keys = {key for key in (payload.thread_id, payload.session_id) if key}
    return bool(event_keys & scope)


def _public_candidates(memory: Memory, candidates: list[RerankCandidate], query: str) -> list[RerankCandidate]:
    """Read the cited events in one batch. A missing source cannot authorize sharing."""
    refs: dict[str, set[str]] = {}
    for candidate in candidates:
        atom = candidate.raw_payload
        if (
            isinstance(atom, AtomCard)
            and atom.quote_event_id
            and public_fact(candidate.text, query=query)
            and public_fact(atom.verbatim_quote, query=query)
        ):
            refs[atom.id] = {*atom.raw_event_ids, atom.quote_event_id}
    if not refs:
        return []
    allowed = {
        event.id
        for event in memory.get_raw_events_by_ids(sorted(set().union(*refs.values())))
        if event.content and not event.payload.get("content_redacted") and not private_source(event.content)
    }
    return [c for c in candidates if c.source_id in refs and refs[c.source_id] <= allowed]
