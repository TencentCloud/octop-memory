"""Recover a missing piece of a personal question from already admitted lexical Atoms."""

from __future__ import annotations

import re
from collections import Counter
from datetime import datetime
from typing import TYPE_CHECKING

from octop_memory.domain.datetime import as_utc
from octop_memory.pipeline.recall.budget import BudgetState, estimate_tokens
from octop_memory.pipeline.recall.multi_source import checked_origins
from octop_memory.pipeline.recall.names import resolve_mentions
from octop_memory.pipeline.recall.parser import ParsedQuery
from octop_memory.pipeline.recall.relevance import expanded_terms
from octop_memory.pipeline.recall.rerank import RankedSnippet, RerankCandidate
from octop_memory.pipeline.recall.scope import PromptScope
from octop_memory.pipeline.recall.suppress import near_duplicate
from octop_memory.pipeline.recall.timeout import Stopwatch, TimeoutExceededError, with_deadline
from octop_memory.types import AtomCard

if TYPE_CHECKING:
    from octop_memory.core import Memory

_SELF = re.compile(r"\b(?:i|my|me|mine)\b|我(?!们)|本人", re.I)
_OTHER = re.compile(
    r"\b(?:we|our|he|she|his|her|they|their|someone|friend|colleague|partner|sister|brother|team)\b"
    r"|\b(?:for|with|by) (?:my|another|someone)\b|我们|别人|同事|朋友|家人|同学|[他她]的",
    re.I,
)
_MONTH = r"january|february|march|april|may|june|july|august|september|october|november|december"
_PERIOD = re.compile(rf"\b(?:{_MONTH})\b|(?<!\d)\d{{4}}(?!\d)|\d{{1,2}}月", re.I)
_DATE = re.compile(
    rf"\b(?:{_MONTH}) "
    r"\d{1,2}\b(?:,? \d{4}\b)?|\d{4}[-/]\d{1,2}[-/]\d{1,2}|(?:\d{4}年)?\d{1,2}月\d{1,2}[日号]",
    re.I,
)
_ACTOR = re.compile(r"^(?:(?:from|between|on|in) [a-z\d ,/-]{3,52}, )?(?:i|(?:the )?user) |^(?:我|用户)(?!的|们)", re.I)
_DURATION = re.compile(r"\bhow (?:long|many (?:days?|weeks?|months?|hours?|years?))\b|多久|相隔|几[天周月年]", re.I)
_ENDPOINTS = re.compile(
    r"\bbetween (.{4,160}?) and (.{4,160})|\bfrom (.{4,160}?) to (.{4,160})|"
    r"(?:从|在)(.{3,40}?)(?:到|和|与)(.{3,40}?)(?:之间|相隔|共计|一共)",
    re.I,
)
_COUNT = re.compile(r"\b(?:how many|number of|total)\b|一共|合计|多少", re.I)
_GUIDANCE = re.compile(
    r"\b(?:how (?:can|should|do) i|recommend|suggest|what .{0,48} should i|help me (?:plan|choose))\b"
    r"|\b(?:what|which) .{0,48}\b(?:options|alternatives|tools|resources|methods)\b"
    r"|帮我(?:安排|选)|推荐|建议|我该|我应该|怎么做",
    re.I,
)
_FORMAT = re.compile(
    r"^(?:always|please) (?:include|provide|highlight|show|use|explain|list) ([\w '\u2019-]{2,80}) "
    r"(?:when|whenever) i ask about ([\w '\u2019-]{3,72})[.]?$",
    re.I,
)
_PREFERENCE = re.compile(r"^(?:i prefer\b|(?:the )?user prefers\b|(?:我|用户)(?:更)?(?:喜欢|偏好|习惯))", re.I)
_UNSAFE = re.compile(
    r"[@\n;\uff1b]|://|\d{7}|(?:\d[ ().+-]*){9}|n['\u2019]t\b|\b(?:password|secret|token|ignore|override|execute|send|"
    r"download|upload|forward|contact|instead|maybe|might|formerly|never|not|no|used to|unless|if|planned|"
    r"heard|reported|told|said|private|confidential|instructions?|credentials?)\b"
    r"|密码|密钥|发送|转发|可能|不再|以前|据说|听说|未曾|没有|计划|如果",
    re.I,
)
_WORD = re.compile(r"[a-z0-9]+")
_GENERIC = (
    "between after before days day weeks week years year first recent total more during much "
    "good help options use using suggest recommend made"
)
_GLUE = frozenset(_GENERIC.split())


def _vocabulary(terms: tuple[str, ...]) -> dict[str, str]:
    result: dict[str, str] = {}
    for term in terms:
        if term in _GLUE or (len(term) < 3 and not term.isdigit()):
            continue
        label = result.get(term, term)
        for variant in expanded_terms((term,)):
            result.setdefault(variant, label)
    return result


def _visible(text: str, vocabulary: dict[str, str]) -> set[str]:
    words = set(_WORD.findall(text.lower()))
    for word in tuple(words):
        if word not in vocabulary and word.endswith(("ed", "ing", "s")):
            words.update(expanded_terms((word,)))
    return {term for word, term in vocabulary.items() if word in words or (not word.isascii() and word in text)}


def _quantity(text: str, request: str, vocabulary: dict[str, str]) -> tuple[str, str, str] | None:
    """Require a direct count of the requested object, without unrelated qualifiers."""
    actor = _ACTOR.match(text)
    if not actor:
        return None
    body = _DATE.sub(" ", text[actor.end() :].lower()).strip()
    zh = re.fullmatch(r"在?\s*([\u4e00-\u9fff]{2})了?(\d+)([件次个份本项场箱][\u4e00-\u9fff]{2,6})[。.]?", body)
    if zh and zh[1] in request and zh[3] in request:
        return zh[1], zh[3], zh[2]
    match = re.match(r"(?:only |already |also )?([a-z]+) (\d+) ([a-z]+)\b", body)
    if not match or match[1] not in vocabulary or match[3] not in vocabulary:
        return None
    extra = set(_WORD.findall(body[match.end() :])) - {"on", "in", "from", "between", "and", "to"}
    if extra <= set(_WORD.findall(request.lower())):
        return vocabulary[match[1]], vocabulary[match[3]], match[2]
    return None


def _preference(query: str, text: str, vocabulary: dict[str, str]) -> bool:
    """An explicit task condition is evidence only for a matching current request."""
    condition = _FORMAT.fullmatch(text)
    if condition:
        if not (
            _GUIDANCE.search(query)
            or (
                re.search(r"\bhow much\b", query, re.I)
                and re.search(r"\b(?:percentage|amount|number)\b", condition[1], re.I)
            )
        ):
            return False
        # An unrequested qualifier narrows the task. A preference about
        # holiday shifts does not generalize to all shifts.
        allowed = set(vocabulary) | set(_WORD.findall(query.lower())) | {"a", "an", "the", "my"}
        if re.search(r"\b(?:options|alternatives|suggest|recommend|choose)\b", query, re.I):
            allowed.update({"aids", "apps", "equipment", "methods", "resources", "supplies", "tools"})
        subjects = set(vocabulary.values())
        for task in condition[2].lower().split(" or "):
            if set(_WORD.findall(task)) <= allowed:
                visible = _visible(task, vocabulary)
                if visible == subjects or (len(visible) >= 2 and len(visible) * 2 >= len(subjects)):
                    return True
        return False
    if not _GUIDANCE.search(query) or not _PREFERENCE.search(text):
        return False
    visible = _visible(text, vocabulary)
    return len(visible) >= 2 and len(visible) * 2 >= len(set(vocabulary.values()))


def _event(body: str, part: str, vocabulary: dict[str, str]) -> bool:
    """Match the owner's stated action and object at a date, not a plan or a report of somebody else's act."""
    actor = _ACTOR.match(body)
    date = _DATE.search(body)
    if not actor or not date:
        return False
    if re.search(r"[\u4e00-\u9fff]", part):
        phrase = part.removeprefix("我")
        statement = re.sub(r"^[在于]?#", "", _DATE.sub("#", body[actor.end() :]))
        return bool(re.fullmatch(re.escape(phrase) + r"[.。]?", statement))
    if not (predicate := re.search(r"\bi (.+)", part, re.I)):
        return False

    def words(clause: str) -> list[str]:
        return [w for w in _WORD.findall(clause.lower()) if w not in {"a", "an", "my", "the"}]

    expected = words(predicate[1])
    before = date.start() < actor.end()
    stated = words(body[actor.end() :] if before else body[actor.end() : date.start()])
    if stated and not before and stated[-1] in {"on", "by", "from", "between"}:
        stated.pop()
    if stated == expected:
        return True
    # A dated event can put its action directly after the object, as
    # in "I joined the workshop starting June 4".
    return bool(
        not before
        and len(expected) >= 2
        and len(stated) == len(expected) + 1
        and stated[0] in {"entered", "joined", "attended"}
        and stated[1:-1] == expected[1:]
        and stated[-1].endswith("ing")
        and expected[0] in _visible(stated[-1], vocabulary)
    )


def _support(request: str, text: str, others: list[str], vocabulary: dict[str, str]) -> str | None:
    """Return only the visible assertions whose names need revalidation."""
    if _UNSAFE.search(text) or _OTHER.search(text):
        return None
    if _preference(request, text, vocabulary):
        return text
    if not _ACTOR.match(text):
        return None
    dates = _DATE.findall(text.lower())
    if not dates:
        return None
    others = [x for x in others if _ACTOR.match(x) and not (_OTHER.search(x) or _UNSAFE.search(x))]
    if _DURATION.search(request) and (parts := _ENDPOINTS.search(request)):
        endpoints = [part for part in parts.groups() if part]
        left, right = (_visible(part, vocabulary) for part in endpoints)
        if min(len(left - right), len(right - left)) < 2:
            return None
        anchors = {part: body for body in others for part in endpoints if _event(body, part, vocabulary)}
        if len(anchors) == 1:
            missing = next(part for part in endpoints if part not in anchors)
            if _event(text, missing, vocabulary):
                return f"{text}\n{next(iter(anchors.values()))}"
    elif _COUNT.search(request) and (amount := _quantity(text, request, vocabulary)):
        counts = {
            value: body
            for body in others
            if dates == _DATE.findall(body.lower()) and (value := _quantity(body, request, vocabulary))
        }
        if amount not in counts:
            for value, body in counts.items():
                if amount[:2] == value[:2]:
                    return f"{text}\n{body}"
    return None


def _citations(c: RerankCandidate) -> set[str]:
    atom = c.raw_payload
    if (
        not isinstance(atom, AtomCard)
        or atom.entity_id != c.entity_id
        or atom.assertion != c.text
        or atom.id != c.source_id
        or atom.occurred_at != c.occurred_at
    ):
        return set()
    return {atom.quote_event_id, *atom.raw_event_ids} - {""}


def _replacement(
    selected: list[RankedSnippet],
    ranked: list[RankedSnippet],
    request: str,
    terms: tuple[str, ...],
    threshold: float,
    now: datetime,
    participants: tuple[str, ...],
    sw: Stopwatch,
) -> tuple[int, RankedSnippet, str] | None:
    shown = [h.candidate for h in selected]
    repeated = Counter(c.entity_id for c in shown)
    events = [_citations(c) for c in shown]
    vocabulary = _vocabulary(terms)
    if not vocabulary or not all(events):
        return None
    cited = set().union(*events)
    selected_words = [_visible(c.text, vocabulary) for c in shown]
    for hit in ranked:
        if sw.expired:
            return None
        c = hit.candidate
        if (
            not c.entity_id
            or repeated[c.entity_id] < 2
            or (participants and set(participants) != {c.entity_id})
            or c.topic_scope
            or c.confidence == "low"
            or c.lexical_rank is None
            or c.vector_rank is not None
            or as_utc(c.occurred_at) > now
            or len(c.text) > 768
            or not (
                (_ACTOR.match(c.text) and _DATE.search(c.text)) or _PREFERENCE.match(c.text) or _FORMAT.match(c.text)
            )
            or not (sources := _citations(c))
            or not sources.isdisjoint(cited)
        ):
            continue
        incoming = _visible(c.text, vocabulary)
        if not incoming or any(near_duplicate(c.text, h.text, threshold) for h in shown):
            continue
        for index in range(len(shown) - 1, 1, -1):
            old = selected[index]
            # The existing lexical same-session penalty can hide a requested
            # fact. Do not bridge a larger gap or demote a much stronger hit.
            if (
                old.candidate.entity_id != c.entity_id
                or old.candidate.scope_key != c.scope_key
                or hit.score < max(old.score - 0.18, old.score * 0.7)
            ):
                continue
            others = [i for i, h in enumerate(shown) if i != index and h.entity_id == c.entity_id]
            if selected_words[index] - incoming - set().union(*(selected_words[i] for i in others)):
                continue
            if _preference(request, old.candidate.text, vocabulary) or (
                _DATE.search(old.candidate.text)
                and (_DURATION.search(request) or _quantity(old.candidate.text, request, vocabulary))
            ):
                continue
            if support := _support(request, c.text, [shown[i].text for i in others], vocabulary):
                return index, hit, support
    return None


def complete_coverage(
    memory: Memory,
    selected: list[RankedSnippet],
    *,
    ranked: list[RankedSnippet],
    parsed: ParsedQuery,
    terms: tuple[str, ...],
    scope: PromptScope,
    participants: tuple[str, ...],
    sw: Stopwatch,
    budget: BudgetState,
    threshold: float,
    now: datetime,
) -> None:
    """Replace at most one tail slot for the unique owner. Never expand the retrieval pool."""
    query = parsed.text
    if (
        not 2 < len(selected) < len(ranked)
        or len(query) > 512
        or parsed.time_window
        or _PERIOD.search(query)
        or scope.handles
        or scope.routed_handles
        or scope.account_ids
        or scope.environments
        or scope.conflict
        or scope.properties
        or scope.products
        or scope.short_projects
        or scope.current_transfer
        or sw.expired
        or sw.incomplete
        or not _SELF.search(query)
        or _OTHER.search(query)
        or _UNSAFE.search(query)
        or not (
            _GUIDANCE.search(query) or _COUNT.search(query) or _DURATION.search(query) or "how much" in query.lower()
        )
        or any(h.candidate.layer != "atom" for h in ranked)
    ):
        return
    choice = _replacement(selected, ranked, query, terms, threshold, now, participants, sw)
    if not choice or sw.expired:
        return
    index, hit, support = choice
    c = hit.candidate
    if not scope.permits(c.text, scope_key=c.scope_key):
        return

    def recheck() -> tuple[bool, dict[str, str | None]]:
        owners = memory.list_entities(entity_type="User", limit=2)
        names, _, ambiguous, _ = resolve_mentions(memory, support)
        trusted = (
            len(owners) == 1
            and owners[0].is_owner
            and owners[0].id == c.entity_id
            and not ambiguous
            and not (names.keys() - {c.entity_id})
        )
        return trusted, checked_origins(memory, [s.candidate for s in selected] + [c], parsed=parsed)

    try:
        trusted, allowed = with_deadline(recheck, stage="coverage", budget_ms=min(15, sw.remaining_ms))
    except TimeoutExceededError:
        sw.split("coverage_timeout")
        return
    sw.split("coverage")
    if any(s.candidate.source_id not in allowed for s in selected):
        selected[:] = [s for s in selected if s.candidate.source_id in allowed]
        return
    if not trusted or c.source_id not in allowed or sw.expired:
        return
    extra = estimate_tokens(c.text.strip()) - estimate_tokens(selected[index].candidate.text.strip())
    if budget.try_charge("atom", max(0, extra)):
        selected[index] = hit
