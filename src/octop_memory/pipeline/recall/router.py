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
import re
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING

from octop_memory.domain.identity import HUMAN_TYPES, UNASSIGNED_ENTITY_ID
from octop_memory.pipeline.recall.focus import PersonalItem, personal_item
from octop_memory.pipeline.recall.names import project_hint, resolve_mentions, resolve_topics
from octop_memory.pipeline.recall.parser import (
    ParsedQuery,
    needs_subject,
    person_follow_up_topic,
    state_instant,
    topic_terms,
)
from octop_memory.storage.driver_errors import DRIVER_ERRORS

_log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from octop_memory.core import Memory
    from octop_memory.pipeline.recall.schedule import ScheduleQuery


_OWN_PREFERENCE = re.compile(
    r"^(?:请问|你还?记得)?(?:[^。？！?\n]{0,16}(?:上|时|里|中|期间))?我(?:平时|一般|通常|总是|习惯|偏好|常用|经常)"  # noqa: RUF001
    r"(?:用|使用|选|选择|弹|穿|吃|喝|买)?(?:什么|哪种|哪些|哪个|哪一)[^。？！?\n]{0,30}[吗呢?？。]*$"  # noqa: RUF001
    r"|^(?:what|which) (?:[a-z-]+ ){1,4}do i (?:normally |usually |generally )?"
    r"(?:play|wear|prefer|like|use|eat|drink)(?: (?:at|in|for|during|when) [a-z -]{1,40})?[?]?$|"
    r"^(?:请问|你还?记得|我想知道)?我(?:自己|本人)?(?:平时|平常|通常|一般|比较)?(?:最|更)?(?:爱吃|喜欢|偏好|爱喝)"
    r"(?:吃|喝)?(?:(?:什么|哪种|哪些)(?:样的|的)?(?:口味|味道|食物|饮料|饮品|菜系)?(?:的饮料|的饮品)?"
    r"|(?:酸|甜|辣|咸|苦|清淡|重|浓|淡|麻辣)(?:口味|味道|饮料|饮品)吗"
    r"|的(?:口味|味道|食物|饮料|饮品|菜系)(?:是什么|有哪些)|.{1,8}还是.{1,8}(?:口味|味道|饮料|饮品))[呀呢吗?？。]*$"
    r"|^我的(?:口味|饮食|饮品)(?:偏好|喜好)?(?:是什么|有哪些|如何)[呢?？。]*$"
    r"|^(?:what|which) (?:is my (?:favorite|preferred) (?:flavou?r|food|drink)|"
    r"(?:(?:flavou?rs?|foods?|drinks?) )?do i (?:usually |normally )?(?:like|prefer)(?: to (?:eat|drink))?)\??$",
    re.I,
)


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
    role_lookup: tuple[str, datetime] | None = None
    schedule_lookup: tuple[ScheduleQuery, datetime] | None = None
    personal_preference: bool = False
    direct_save_at: datetime | None = None
    project_owner_id: str | None = None


def _allow_direct_save(memory: Memory, owner: str | None, participants: tuple[str, ...]) -> bool:
    """A neutral FK can supply a statement, never a name, participant or thread focus."""
    if participants and (not owner or participants != (owner,)):
        return False
    neutral = memory.get_entity(UNASSIGNED_ENTITY_ID)
    return bool(neutral and neutral.entity_type == "Fact" and neutral.canonical_name == "General")


def _item_route(
    memory: Memory, item: PersonalItem, labels: dict[str, str], clock: datetime, participants: tuple[str, ...]
) -> RoutingDecision | None:
    """Keep project/object mentions on their normal route. Only add an explicitly requested self."""
    peers = {label: key for key, label in labels.items() if label != "我"}
    if set(peers) - set(item.people):
        return None
    if any(not (p := memory.get_entity(key)) or p.entity_type not in HUMAN_TYPES for key in peers.values()):
        return None
    blocked = RoutingDecision(sources=(), unresolved_subject=True)
    people = memory.list_entities(entity_type="User", limit=2)
    if len(people) > 1 or (people and not people[0].is_owner):
        return blocked
    owner = people[0].id if people else None
    if owner in peers.values() or set(peers) != set(item.people) - {"我"}:
        return blocked
    direct = not peers and _allow_direct_save(memory, owner, participants)
    if not owner and not direct:
        return None if peers else blocked
    ids = {**peers, **({"我": owner} if owner else {})}
    resolved = {ids[name]: name for name in item.people if name in ids}
    return RoutingDecision(
        sources=("atom", "vector") if owner and memory.vector_index is not None else ("atom",),
        resolved_entity_ids=tuple(resolved),
        contextual=True,
        labels=resolved if peers else {},
        topic=item.topic,
        direct_save_at=clock if direct else None,
    )


def _role_route(
    memory: Memory, subject: str, query: str, clock: datetime, participants: tuple[str, ...]
) -> RoutingDecision:
    """A first-name collision or a surname in the prompt cannot supply a full identity."""
    from octop_memory.pipeline.recall.employment import visible_owner_name

    blocked = RoutingDecision(sources=(), unresolved_subject=True)
    at = state_instant(query, clock)
    if at is None:
        return blocked
    personal = subject == "self"
    matches = (
        memory.list_entities(entity_type="User", limit=2)
        if personal
        else memory.match_entity_names((subject,)).get(subject, [])
    )
    if personal and not matches and _allow_direct_save(memory, None, participants):
        return RoutingDecision(
            sources=("atom",), contextual=True, topic=query, role_lookup=(subject, at), direct_save_at=at
        )
    if len(matches) == 1 and matches[0].entity_type in HUMAN_TYPES:
        entity_id = matches[0].id
        if personal and not matches[0].is_owner:
            return blocked
    elif not matches and not personal and len(participants) == 1:
        entity_id = participants[0]
        if not visible_owner_name(memory, entity_id, subject, at):
            return blocked
    else:
        return blocked
    return RoutingDecision(
        sources=("atom",),
        resolved_entity_ids=(entity_id,),
        labels={} if personal or not matches else {entity_id: subject},
        contextual=True,
        topic=query,
        role_lookup=(subject, at),
        direct_save_at=at if personal and _allow_direct_save(memory, entity_id, participants) else None,
    )


def route(
    memory: Memory,
    parsed: ParsedQuery,
    *,
    thread_id: str | None = None,
    context_entity_ids: tuple[str, ...] = (),
    atom_only: bool = False,
    state_clock: datetime | None = None,
) -> RoutingDecision:
    """Decide which recall sources to consult.

    Personal follow-ups in automatic recall need a uniquely named
    person in the current thread. Explicit search keeps its own scope.
    """
    if not parsed.text:
        return RoutingDecision(sources=())

    try:
        if atom_only and state_clock:
            from octop_memory.pipeline.recall.employment import role_subject
            from octop_memory.pipeline.recall.schedule import schedule_query

            if subject := role_subject(parsed.text):
                return _role_route(memory, subject, parsed.text, state_clock, context_entity_ids)
            schedule = schedule_query(parsed.text, assume_current=len(context_entity_ids) == 1)
            personal = bool(re.search(r"我|\b(?:my|i)\b", parsed.text, re.I))
            if schedule and context_entity_ids and not personal:
                focused = memory.get_entity(context_entity_ids[0]) if len(context_entity_ids) == 1 else None
                if not focused or not focused.is_owner:
                    schedule = None
            if schedule or _OWN_PREFERENCE.fullmatch(parsed.text.strip()):
                # A roster or a previous mention of a colleague cannot
                # establish a first-person preference. No raw fallback.
                people = memory.list_entities(entity_type="User", limit=2)
                if len(people) > 1 or (people and not people[0].is_owner):
                    return RoutingDecision(sources=(), unresolved_subject=True)
                owner = people[0].id if people else None
                if not schedule and re.search(
                    r"\b(?:for|at|in|when|during)\b|(?:上|时|里|中|期间)我", parsed.text, re.I
                ):
                    # A named project takes the ordinary lexical route. A personal
                    # fact outside it must independently name this exact project.
                    labels, topic, ambiguous, _ = resolve_mentions(
                        memory, parsed.text, context_entity_ids=context_entity_ids
                    )
                    if ambiguous:
                        return RoutingDecision(sources=(), unresolved_subject=True)
                    if len(labels) == 1:
                        key = next(iter(labels))
                        project = memory.get_entity(key)
                        if project and project.entity_type == "Project":
                            return RoutingDecision(
                                sources=("atom", "vector") if memory.vector_index is not None else ("atom",),
                                resolved_entity_ids=(key,),
                                labels=labels,
                                topic=topic,
                                contextual=True,
                                personal_preference=True,
                                project_owner_id=owner,
                            )
                direct = not schedule and _allow_direct_save(memory, owner, context_entity_ids)
                if not people and schedule and not personal:
                    # A project can have its own recurring meeting. Let
                    # normal mention and topic resolution decide the scope.
                    pass
                elif not owner and not direct:
                    return RoutingDecision(sources=(), unresolved_subject=True)
                else:
                    return RoutingDecision(
                        sources=("atom", "vector")
                        if owner and not schedule and memory.vector_index is not None
                        else ("atom",),
                        resolved_entity_ids=(owner,) if owner else (),
                        contextual=True,
                        topic=parsed.text,
                        schedule_lookup=(schedule, state_clock) if schedule else None,
                        personal_preference=not schedule,
                        direct_save_at=state_clock if direct else None,
                    )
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
        if (
            atom_only
            and state_clock
            and not ambiguous
            and not topics
            and (item := personal_item(parsed.text))
            and (decision := _item_route(memory, item, labels, state_clock, context_entity_ids))
        ):
            return decision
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
