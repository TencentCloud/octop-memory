"""Multi-source recall — atom + raw fanout per route.

Pure I/O orchestration: takes a parsed query + memory handle + budgets
and returns a flat ``list[RerankCandidate]`` ready for the reranker.
Per D39-A this is **synchronous sequential** in the router-provided
source order.

Each source has a deadline within the remaining recall budget. Raw
queries publish completed term lists for fusion before snippet selection.
Vector and raw workers use separate pools. A timeout can leave only part
of the requested evidence available.
"""

from __future__ import annotations

import logging
import math
import re
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import partial
from itertools import zip_longest
from typing import TYPE_CHECKING

from octop_memory.domain.alias import normalize_alias
from octop_memory.domain.datetime import as_utc
from octop_memory.domain.identity import HUMAN_TYPES, UNASSIGNED_ENTITY_ID
from octop_memory.domain.raw_search import raw_search_text
from octop_memory.domain.retention import eligible_history, eligible_origins, is_runtime_error
from octop_memory.domain.topics import topic_id
from octop_memory.pipeline.page.regenerator import eligible_entity_page
from octop_memory.pipeline.recall.adaptive import Intent, window_hits
from octop_memory.pipeline.recall.aggregate import (
    AggregateQuery,
    aggregate_query,
    split_subjects,
    spread_evidence,
    term_weight,
)
from octop_memory.pipeline.recall.fields import FieldLookup, field_lookup
from octop_memory.pipeline.recall.focus import (
    as_of_ids,
    asks_for_improvement,
    day_focus,
    direct_preference,
    personal_item,
    requested_list,
    supporting_feedback,
)
from octop_memory.pipeline.recall.names import project_hint
from octop_memory.pipeline.recall.parser import ParsedQuery, reference_terms, references, tokenize_text, topic_terms
from octop_memory.pipeline.recall.passage import excerpt, passage_pattern, personal_question, window_preview
from octop_memory.pipeline.recall.permissions import permission_ids
from octop_memory.pipeline.recall.relevance import expanded_terms, matches_topic
from octop_memory.pipeline.recall.rerank import (
    RerankCandidate,
    from_atom,
    from_episode,
    from_page_headline,
    from_raw,
)
from octop_memory.pipeline.recall.scope import PromptScope, identifier_terms, identifiers
from octop_memory.pipeline.recall.suppress import duplicates_manual_context, manual_recall_policy
from octop_memory.pipeline.recall.timeout import (
    DEFAULT_ATOM_BUDGET_MS,
    DEFAULT_RAW_BUDGET_MS,
    Stopwatch,
    TimeoutExceededError,
    collect_raw,
    vector_with_deadline,
    with_deadline,
)
from octop_memory.storage.driver_errors import DRIVER_ERRORS, vector_errors
from octop_memory.storage.vector.managed import revision
from octop_memory.types import AtomCard, Episode, RawEvent

if TYPE_CHECKING:
    from datetime import datetime

    from octop_memory.core import Memory
    from octop_memory.pipeline.recall.schedule import ScheduleQuery
    from octop_memory.types import EntityPage

_log = logging.getLogger(__name__)


def gather_candidates(
    memory: Memory,
    parsed: ParsedQuery,
    *,
    sources: Sequence[str] = ("atom", "raw"),
    per_source_limit: int = 10,
    intent: Intent | None = None,
    sw: Stopwatch | None = None,
    entity_anchor_ids: Sequence[str] = (),
    topic_ids: Sequence[str] = (),
    resolved_labels: Mapping[str, str] | None = None,
    prompt_scope: PromptScope | None = None,
    manual_context: dict[str, str] | None = None,
    manual_evidence: set[str] | None = None,
    min_token_coverage: float = 0.0,
    raw_scope: frozenset[str] = frozenset(),
    ambiguous_names: tuple[str, ...] = (),
    report_clock: datetime | None = None,
    role_lookup: tuple[str, datetime] | None = None,
    schedule_lookup: tuple[ScheduleQuery, datetime] | None = None,
    direct_save_at: datetime | None = None,
) -> list[RerankCandidate]:
    """Run each enabled source, collect ``RerankCandidate``s.

    ``entity_anchor_ids`` is the set of entity IDs that the router
    resolved (either from explicit entity-name mention or from
    co-reference against the active-entity stack). When non-empty,
    the atom source ALSO fetches recent atoms for those entities
    directly, regardless of FTS — this is critical for queries like
    "那个项目最近怎么样" where the surface text doesn't contain any
    searchable token for the resolved entity.

    Order in ``sources`` controls execution priority. The default is
    ``("atom", "raw")``.

    Sources are advisory; missing data simply yields zero candidates
    for that source rather than raising.
    """
    if not parsed.text:
        return []

    stopwatch = sw or Stopwatch()
    out: list[RerankCandidate] = []
    manual_policy = manual_recall_policy(memory)
    raw_seen_ids: set[str] = set(manual_policy.get("demoted_raw_ids", []))
    atom_candidates: dict[str, RerankCandidate] = {}
    list_items = requested_list(parsed.text) if prompt_scope else None
    item = personal_item(parsed.text) if prompt_scope and resolved_labels is not None else None
    if item and item.topic != parsed.topic:
        item = None  # A resolved project or explicit Topic retained its own route.
    # The role and calendar readers already decide effective dates in
    # local time. A second UTC text comparison can drop a valid first day.
    update_day = day_focus(parsed, report_clock) if prompt_scope and not (role_lookup or schedule_lookup) else None
    refs = set(references(parsed.topic if parsed.topic is not None else parsed.text)) if prompt_scope is None else set()
    aggregate = None if refs else aggregate_query(parsed.text)
    query_terms = frozenset(tokenize_text(parsed.text)) if min_token_coverage > 0 else frozenset()
    # For one resolved owner, the router already matched its name or alias.
    # Its facts still need to match the rest of the question. Raw and
    # cross-owner candidates must match against the full query.
    anchors = entity_anchor_ids or topic_ids
    owner = anchors[0] if len(anchors) == 1 else None
    # An explicit switch to an unknown project must not broaden a tool
    # query into all known projects with a similar field. Automatic
    # recall checks the visible text in PromptScope instead.
    hint = project_hint(parsed.text) if not anchors and prompt_scope is None else None
    required_name = re.compile(r"(?<![a-z0-9_-])" + re.escape(hint) + r"(?![a-z0-9_-])", re.I) if hint else None
    owner_terms = (
        frozenset(tokenize_text(parsed.topic))
        if query_terms and owner is not None and parsed.topic is not None
        else query_terms
    )

    def admit(candidate: RerankCandidate, *, semantic: bool = False) -> bool:
        if list_items and not list_items.search(candidate.text):
            return False
        # Search terms and the original quote can outlive a user correction.
        # Require the reference in the text the host will actually display.
        if aggregate and aggregate.unrelated_setting(candidate.text):
            return False
        if required_name and not required_name.search(normalize_alias(candidate.text)):
            return False
        if refs and refs.isdisjoint(references(candidate.text)):
            return False
        if min_token_coverage > 0 and not semantic:
            terms = owner_terms if owner is not None and candidate.scope_key == owner else query_terms
            if not candidate.text.strip():
                return False
            if terms and len(terms.intersection(tokenize_text(candidate.text))) / len(terms) < min_token_coverage:
                return False
        out.append(candidate)
        return True

    def add_atoms(atoms: Sequence[AtomCard], *, vector: bool = False, semantic: bool = False) -> None:
        # SQL filters lexical results before LIMIT. Vector indexes only know
        # entity IDs, so verify their topic membership against the live links.
        scoped = memory.atom_topic_names([a.id for a in atoms]) if topic_ids and (vector or len(topic_ids) > 1) else {}
        for idx, atom in enumerate(atoms):
            if item:
                label = (resolved_labels or {}).get(atom.entity_id, "我")
                if not item.matches(atom.assertion, label):
                    continue
            group = None
            if topic_ids:
                if vector or len(topic_ids) > 1:
                    linked = {topic_id(name) for name in scoped.get(atom.id, ())}
                    group = next((tid for tid in topic_ids if tid in linked), None)
                    if group is None:
                        continue
                else:
                    group = topic_ids[0]
            candidate = atom_candidates.get(atom.id)
            if candidate is None:
                if duplicates_manual_context(memory, atom, manual_policy, manual_context):
                    raw_seen_ids.add(atom.quote_event_id)
                    raw_seen_ids.update(atom.raw_event_ids)
                    if manual_evidence is not None:
                        manual_evidence.add(atom.quote_event_id)
                        manual_evidence.update(atom.raw_event_ids)
                    continue
                # Keep the legacy flat rank for explicit multi-layer search.
                candidate = from_atom(atom, rank_index=idx + (per_source_limit if vector else 0))
                if not entity_anchor_ids:
                    candidate.topic_scope = group
                if not admit(candidate, semantic=semantic):
                    continue
                atom_candidates[atom.id] = candidate
                if intent is None:
                    raw_seen_ids.add(atom.quote_event_id)
                    raw_seen_ids.update(atom.raw_event_ids)
            # One vote per source. Agreement never consumes two prompt slots.
            if vector and candidate.vector_rank is None:
                candidate.vector_rank = idx
            if not vector and candidate.lexical_rank is None:
                candidate.lexical_rank = idx

    for source in sources:
        if stopwatch.expired:
            stopwatch.split("total_timeout")
            break

        if source == "atom":
            atom_budget = min(DEFAULT_ATOM_BUDGET_MS * (2 if intent else 1), max(1, stopwatch.remaining_ms))
            try:

                def read_atoms() -> list[AtomCard]:
                    if schedule_lookup is not None:
                        from octop_memory.pipeline.recall.schedule import current_schedule

                        if len(entity_anchor_ids) != 1:
                            return []
                        return current_schedule(
                            memory,
                            query=schedule_lookup[0],
                            entity_id=entity_anchor_ids[0],
                            at=schedule_lookup[1],
                            limit=per_source_limit,
                        )
                    if role_lookup is not None:
                        from octop_memory.pipeline.recall.employment import current_role

                        if len(entity_anchor_ids) > 1:
                            return []
                        return current_role(
                            memory,
                            subject=role_lookup[0],
                            entity_id=entity_anchor_ids[0] if entity_anchor_ids else None,
                            at=role_lookup[1],
                            limit=per_source_limit,
                            direct_save=direct_save_at is not None,
                        )
                    if direct_save_at and not entity_anchor_ids:
                        return direct_preference(memory, parsed, direct_save_at)
                    gather = partial(
                        _gather_atoms,
                        memory,
                        limit=per_source_limit,
                        anchor_ids=entity_anchor_ids,
                        topic_ids=topic_ids,
                        resolved_labels=resolved_labels,
                        prompt_scope=prompt_scope,
                        local_only=direct_save_at is not None or item is not None,
                    )
                    window = parsed.time_window
                    if update_day and window and prompt_scope:
                        # Give same-day updates a chance before older, more
                        # frequent expressions of a state fill the SQL pool.
                        # An absent or withdrawn update must still permit
                        # retrieval of an earlier, applicable fact.
                        day = gather(replace(parsed, time_window=replace(window, start=update_day)))
                    else:
                        day = []
                    hits = gather(parsed)
                    if direct_save_at:
                        return direct_preference(memory, parsed, direct_save_at, hits) or hits
                    if day:
                        hits = list({a.id: a for a in (*day, *hits)}.values())
                        allowed_ids = as_of_ids(parsed, hits, update_day) if update_day else set()
                        # Keep older entries available if a live-origin check
                        # subsequently invalidates a prospective replacement.
                        hits.sort(key=lambda a: a.id not in allowed_ids)
                    if (
                        prompt_scope
                        and len(entity_anchor_ids) == 1
                        and not topic_ids
                        and not (prompt_scope.handles or prompt_scope.routed_handles)
                        and (list_items or (hits and asks_for_improvement(parsed.text)))
                    ):
                        # Strong topic-specific words may be absent when a
                        # user asks for a category or the benefit of a choice.
                        # Probe only the resolved object, within the same
                        # date, limit and deadline as ordinary lexical hits.
                        local = memory.search_atom_terms(
                            (),
                            entity_ids=entity_anchor_ids,
                            start=window.start if window else None,
                            end=window.end if window else None,
                            limit=per_source_limit,
                        )
                        if list_items:
                            hits = list(
                                {
                                    a.id: a
                                    for a in (*hits, *local)
                                    if a.entity_id in entity_anchor_ids and list_items.search(a.assertion)
                                }.values()
                            )
                        else:
                            hits.extend(supporting_feedback(hits, local))
                    return hits[:per_source_limit]

                atoms = with_deadline(
                    read_atoms,
                    stage="atom",
                    budget_ms=atom_budget,
                )
            except TimeoutExceededError:
                stopwatch.split("atom_timeout")
                continue
            except DRIVER_ERRORS:
                _log.warning("recall atom gather failed", exc_info=True)
                continue
            add_atoms(atoms)
            stopwatch.split("atom")
            continue

        if source == "raw":
            # Explicit adaptive search can borrow unused time from earlier
            # stages. Leave room for eligibility and later sources.
            remaining = stopwatch.remaining_ms
            raw_ms = max(DEFAULT_RAW_BUDGET_MS, remaining * 3 // 4) if intent else DEFAULT_RAW_BUDGET_MS
            deadline = time.monotonic() + min(raw_ms, remaining) / 1000
            try:
                batches, complete = collect_raw(
                    _raw_probes(
                        memory,
                        parsed,
                        limit=per_source_limit * 2,
                        owner=owner,
                        ambiguous_names=ambiguous_names,
                        required_name=required_name,
                        scope=raw_scope,
                        hidden=frozenset(raw_seen_ids),
                        intent=intent,
                        deadline=deadline,
                        aggregate=aggregate,
                    ),
                    deadline=deadline,
                )
            except DRIVER_ERRORS:
                _log.warning("recall raw gather failed", exc_info=True)
                continue
            if not complete:
                stopwatch.split("raw_timeout")
            if stopwatch.expired:
                stopwatch.split("total_timeout")
                break
            if not batches:
                continue
            events, passages, weights = _merge_raw_probes(batches, parsed, aggregate, limit=per_source_limit * 2)
            scoped_name = batches[0].scoped_name
            kept = 0
            pattern = None if refs else passage_pattern(weights)
            relation = personal_question(parsed.text, topic_terms(parsed)) if not refs else None
            preview = None
            if passages and weights and not (scoped_name or required_name or relation):
                preview = passage_pattern(dict.fromkeys(topic_terms(parsed), 1.0))
            for event in events:
                if event.payload.get("manual_document_evidence"):
                    continue
                if kept >= per_source_limit:
                    break
                if event.id in raw_seen_ids:
                    continue  # already covered by an accepted atom
                candidate = from_raw(event, rank_index=kept, passage=passages.get(event.id))
                passage = (
                    window_preview(candidate.text, preview)
                    if event.id in passages
                    else excerpt(candidate.text, weights, refs, scoped_name or required_name, pattern)
                )
                if scoped_name and not scoped_name.search(normalize_alias(passage)):
                    continue
                if relation and not relation.supported(passage):
                    continue
                if passage and admit(replace(candidate, text=passage)):
                    kept += 1
            stopwatch.split("raw")
            continue

        if source == "page_headline":
            # EntityPage headline gather — one headline per entity.
            # Only fires when the router includes this source (e.g. when
            # entity_anchor_ids are resolved and the entity has a page).
            ph_budget = min(DEFAULT_ATOM_BUDGET_MS * (2 if intent else 1), max(1, stopwatch.remaining_ms))
            try:
                pages = with_deadline(
                    lambda: _gather_page_headlines(memory, entity_anchor_ids, limit=per_source_limit),
                    stage="page_headline",
                    budget_ms=ph_budget,
                )
            except TimeoutExceededError:
                stopwatch.split("page_headline_timeout")
                continue
            except DRIVER_ERRORS:
                _log.warning("recall page_headline gather failed", exc_info=True)
                continue
            for idx, page in enumerate(pages):
                if page.dirty and page.entity_id in manual_policy.get("demoted_entity_ids", []):
                    continue
                if not intent and page.entity_id in {c.entity_id for c in out}:
                    continue  # entity already represented by an atom hit
                # An unrelated overview would suppress relevant raw evidence.
                topic = topic_terms(parsed) if parsed.topic is not None and not refs else ()
                if topic and not (intent and intent.summary) and set(topic).isdisjoint(tokenize_text(page.headline)):
                    continue
                admit(from_page_headline(page, rank_index=idx))
            stopwatch.split("page_headline")
            continue

        if source == "vector":
            if direct_save_at and any(c.entity_id == UNASSIGNED_ENTITY_ID for c in out):
                continue
            # Vector semantic search (optional enhancement layer).
            # Requires Memory to be configured with vector_index and
            # embedding_provider.
            managed = memory.managed_embedding
            vector_query = parsed
            context = None
            if managed and parsed.topic is not None:
                required = (
                    prompt_scope.handles | prompt_scope.routed_handles
                    if prompt_scope is not None
                    else identifiers(parsed.topic)
                )
                if required and atom_candidates:
                    missing = required.copy()
                    allowed = checked_origins(memory, list(atom_candidates.values()))
                    for key, candidate in atom_candidates.items():
                        if key in allowed and (
                            prompt_scope is None or prompt_scope.permits(candidate.text, scope_key=candidate.scope_key)
                        ):
                            missing.difference_update(identifiers(candidate.text, related=required))
                    if not missing:
                        # Exact handles are verified against the visible assertion.
                        # Never send a satisfied ID lookup to an embedding service.
                        stopwatch.split("vector_exact")
                        continue
                if anchors:
                    # We already constrain owner IDs in SQL. Embedding the name
                    # again can make every unrelated fact about it look relevant.
                    if not topic_terms(parsed):
                        stopwatch.split("vector_overview")
                        continue
                    vector_query = replace(parsed, text=parsed.topic.strip())
                    if (
                        managed.contextual_query
                        and prompt_scope is not None
                        and entity_anchor_ids
                        and not required
                        and parsed.time_window is None
                        and not field_lookup(parsed.topic, scoped=True)
                        and vector_query.text != parsed.text
                    ):
                        context = parsed.text
            # Exact-ID verification above can spend the rest of the request.
            vector_budget = min(managed.query_budget_ms if managed else DEFAULT_ATOM_BUDGET_MS, stopwatch.remaining_ms)
            try:
                vector_atoms = vector_with_deadline(
                    partial(
                        _gather_vector_atoms,
                        memory,
                        vector_query,
                        limit=per_source_limit,
                        anchor_ids=entity_anchor_ids,
                        topic_scoped=bool(topic_ids),
                        context=context,
                        resolved_labels=resolved_labels,
                        report_clock=report_clock
                        if not out and prompt_scope is not None and not stopwatch.incomplete
                        else None,
                    ),
                    budget_ms=vector_budget,
                )
            except TimeoutExceededError:
                stopwatch.split("vector_timeout")
                continue
            except DRIVER_ERRORS:
                _log.warning("recall vector gather failed", exc_info=True)
                continue
            add_atoms(vector_atoms, vector=True, semantic=managed is not None)
            stopwatch.split("vector")
            continue

        if source == "episode":
            # M5 — user-diary recall. Returns ``Episode`` rows from FTS
            # over summary + verbatim + people + topics. Independent of
            # the atom layer; useful for lived-experience queries without
            # entity anchors.
            ep_budget = min(DEFAULT_ATOM_BUDGET_MS, max(1, stopwatch.remaining_ms))
            try:
                episodes = with_deadline(
                    lambda: _gather_episodes(memory, parsed, limit=per_source_limit),
                    stage="episode",
                    budget_ms=ep_budget,
                )
            except TimeoutExceededError:
                stopwatch.split("episode_timeout")
                continue
            seen_ep_ids: set[str] = set()
            for idx, ep in enumerate(episodes):
                if ep.id in seen_ep_ids:
                    continue
                seen_ep_ids.add(ep.id)
                if not admit(from_episode(ep, rank_index=idx)):
                    continue
                # Mark covered raw events so the raw source doesn't
                # double-up on the same quote.
                raw_seen_ids.add(ep.quote_event_id)
                raw_seen_ids.update(ep.raw_event_ids)
            stopwatch.split("episode")
            continue

        # Unknown source: be loud rather than silent.
        raise ValueError(f"gather_candidates: unknown source {source!r}")

    allowed = checked_origins(
        memory,
        out,
        refresh="vector" in sources,
        parsed=parsed,
        anchor_ids=entity_anchor_ids,
        resolved_labels=resolved_labels,
    )
    admitted = _admit_atoms(out, prompt_scope, allowed, per_source_limit)
    if update_day:
        ids = as_of_ids(parsed, [c.raw_payload for c in admitted if isinstance(c.raw_payload, AtomCard)], update_day)
        admitted = [c for c in admitted if c.layer != "atom" or c.source_id in ids]
    if prompt_scope is not None and admitted:
        ids = permission_ids(parsed.text, [c.raw_payload for c in admitted if isinstance(c.raw_payload, AtomCard)])
        admitted = [c for c in admitted if c.layer != "atom" or c.source_id in ids]
    return admitted


def checked_origins(
    memory: Memory,
    candidates: Sequence[RerankCandidate],
    *,
    refresh: bool = True,
    parsed: ParsedQuery | None = None,
    anchor_ids: Sequence[str] = (),
    resolved_labels: Mapping[str, str] | None = None,
) -> dict[str, str | None]:
    """Verify both immutable assertions and separately mutable links after inference."""
    atoms = [c.raw_payload for c in candidates if isinstance(c.raw_payload, AtomCard)]
    if refresh and atoms:
        live = memory.live_atoms_by_id([a.id for a in atoms])
        topics = {c.source_id: c.topic_scope for c in candidates if c.topic_scope}
        links = memory.atom_topic_names(list(topics)) if topics else {}
        atoms = [
            a
            for a in atoms
            if live.get(a.id) == a
            and (a.id not in topics or any(topic_id(name) == topics[a.id] for name in links.get(a.id, ())))
        ]
        return scoped_origins(memory, atoms, parsed, anchor_ids, resolved_labels)
    return _query_origins(memory, atoms, parsed)


def _query_origins(memory: Memory, atoms: list[AtomCard], parsed: ParsedQuery | None) -> dict[str, str | None]:
    """A retired sibling's search phrases cannot retrieve a surviving statement."""

    def relevant(atom: AtomCard) -> bool:
        if parsed is None or not atom.search_terms:
            return True
        terms = topic_terms(parsed)
        return not terms or matches_topic(atom, terms, visible_only=True)

    return eligible_origins(memory.backend, atoms, permit_partial=relevant)


def scoped_origins(
    memory: Memory,
    atoms: list[AtomCard],
    parsed: ParsedQuery | None,
    anchor_ids: Sequence[str],
    resolved_labels: Mapping[str, str] | None,
) -> dict[str, str | None]:
    """Revalidate field ownership after an inference or cache lookup.

    A new name can acquire an owner without changing the original route or
    the immutable assertion. The caller has already fetched the live Atoms.
    """
    if atoms and anchor_ids and parsed is not None:
        topic = parsed.topic if parsed.topic is not None else parsed.text
        if lookup := field_lookup(topic, scoped=True):
            scoped = _scoped_atom_ids(memory, atoms, anchor_ids, lookup, resolved_labels)
            atoms = [a for a in atoms if a.id in scoped]
    return _query_origins(memory, atoms, parsed)


def _admit_atoms(
    candidates: list[RerankCandidate],
    scope: PromptScope | None,
    allowed: dict[str, str | None],
    limit: int,
) -> list[RerankCandidate]:
    """Spend the semantic quota only after checking both routes against live SQL.

    The same Atom may occur early in one list and late in the other. Trim
    votes in index order without removing the independent lexical candidate.
    """
    kept = [
        c
        for c in candidates
        if c.layer != "atom"
        or (c.source_id in allowed and (scope is None or scope.permits(c.text, scope_key=c.scope_key)))
    ]
    votes: list[tuple[int, RerankCandidate]] = []
    for c in kept:
        if c.layer == "atom":
            c.origin_session = allowed[c.source_id]
            if c.vector_rank is not None:
                votes.append((c.vector_rank, c))
    for rank, (_, c) in enumerate(sorted(votes, key=lambda v: v[0])):
        c.vector_rank = rank if rank < limit else None
        if c.lexical_rank is None:
            c.rank_index = limit + rank
    return [c for c in kept if c.layer != "atom" or c.lexical_rank is not None or c.vector_rank is not None]


# ---------------------------------------------------------------------------
# Per-source helpers
# ---------------------------------------------------------------------------


def _index_phrases(terms: tuple[str, ...]) -> tuple[str, ...]:
    """A longer phrase adds no rows to an OR that includes its bigram.

    Keep the full terms for reranking. The smaller index expression bounds
    scoring work on common Han sequences without discarding rare postings.
    """
    short = {term for term in terms if len(term) == 2 and re.fullmatch(r"[㐀-鿿]{2}", term)}
    if not short:
        return terms
    return tuple(
        term for term in terms if len(term) <= 2 or not any(term[i : i + 2] in short for i in range(len(term) - 1))
    )


def _gather_atoms(
    memory: Memory,
    parsed: ParsedQuery,
    *,
    limit: int,
    anchor_ids: Sequence[str] = (),
    topic_ids: Sequence[str] = (),
    resolved_labels: Mapping[str, str] | None = None,
    prompt_scope: PromptScope | None = None,
    local_only: bool = False,
) -> list[AtomCard]:
    """Score topical matches before truncating the entity and global pools."""
    topic = parsed.topic if parsed.topic is not None else parsed.text
    lookup = field_lookup(topic, scoped=bool(anchor_ids or topic_ids))
    refs = references(topic) if prompt_scope is None else ()
    subject = topic_terms(parsed)
    # A second owner can itself be the object of a relationship. Retain
    # names as lexical keys but require support beyond the Atom's own name.
    relation = not local_only and len(anchor_ids) > 1 and not lookup and bool(subject)
    terms = expanded_terms(topic_terms(replace(parsed, topic=None)) if relation else subject)
    if refs:
        terms = reference_terms(refs)
    elif lookup:
        terms = lookup.expand(topic, terms)
    start = parsed.time_window.start if parsed.time_window else None
    end = parsed.time_window.end if parsed.time_window else None
    if (
        prompt_scope
        and (transfer := prompt_scope.current_transfer)
        and len(anchor_ids) == 2
        and anchor_ids[0] != anchor_ids[1]
        and transfer.owner in anchor_ids
        and not lookup
        and not topic_ids
    ):
        # A current location and a previous ID can have no field words
        # in common. Query only the two resolved records, in question
        # order, and require independent field evidence on each side.
        other = next(key for key in anchor_ids if key != transfer.owner)
        sides = [
            [
                atom
                for atom in memory.search_atom_terms((), entity_ids=(key,), start=start, end=end, limit=limit)
                if prompt_scope.permits(atom.assertion, atom.entity_id)
            ]
            for key in (transfer.owner, other)
        ]
        return [atom for pair in zip_longest(*sides) for atom in pair if atom is not None][:limit]
    if not terms:
        if not anchor_ids and not topic_ids and not parsed.time_window:
            return []
        return memory.search_atom_terms(
            (), entity_ids=anchor_ids, topic_ids=topic_ids, start=start, end=end, limit=limit
        )
    compact = _index_phrases(terms) if prompt_scope else terms

    def search(owners: Sequence[str]) -> list[AtomCard]:
        def fetch(words: Sequence[str]) -> list[AtomCard]:
            # Apply the same ceiling to field synonyms and exact ID spellings.
            return memory.search_atom_terms(
                words[:96], entity_ids=owners, topic_ids=topic_ids, start=start, end=end, limit=limit
            )

        if prompt_scope and prompt_scope.handles:
            # A generic keyword (e.g. "ticket") must not crowd out a rare ID.
            # A PostgreSQL lexeme can include adjacent Han and digits. When
            # the literal misses, allow the original CJK substring lookup.
            hits = fetch(identifier_terms(prompt_scope.handles))
            if not re.search("[㐀-鿿]", topic) or any(prompt_scope.permits(a.assertion, a.entity_id) for a in hits):
                return hits
        hits = fetch(compact)
        # If a common field monopolizes the entire window and the requested
        # project has no entity yet, require both name and topic evidence.
        if (
            prompt_scope
            and prompt_scope.products
            and len(hits) == limit
            and not any(prompt_scope.permits(a.assertion, a.entity_id) for a in hits)
        ):
            residual = tuple(t for t in subject if not any(t in name for name in prompt_scope.products))
            return [a for a in fetch(prompt_scope.products) if not residual or matches_topic(a, residual)]
        return hits

    if topic_ids:
        return [atom for atom in search(anchor_ids) if not lookup or lookup.evidence(atom.assertion)]
    if not anchor_ids:
        return [atom for atom in search(()) if not lookup or lookup.evidence(atom.assertion)]
    local_hits = search(anchor_ids)
    if local_only:
        return [a for a in local_hits if not lookup or lookup.evidence(a.assertion)]
    # A common Han bigram can fill the local window before a more
    # specific reference on a different entity (e.g. its maintainer)
    # is seen. Probe the missing terms, not another full common window.
    if (
        compact != terms
        and len(local_hits) == limit
        and len(anchor_ids) == 1
        and not lookup
        and prompt_scope
        and all(prompt_scope.permits(a.assertion, a.entity_id) for a in local_hits)
    ):
        covered = "\n".join(
            value for a in local_hits for value in (a.assertion, a.verbatim_quote, *a.search_terms)
        ).lower()
        missing = tuple(term for term in compact if term not in covered)
        if not missing:
            return local_hits
        global_hits = memory.search_atom_terms(missing, start=start, end=end, limit=limit)
    else:
        global_hits = search(())
    allowed = _scoped_atom_ids(memory, [*global_hits, *local_hits], anchor_ids, lookup, resolved_labels)
    if relation:
        allowed.intersection_update(
            _relation_hits(memory, [*global_hits, *local_hits], parsed.text, subject, anchor_ids)
        )
    eligible = [atom for atom in global_hits if atom.id in allowed]
    local_hits = [atom for atom in local_hits if atom.id in allowed]
    # Equal source weights. A candidate retrieved through both paths gets
    # both contributions; either path can contribute an older fact.
    scores: dict[str, float] = {}
    atoms: dict[str, AtomCard] = {}
    for hits in (eligible, local_hits):
        for rank, atom in enumerate(hits, 1):
            atoms[atom.id] = atom
            scores[atom.id] = scores.get(atom.id, 0.0) + 1.0 / (60 + rank)
    return [atoms[aid] for aid in sorted(scores, key=lambda aid: -scores[aid])[:limit]]


def _relation_hits(
    memory: Memory, hits: Sequence[AtomCard], query: str, terms: tuple[str, ...], anchors: Sequence[str]
) -> set[str]:
    """Exclude owner-only noise when both names appear in the question."""
    from octop_memory.domain.alias import normalize_alias
    from octop_memory.pipeline.recall.names import mention_owners, mentions

    text = normalize_alias(query)
    owners = mention_owners(memory, [text])
    names = {
        name: owners[name]
        for _, _, name in mentions(text, owners)
        if len(owners[name]) == 1 and owners[name][0].id in anchors
    }
    ok = set()
    for atom in {a.id: a for a in hits}.values():
        if matches_topic(atom, terms):
            ok.add(atom.id)
            continue
        evidence = normalize_alias(atom.assertion + " / " + atom.verbatim_quote)
        linked = {names[name][0].id for _, _, name in mentions(evidence, names)}
        if atom.entity_id in anchors:
            linked.add(atom.entity_id)
        if len(linked) > 1:
            ok.add(atom.id)
    return ok


def _scoped_atom_ids(
    memory: Memory,
    hits: Sequence[AtomCard],
    anchor_ids: Sequence[str],
    lookup: FieldLookup | None,
    resolved_labels: Mapping[str, str] | None,
) -> set[str]:
    from octop_memory.pipeline.recall.names import mention_owners, mentions

    allowed: set[str] = set()
    inspect: dict[str, tuple[AtomCard, list[str]]] = {}
    for aid, atom in {a.id: a for a in hits}.items():
        local = atom.entity_id in anchor_ids
        if local and not lookup:
            allowed.add(aid)
            continue
        evidence = lookup.evidence(atom.assertion) if lookup else (atom.assertion + " / " + atom.verbatim_quote,)
        if evidence:
            inspect[aid] = (atom, [normalize_alias(clause) for clause in evidence])

    if not inspect:
        return allowed
    anchor_types: set[str] = set()
    person_labels: dict[str, str] = {}
    if lookup:
        for eid in anchor_ids:
            entity = memory.get_entity(eid)
            if entity is None:
                continue
            anchor_types.add(entity.entity_type)
            if entity.entity_type in HUMAN_TYPES:
                # A different person's contact can sit in a User fact and vice versa.
                anchor_types.update(HUMAN_TYPES)
                if resolved_labels is not None:
                    # A resolved follow-up can carry an ID without repeating the name.
                    person_labels[eid] = resolved_labels.get(eid, normalize_alias(entity.canonical_name))

    texts = [c for _, clauses in inspect.values() for c in clauses]
    contacts: dict[str, tuple[str, ...]] = {}
    if lookup and anchor_types & HUMAN_TYPES:
        for aid, (atom, _) in inspect.items():
            if contact_clauses := lookup.contact_clauses(atom.assertion):
                contacts[aid] = contact_clauses
                texts.append(normalize_alias(atom.assertion))
    owners = mention_owners(memory, texts)

    for aid, (atom, clauses) in inspect.items():
        owner_id = atom.entity_id
        names = [name for clause in clauses for _, _, name in mentions(clause, owners)]
        # The entire Atom is displayed. Other contact values can disqualify
        # it but must never establish a connection to the queried person.
        checked = set(names)
        for part in contacts.get(aid, ()):
            people = [name for _, _, name in mentions(normalize_alias(part), owners)]
            if not any(e.entity_type in HUMAN_TYPES for name in people for e in owners[name]):
                # "Li, phone: ..." can split the owner from the value.
                checked.update(name for _, _, name in mentions(normalize_alias(atom.assertion), owners))
                break
            checked.update(people)
        # Exempt the exact name already resolved for this fact's owner. Keep
        # checking other people in the clause, including other shared aliases.
        if anchor_types and any(
            e.entity_type in anchor_types
            and e.id not in anchor_ids
            and not (e.entity_type in HUMAN_TYPES and name == person_labels.get(owner_id))
            for name in checked
            for e in owners[name]
        ):
            continue
        if owner_id in anchor_ids or any(len(owners[name]) == 1 and owners[name][0].id in anchor_ids for name in names):
            allowed.add(aid)
    return allowed


def _inflections(word: str) -> tuple[str, ...]:
    """Common English spelling variants for sparse natural-language searches."""
    if len(word) < 4 or not word.isascii() or not word.isalpha():
        return ()
    if word.endswith("ies"):
        return (word[:-3] + "y",)
    if word.endswith("ing") or word.endswith("ed"):
        stem = word[:-3] if word.endswith("ing") else word[:-2]
        return (stem, stem + "e") if len(stem) >= 3 else ()
    if word.endswith("s"):
        return (word[:-1],) if not word.endswith(("ss", "us", "is")) else ()
    if word.endswith("y") and word[-2] not in "aeiou":
        return (word[:-1] + "ies", word[:-1] + "ied")
    if word.endswith("e"):
        return (word + "s", word + "d", word[:-1] + "ing")
    return (word + "s", word + "ed", word + "ing")


def _owner_pattern(memory: Memory, owner: str, deadline: float) -> re.Pattern[str]:
    """Raw events have no owner FK. Require an explicit name in the projected evidence."""
    if owner.startswith("topic:"):
        return _name_pattern(tuple(memory.match_topic_ids([owner]).values()))
    entity = memory.get_entity(owner)
    if time.monotonic() >= deadline:
        raise TimeoutError
    names = {normalize_alias(a.alias) for a in memory.list_aliases(entity_id=owner)}
    if entity:
        names.add(normalize_alias(entity.canonical_name))
        names.update(normalize_alias(name) for name in entity.aliases)
    return _name_pattern(tuple(names))


def _name_pattern(names: Sequence[str]) -> re.Pattern[str]:
    alternatives = "|".join(re.escape(name) for name in names if name)
    if not alternatives:
        return re.compile(r"(?!)")
    return re.compile(r"(?<![a-z0-9_-])(?:" + alternatives + r")(?![a-z0-9_-])", re.I)


def _raw_terms(terms: tuple[str, ...], topic: str) -> tuple[str, ...]:
    """Probe short phrases across the question before overlapping longer Han phrases."""
    # Preserve word boundaries lost by stripping scaffolding, e.g. the
    # single-character noun after a possessive particle.
    pairs = re.findall(r"(?=([㐀-鿿]{2}))", topic)
    if not pairs:
        return terms[:16]
    words = [term for term in terms if term.isascii() or len(term) == 2]
    if len(words) > 24:
        return tuple(words[round(i * (len(words) - 1) / 23)] for i in range(24))
    return tuple(dict.fromkeys((*words, *pairs, *terms)))[:24]


def _literal_schedule(tokens: tuple[str, ...], topic: str, aggregate: AggregateQuery | None) -> tuple[str, ...]:
    """Front-load different subjects without changing the admitted terms or their ranking."""
    if aggregate:
        return tuple(sorted(tokens, key=aggregate.is_quantity_cue))
    if len(tokens) < 4 or not re.search(r"[㐀-鿿]", topic):
        return tokens
    # Long Han questions often put the actual subject after a preamble.
    # Visit the middle of each clause, starting at the end, before filling
    # in overlapping pairs. Preserve the first probe and the original cap.
    anchors = dict.fromkeys(tokens[:1])
    available = set(tokens)
    for clause in reversed(re.findall(r"[㐀-鿿]{2,}", topic)):
        pairs = [clause[i : i + 2] for i in range(len(clause) - 1) if clause[i : i + 2] in available]
        if pairs:
            anchors[pairs[len(pairs) // 2]] = None
    return tuple(dict.fromkeys((*anchors, *tokens)))


@dataclass(frozen=True, slots=True)
class _RawProbe:
    token: str
    stem: str
    weight: float
    events: list[RawEvent]
    scoped_name: re.Pattern[str] | None
    order: int
    passages: dict[str, str] | None = None


_SUPPLEMENT_TERMS = 4
_SUPPLEMENT_DEPTH = 8


def _supplement_terms(topic: str, terms: tuple[str, ...], passages: dict[str, str]) -> tuple[str, ...]:
    """Prioritize gaps in visible passages, then use context to corroborate ambiguous matches."""
    missing = set(terms)
    for text in passages.values():
        # A transcript can repeat the question without recording its answer.
        statements = text
        if "?" in text or "？" in text:
            statements = " ".join(s for s in re.split(r"(?<=[.!?。\uff01？\n])", text) if not s.endswith(("?", "？")))
        missing.difference_update(tokenize_text(statements))
        if not missing:
            if len(terms) == 1 or len(passages) == 1:
                return ()
            break

    # Prefer numbers and specific words. Short Han pairs still match when
    # the original sentence separates a noun from the requested property.
    ordered = sorted(terms, key=lambda t: (t not in missing, not t.isdigit(), not t.isascii() and len(t) > 2, -len(t)))
    # A verbose first clause must not consume the entire lookup budget.
    # Only rearrange the subject's existing terms, never widen its scope.
    clauses = re.split(r"[?？;\uff1b,，]|\b(?:and|or)\b", topic.rstrip("?？ "), maxsplit=_SUPPLEMENT_TERMS, flags=re.I)
    if len(clauses) == 1:
        return tuple(ordered[:_SUPPLEMENT_TERMS])
    groups = []
    for clause in clauses:
        words = missing.intersection(tokenize_text(clause))
        groups.append([t for t in ordered if t in words][:_SUPPLEMENT_TERMS])
    probes = (word for row in zip_longest(*groups) for word in row if word is not None)
    return tuple(dict.fromkeys((*probes, *ordered)))[:_SUPPLEMENT_TERMS]


def _merge_raw_probes(
    batches: list[_RawProbe], parsed: ParsedQuery, aggregate: AggregateQuery | None, *, limit: int
) -> tuple[list[RawEvent], dict[str, str], dict[str, float]]:
    """Keep indexed passages intact and rank only real lexical probes by term weight."""
    lexical = [batch for batch in batches if batch.passages is None]
    passages: dict[str, str] = {}
    windows: dict[str, RawEvent] = {}
    for batch in batches:
        if batch.passages is not None:
            for event in batch.events:
                windows.setdefault(event.id, event)
                passages.setdefault(event.id, batch.passages[event.id])
    if not lexical:
        return list(windows.values()), passages, {}
    # Bound the additional excerpts to one list's depth, even when the
    # queries have disjoint results. Ordinary-only retrieval keeps its cap.
    depth = min(limit, _SUPPLEMENT_DEPTH) if windows else limit
    ordinary, weights = _rank_raw_probes(lexical, parsed, aggregate, limit=depth)
    if not windows:
        return ordinary, passages, weights
    # Fuse within Raw only. A lone supplemental hit starts at the weight
    # of the third window. Agreement can promote an event, but cannot
    # overwrite its indexed passage or give it two slots.
    scores = {key: 1 / (i + 1) for i, key in enumerate(windows)}
    for i, event in enumerate(ordinary):
        windows.setdefault(event.id, event)
        scores[event.id] = scores.get(event.id, 0.0) + 1 / (i + 3)
    return sorted(windows.values(), key=lambda e: -scores[e.id])[:limit], passages, weights


def _raw_probes(
    memory: Memory,
    parsed: ParsedQuery,
    *,
    limit: int,
    aggregate: AggregateQuery | None,
    scope: frozenset[str],
    hidden: frozenset[str],
    deadline: float,
    intent: Intent | None = None,
    owner: str | None = None,
    ambiguous_names: tuple[str, ...] = (),
    required_name: re.Pattern[str] | None = None,
) -> Iterator[_RawProbe]:
    """Publish one whole result list per probe, after owner resolution."""
    topic = parsed.topic if parsed.topic is not None else parsed.text
    refs = references(topic)
    # Search the requested subject first. A project name alone must not
    # displace a more specific term just because it occurs in every turn.
    terms = reference_terms(refs) if refs else topic_terms(parsed)
    if not terms:
        terms = topic_terms(replace(parsed, topic=None)) or (parsed.text,)
    named = parsed.topic is not None and parsed.topic != normalize_alias(parsed.text)
    # An unresolved name still constrains the quotation. Returning a
    # different person's account of the same topic would hide the ambiguity.
    scoped_name = _name_pattern(ambiguous_names) if ambiguous_names else None
    if owner and (refs or named or parsed.has_coreference):
        scoped_name = _owner_pattern(memory, owner, deadline)
    supplement: tuple[str, ...] | None = None
    if intent and not refs and not aggregate:
        hits = window_hits(memory, parsed, intent, limit=limit, deadline=deadline)
        relation = personal_question(parsed.text, topic_terms(parsed))
        hits = [
            (e, text)
            for e, text in hits
            if e.id not in hidden
            and e.thread_id not in scope
            and e.session_id not in scope
            and (not scoped_name or scoped_name.search(normalize_alias(text)))
            and (not required_name or required_name.search(normalize_alias(text)))
            and (not relation or relation.supported(text))
        ]
        visible = {e.id for e in eligible_history(memory.backend, [e for e, _ in hits])}
        hits = [(e, text) for e, text in hits if e.id in visible]
        if hits:
            # Publish before issuing any further reads. collect_raw retains
            # completed batches even if a subsequent lookup times out.
            passages = {e.id: text for e, text in hits}
            yield _RawProbe("", "", 1.0, [e for e, _ in hits], scoped_name, 0, passages)
            supplement = _supplement_terms(topic, terms, passages)
            if not supplement:
                return
    if aggregate:
        split = split_subjects(topic)
        focused = topic_terms(replace(parsed, topic=split))
        if focused:
            terms, topic = focused, split
    # Bounded probes keep a long user turn from spawning hundreds of FTS calls.
    depth = min(limit, _SUPPLEMENT_DEPTH if supplement else 32)
    # Exact probes always run first. Use spare slots only for sparse
    # multiword queries. A derived spelling contributes less than a literal.
    exact = supplement or tuple(dict.fromkeys(terms if refs else _raw_terms(terms, topic)))
    positions = {term: i for i, term in enumerate(exact)}
    schedule = exact if refs or supplement else _literal_schedule(exact, topic, aggregate)

    def lookup(token: str, stem: str, boost: float) -> _RawProbe | None:
        # Owner resolution and failed driver calls also consume time.
        if time.monotonic() >= deadline:
            raise TimeoutError
        try:
            events = memory.search_raw(token, limit=depth)
        except TimeoutError:
            raise
        except DRIVER_ERRORS as exc:
            _log.warning("recall raw search failed for token %r: %s", token, exc, exc_info=True)
            return None
        if intent and not refs and not aggregate:
            # A term hit can also point to a legacy row that was excluded
            # from the window index. Apply the same redaction boundary.
            events = [e for e in events if not e.payload.get("content_redacted")]
        if (aggregate or (intent and not refs)) and (scope or hidden):
            # Ineligible rows must not displace other sessions in the diversity pass.
            events = [
                e for e in events if e.id not in hidden and e.session_id not in scope and e.thread_id not in scope
            ]
        weight = boost * math.log1p(depth / (1 + len(events)))
        if aggregate:
            weight *= term_weight(token)
        return _RawProbe(token, stem, weight, events, scoped_name, positions.get(token, len(exact)))

    expandable: set[str] = set()
    for token in schedule:
        batch = lookup(token, token, 1.0)
        if batch is None:
            continue
        # A frequent plural in advice can hide individual reports using the singular.
        plural = aggregate and token.endswith("s") and term_weight(token) == 1.0
        if len(batch.events) < 4 or plural:
            expandable.add(token)
        yield batch

    # Allocate scarce spelling slots in the original order. Keep single-word lookups exact.
    if supplement or refs or (len(terms) == 1 and len(parsed.raw_tokens) <= 1):
        return
    used = set(exact)
    for token in exact:
        if token not in expandable:
            continue
        alternatives = _inflections(token)
        if aggregate and "-" in token:
            alternatives = tuple(part for part in token.split("-") if len(part) > 2)
        for alt in alternatives:
            if len(used) >= 16:
                return
            if alt in terms or alt in used:
                continue
            used.add(alt)
            batch = lookup(alt, token, 0.7)
            if batch is not None:
                yield batch


def _rank_raw_probes(
    batches: list[_RawProbe], parsed: ParsedQuery, aggregate: AggregateQuery | None, *, limit: int
) -> tuple[list[RawEvent], dict[str, float]]:
    """Use exactly the same fusion and admission path for complete and partial lookups."""
    matched: dict[str, list[str]] = {}
    weights: dict[str, float] = {}
    scores: dict[str, float] = {}
    seen: dict[str, RawEvent] = {}
    first_person = re.search(
        r"\b(?:did|do|does|am|is|was|are|were|have|had|has) (?:i|my|we|our)\b|"
        r"\b(?:i|we) (?:have|had|said|told|mentioned|prefer|use|own|got|used)\b|"
        r"我的|我们|我(?:说|提|用|买|上次|之前|喜欢|记得|当时|想起)",
        parsed.text,
        re.I,
    )
    asks_assistant = bool(
        re.search(
            r"\byou (?:suggested|said|mentioned|told|recommended|wrote|gave|created|advised|listed|explained)\b"
            r"|你(?:上次|之前|当时)?(?:推荐|提到|建议|说|写|列出|生成)",
            parsed.text,
            re.I,
        )
    )
    if aggregate and re.search(
        r"\b(?:did|would|have) you (?:recommend|suggest|estimate|quote|budget)\b", parsed.text, re.I
    ):
        asks_assistant = True
    # Execution order only affects which terms fit before interruption, never tie breaks.
    for batch in sorted(batches, key=lambda item: item.order):
        events, weight, scoped_name = batch.events, batch.weight, batch.scoped_name
        if events:
            weights[batch.token] = weight
        for rank, event in enumerate(events):
            if is_runtime_error(event) or event.payload.get("manual_document_evidence"):
                continue
            if scoped_name and not scoped_name.search(normalize_alias(raw_search_text(event.content))):
                continue
            seen[event.id] = event
            if aggregate:
                stem = batch.stem
                # A spelling variant is not a new aspect of the question.
                if stem not in weights:
                    weights[stem] = weight
                if stem in matched.setdefault(event.id, []):
                    continue
                matched[event.id].append(stem)
            scores[event.id] = scores.get(event.id, 0) + weight / (10 + rank)
    # Speaker and length are soft priors. An incidental word in a long
    # transcript is weaker evidence than a direct statement.
    preferred = "assistant_message" if asks_assistant else "user_message" if first_person else None
    for key, row in seen.items():
        if row.event_type == preferred:
            scores[key] *= 1.35
        text = raw_search_text(row.content)
        if aggregate and not asks_assistant:
            if row.event_type == "user_message":
                scores[key] *= 1.6
            scores[key] *= aggregate.evidence_weight(text)
        length = len(text)
        if length > 480:
            scores[key] /= 1 + 0.25 * math.log(length / 480)
    events = [seen[key] for key in sorted(seen, key=lambda key: -scores[key])[:limit]]
    if aggregate:
        events = spread_evidence(events, scores, matched, weights)
    return events, weights


def _gather_page_headlines(
    memory: Memory,
    anchor_ids: Sequence[str],
    *,
    limit: int,
) -> list[EntityPage]:
    """Fetch EntityPage headlines for the given entity anchor IDs.

    Only returns pages that have a non-empty headline and are not dirty
    (dirty pages have stale content — better to skip than show outdated
    summaries). Pages are returned in the order of ``anchor_ids``.

    If ``anchor_ids`` is empty, returns an empty list — page headlines
    are only useful when we know which entity the query is about.
    """

    if not anchor_ids:
        return []

    pages: list[EntityPage] = []
    seen: set[str] = set()
    for entity_id in anchor_ids:
        if entity_id in seen:
            continue
        seen.add(entity_id)
        try:
            page = eligible_entity_page(memory, entity_id)
        except DRIVER_ERRORS as exc:
            _log.warning(
                "recall page_headline fetch failed for entity %r: %s",
                entity_id,
                exc,
                exc_info=True,
            )
            continue
        if page is None:
            continue
        if not page.headline.strip():
            continue  # no headline yet (page not yet regenerated)
        if page.dirty:
            continue  # stale — skip to avoid showing outdated summary
        pages.append(page)
        if len(pages) >= limit:
            break
    return pages


_SPEECH = re.compile(
    r"\b(?:say|said|speak|spoke|tell|told|talk\w*|chat\w*|mention\w*|ask\w*|discuss\w*|"
    r"wrote|write|record\w*|report\w*|send|sent|messages?|conversation\w*)\b|说|问|提到|告诉|聊|讨论|发过|记录|汇报",
    re.I,
)


_TIME_UNITS = frozenset(
    [
        "hour",
        "hours",
        "day",
        "days",
        "week",
        "weeks",
        "month",
        "months",
        "year",
        "years",
        "minute",
        "minutes",
        "time",
        "times",
        "long",
        "spend",
        "spent",
    ]
)


def _reported_event(atom: AtomCard, parsed: ParsedQuery, clock: datetime) -> bool:
    """A later self-report can describe an earlier event, but cannot date a past conversation."""
    from octop_memory.pipeline.recall.parser import parse_query

    window = parsed.time_window
    reported = as_utc(atom.occurred_at)
    if (
        not window
        or not window.end
        or window.label not in {"yesterday", "day_before_yesterday", "last_weekend", "last_week", "last_month"}
        or not window.end <= reported <= as_utc(clock)
        or not re.search(r"\b(?:did|have|had|was) i\b|我(?!们)", parsed.text, re.I)
        or _SPEECH.search(parsed.text)
    ):
        return False
    # Require the date and subject in one visible clause. Neither the
    # hidden quote nor the search index can supply missing support.
    clause = re.split(
        r"[,.!?;，。\uff01？\uff1b\n]|\b(?:and|but|while|then|whereas|although)\b|但是|但|然而|然后|后来",
        atom.assertion,
        maxsplit=1,
        flags=re.I,
    )[0]
    if not re.match(r"\s*(?:(?:I|User)\s|我(?!们|的)|用户(?!的))", clause, re.I) or _SPEECH.search(clause):
        return False
    if re.search(r"\b(?:today|tomorrow|this (?:week|month))\b|今天|今日|明天|本周|这周|本月|这个月", clause, re.I):
        return False
    subject = tuple(t for t in topic_terms(parsed) if t not in _TIME_UNITS and len(t) >= 2)
    if action := re.match(r"\s*did i ([a-z]+)\b", parsed.text, re.I):
        # A yes/no question needs the actor's own action. Seeing another
        # person bake a cake does not mean the speaker baked it.
        predicate = clause.split()[1:2]
        if not predicate or not matches_topic(
            replace(atom, assertion=predicate[0]), (action[1].lower(),), visible_only=True
        ):
            return False
        # An action alone cannot satisfy its object ("baked bread" vs
        # "baked a cake"). A query with no object needs only the action.
        subject = tuple(t for t in subject if t != action[1].lower()) or subject
    local = reported.astimezone(clock.tzinfo) if clock.tzinfo else reported
    # Units such as "hours" must not connect two different activities.
    return parse_query(clause, now=local).time_window == window and matches_topic(
        replace(atom, assertion=clause),
        subject,
        visible_only=True,
    )


def _gather_vector_atoms(
    memory: Memory,
    parsed: ParsedQuery,
    *,
    limit: int,
    anchor_ids: Sequence[str] = (),
    topic_scoped: bool = False,
    context: str | None = None,
    resolved_labels: Mapping[str, str] | None = None,
    report_clock: datetime | None = None,
) -> list[AtomCard]:
    """Recall AtomCards via vector semantic search.

    Requires Memory to have both vector_index and embedding_provider
    configured. If either is missing, returns an empty list immediately
    (silent degradation, doesn't affect FTS recall).

    Flow:
    1. embedding_provider.embed(query) -> query vector
    2. vector_index.search(vec, limit=limit) -> [atom_id, ...]
    3. Batch read live atoms, discard stale projections and enforce scope.
    """
    vector_index = getattr(memory, "_vector_index", None)
    embedding_provider = getattr(memory, "_embedding_provider", None)

    if vector_index is None or embedding_provider is None:
        return []

    pair = None
    if context and hasattr(type(embedding_provider), "embed_query_pair"):
        try:
            pair = embedding_provider.embed_query_pair(parsed.text, context)
        except vector_errors():
            # A dynamic export can still reject a batch at run time.
            # Preserve the original single-view fallback, including the
            # focused vector if the optional second input is invalid.
            _log.debug("batch encoding unavailable, retrying each view", exc_info=True)
    try:
        encode = getattr(embedding_provider, "embed_query", None)
        if pair is not None:
            query_vec = pair[0]
        else:
            query_vec = encode(parsed.text) if callable(encode) else embedding_provider.embed(parsed.text)
    except vector_errors():
        _log.warning("recall vector embed failed", exc_info=True)
        return []
    if context and callable(encode):
        try:
            # Local-only second view. The residual topic stays dominant:
            # matching a person's name alone is weak evidence. One ANN
            # lookup, one configured similarity floor, one semantic vote.
            full = pair[1] if pair is not None else encode(context)
            combined = [9 * x + y for x, y in zip(query_vec, full, strict=True)]
            norm = math.hypot(*combined)
            if norm and math.isfinite(norm):
                query_vec = [x / norm for x in combined]
        except vector_errors():
            _log.warning("optional context embedding failed, keeping focused query", exc_info=True)

    try:
        managed = memory.managed_embedding
        # The index does not know all SQL predicates. Leave bounded headroom
        # for stale or out-of-scope hits without increasing the admitted pool.
        scoped = bool(anchor_ids or topic_scoped)
        fetch = limit + min(2 * limit, 64) if managed or scoped or parsed.time_window else limit
        if managed is not None:
            hits = managed.index.semantic_hits(query_vec, fetch, managed.min_similarity, entity_ids=anchor_ids)
        else:
            hits = [(key, "") for key in vector_index.search(query_vec, limit=fetch)]
    except vector_errors():
        _log.warning("recall vector search failed", exc_info=True)
        return []

    atoms: list[AtomCard] = []
    window = parsed.time_window
    report: AtomCard | None = None
    hits = hits[:fetch]
    live = memory.live_atoms_by_id([key for key, _ in hits])
    seen: set[str] = set()
    for atom_id, digest in hits:
        atom = live.get(atom_id)
        if atom is None or atom_id in seen or (managed and digest != revision(atom.assertion)):
            continue
        if anchor_ids and atom.entity_id not in anchor_ids:
            continue
        if window:
            occurred = as_utc(atom.occurred_at)
            if (window.start and occurred < window.start) or (window.end and occurred >= window.end):
                if (
                    not atoms
                    and report_clock is not None
                    and managed
                    and managed.contextual_query
                    and not scoped
                    and atom_id == hits[0][0]
                    and _reported_event(atom, parsed, report_clock)
                ):
                    report = atom
                continue
        atoms.append(atom)
        seen.add(atom_id)
    lookup = field_lookup(parsed.topic if parsed.topic is not None else parsed.text, scoped=scoped)
    # Do not broaden a nonempty result or a structured field lookup.
    if not atoms and report and not lookup:
        # A participant can also speak in the first person. Only a unique
        # account owner's Atom may supply a retrospective self-report.
        owners = memory.list_entities(entity_type="User", limit=2)
        if len(owners) == 1 and owners[0].id == report.entity_id:
            atoms.append(report)
    if lookup and atoms:
        if not anchor_ids:
            atoms = [atom for atom in atoms if lookup.evidence(atom.assertion)]
        else:
            allowed = _scoped_atom_ids(memory, atoms, anchor_ids, lookup, resolved_labels)
            atoms = [atom for atom in atoms if atom.id in allowed]
    # Topic membership, manual suppression and withdrawal checks can all
    # reject neighbors. Keep the bounded reserve until _admit_atoms.
    return atoms


def _gather_episodes(
    memory: Memory,
    parsed: ParsedQuery,
    *,
    limit: int,
) -> list[Episode]:
    """Per-token FTS search over Episodes.

    Same per-token strategy as :func:`_per_token_atom_search` to avoid
    SQLite FTS5's phrase-match trap for natural language queries.
    Time-window queries narrow by ``occurred_at``; otherwise use FTS.
    """
    if parsed.time_window is not None:
        # Time-bounded list: episodes are diary entries, so time scoping
        # is the most natural filter for "how was last week" style queries.
        try:
            return memory.list_episodes(
                after=parsed.time_window.start,
                before=parsed.time_window.end,
                limit=limit,
            )
        except DRIVER_ERRORS as exc:
            _log.warning("recall episode time-range failed: %s", exc, exc_info=True)
            return []

    seen: dict[str, tuple[int, int, Episode]] = {}
    tokens = tokenize_text(parsed.text) or parsed.raw_tokens or (parsed.text,)
    for token_idx, token in enumerate(tokens):
        if not token.strip():
            continue
        try:
            episodes = memory.search_episodes(token, limit=limit * 2)
        except DRIVER_ERRORS as exc:
            _log.warning("recall episode search failed for token %r: %s", token, exc, exc_info=True)
            continue
        for ep_idx, ep in enumerate(episodes):
            if ep.id not in seen:
                seen[ep.id] = (token_idx, ep_idx, ep)
    ranked = sorted(seen.values(), key=lambda kv: (kv[0], kv[1]))
    return [item[2] for item in ranked[:limit]]


__all__ = ["gather_candidates"]
