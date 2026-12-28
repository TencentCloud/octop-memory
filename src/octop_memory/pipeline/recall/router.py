"""Recall router (M4.3) — picks recall sources by parsed query shape.

Decision matrix (design doc §9.2):

| Query shape                         | sources          | notes                              |
|-------------------------------------|------------------|------------------------------------|
| entity hint hits alias              | atom + raw fallback        | anchor on the entity      |
| time-bounded ("yesterday", "last time") | atom (time range) + raw | strict time window         |
| topical / generic                   | atom + raw                  | default route              |
| co-reference only ("that project")  | active-entity stack → atom | needs thread_id           |
| empty / nothing                     | none                        | recall returns empty      |

The router resolves names and thread state and returns a decision the
caller passes to :func:`octop_memory.pipeline.recall.multi_source.gather_candidates`
plus thread-state side effects (push hits / mentions to the active
entity stack).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING

from octop_memory.domain.identity import HUMAN_TYPES, UNASSIGNED_ENTITY_ID
from octop_memory.pipeline.recall.names import project_hint, resolve_mentions, resolve_topics
from octop_memory.pipeline.recall.parser import ParsedQuery, needs_subject, person_follow_up_topic, topic_terms
from octop_memory.storage.driver_errors import DRIVER_ERRORS

_log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from octop_memory.core import Memory


@dataclass(frozen=True)
class RoutingDecision:
    """Result of the router. Drives ``gather_candidates`` and ``thread_state.push_query_mentions``.

    Sources are an ordered tuple; gather_candidates iterates in this
    order so the first list runs first (and dedups against later
    sources where applicable, e.g. raw skips events already cited by
    atoms).
    """

    sources: tuple[str, ...]
    resolved_entity_ids: tuple[str, ...] = field(default_factory=tuple)
    """Entities in the query that the alias table resolved. Pushed to
    the active stack via D41a-C ('query_mention')."""
    coref_resolved_entity_id: str | None = None
    """If the parser flagged co-reference and we resolved it from the
    active stack, the resulting entity id. The router has already
    added it to ``resolved_entity_ids`` when it does — exposed
    separately for diagnostics."""
    topic: str | None = None
    contextual: bool = False
    labels: dict[str, str] = field(default_factory=dict)
    topic_ids: tuple[str, ...] = ()
    unresolved_subject: bool = False
    ambiguous_names: tuple[str, ...] = ()


def route(
    memory: Memory,
    parsed: ParsedQuery,
    *,
    thread_id: str | None = None,
    context_entity_ids: tuple[str, ...] = (),
    atom_only: bool = False,
) -> RoutingDecision:
    """Decide which recall sources to consult.

    Personal follow-ups in automatic recall need a uniquely named
    person in the current thread. Explicit search keeps its own scope.
    """
    if not parsed.text:
        return RoutingDecision(sources=())

    try:
        labels, topic, ambiguous, contextual = resolve_mentions(
            memory, parsed.text, context_entity_ids=context_entity_ids
        )
        resolved = list(labels)
        # A label shared with another person's facts must never steal an
        # explicit subject or resolve a personal pronoun. For named subjects
        # keep the original terms so untagged historical facts remain eligible.
        topics: dict[str, str] = {}
        if not resolved and not ambiguous and person_follow_up_topic(topic) is None:
            topics, topic = resolve_topics(memory, topic)
    except DRIVER_ERRORS:
        _log.warning("recall entity lookup failed", exc_info=True)
        return RoutingDecision(sources=("raw",))
    if ambiguous:
        # Only explicit tool searches can consult raw evidence for clarification.
        return RoutingDecision(sources=("raw",), topic=topic, unresolved_subject=True, ambiguous_names=ambiguous)

    # ---- co-reference resolution (D41a-A reverse — read from stack) ----
    coref_eid: str | None = None
    unresolved = not resolved and not topics and project_hint(parsed.text) is not None
    person_topic = person_follow_up_topic(topic) if atom_only and not unresolved else None
    if person_topic is not None and (resolved or topics):
        # A second person can be an object ("What did she tell Dana?").
        # Without any subject terms, an overview of Dana would be misleading.
        if not topic_terms(replace(parsed, topic=person_topic)):
            return RoutingDecision(sources=(), unresolved_subject=True)
        person_topic = None
    if person_topic is not None and not thread_id:
        return RoutingDecision(sources=())
    if (
        (parsed.has_coreference or person_topic is not None)
        and thread_id
        and not resolved
        and not topics
        and not unresolved
    ):
        # A timestamp tie can represent a comparison, not a choice. Never
        # pick the next subject by arbitrary storage or UUID order.
        recent = memory.list_active_entities(thread_id, limit=2)
        if recent and (len(recent) == 1 or recent[0].last_seen_at != recent[1].last_seen_at):
            coref_eid = recent[0].entity_id
            if coref_eid == UNASSIGNED_ENTITY_ID:
                return RoutingDecision(sources=(), unresolved_subject=True)
            if person_topic is not None:
                # A topically similar fact, project or participant roster
                # alone cannot establish who a pronoun refers to.
                entity = memory.get_entity(coref_eid)
                if recent[0].source != "query_mention" or entity is None or entity.entity_type not in HUMAN_TYPES:
                    return RoutingDecision(sources=())
                if context_entity_ids and coref_eid not in context_entity_ids:
                    # A later turn without a roster must not revive the stale person.
                    return RoutingDecision(sources=(), unresolved_subject=True)
                topic = person_topic
                contextual = True
            if coref_eid.startswith("topic:"):
                # Topic focus is only valid while it still has live evidence.
                topics = memory.match_topic_ids([coref_eid])
                if not topics:
                    return RoutingDecision(sources=(), unresolved_subject=True)
                coref_eid = None
            else:
                resolved.append(coref_eid)
        elif person_topic is not None or needs_subject(parsed.text):
            return RoutingDecision(sources=())

    # ---- choose sources ------------------------------------------------
    # The tree is an organizational view over atoms, not an independent
    # recall source. Time-bounded queries still change the atom lookup
    # strategy inside gather_candidates.
    #
    # page_headline: only added when we have resolved entity anchors —
    # headlines are entity-scoped and only useful when we know which
    # entity the query is about. Dirty pages are skipped in gather.
    #
    # vector: added automatically when Memory has a vector_index configured.
    base_sources: list[str] = ["atom", "raw"]
    if resolved and not topics:
        base_sources.insert(1, "page_headline")  # after atom, before raw
    if memory.vector_index is not None:
        base_sources.append("vector")
    sources: tuple[str, ...] = tuple(base_sources)

    return RoutingDecision(
        sources=sources,
        topic=topic,
        contextual=contextual,
        labels=labels or topics,
        topic_ids=tuple(topics),
        unresolved_subject=unresolved,
        resolved_entity_ids=tuple(resolved),
        coref_resolved_entity_id=coref_eid,
    )


__all__ = ["RoutingDecision", "route"]
