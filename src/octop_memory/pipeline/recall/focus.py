"""Require the requested information in a fact's visible text, not just in its source."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, NamedTuple

from octop_memory.domain.alias import normalize_alias
from octop_memory.domain.datetime import as_utc
from octop_memory.domain.disclosure import public_fact, public_request
from octop_memory.domain.identity import UNASSIGNED_ENTITY_ID
from octop_memory.pipeline.recall.parser import ParsedQuery, state_instant, tokenize_text, topic_terms
from octop_memory.pipeline.recall.relevance import asks_for_multiple, matches_topic
from octop_memory.types import AtomCard

if TYPE_CHECKING:
    from octop_memory.core import Memory

_ROSTER = re.compile(r"排班表?|岗位表|人员分工|\b(?:roster|assignments?|shift schedule)\b", re.I)
_ASSIGNMENT = re.compile(
    r"负责|安排|分配|分工|岗位|担任|值班|可以做|\b(?:assign(?:ed|ments?)?|responsible|shift|role|staff|handles?)\b",
    re.I,
)
_SCOPE = re.compile(
    r"交付(?:什么|哪些|清单|范围|内容|物)|范围(?:是|都有|包含|包括|有)(?:什么|哪些|哪几项)"
    r"|\b(?:what (?:are (?:our|the) deliverables|will (?:we|they) deliver|is (?:in|included in) scope)|"
    r"list (?:the |our )?deliverables)\b",
    re.I,
)
_CONTEXT = re.compile(
    r"预算|为什么|原因|历史|上次|之前|上期|变化|背景|延期|截止|日期|时间|如何|负责人|为何|怎么|达标|审批"
    r"|\b(?:why|when|previous|history|budget|timeline|change|who)\b",
    re.I,
)
_DELIVERABLE = re.compile(
    r"交付(?!日期|时间|地点|预算)|不在范围|范围(?:内|外|包括|包含|有)"
    r"|(?:本期|本次|这期|目前|当前).{0,16}(?:一起走|上线|发布|提交|随版|包含|范围).{0,8}[:：].{1,48}[、,，]"
    r"|\b(?:deliver(?:ables?|s|ed|ing)?|included in (?:the )?(?:scope|launch|release)|in scope|out of scope)\b",
    re.I,
)
_ADVICE = re.compile(
    r"(?:怎样|怎么|如何)(?:才能|可以|能)?(?:改善|改进|优化|提升)|"
    r"\bhow (?:can|could|should) (?:we|i) (?:improve|enhance|optimize)\b",
    re.I,
)
_CONSTRAINT = re.compile(
    r"不够|不合适|不适合|不能|不足|受限|预算有限|暂缓|\b(?:cannot|limited|insufficient|not enough|unavailable)\b", re.I
)
_BENEFIT = re.compile(
    r"节省|省下|降低|减少|缩短|提高|提升|改善|有帮助|\b(?:save[ds]?|reduces?|improve[ds]?|helped|cut)\b", re.I
)


def requested_list(query: str) -> re.Pattern[str] | None:
    """A focused list needs items, including their approval qualifications."""
    if _ROSTER.search(query) and public_request(query):
        return _ASSIGNMENT
    if _SCOPE.search(query) and not _CONTEXT.search(query):
        return _DELIVERABLE
    return None


def asks_for_improvement(query: str) -> bool:
    return bool(_ADVICE.search(query))


_THIRD_PARTY = re.compile(
    r"(?:我|用户|本人)的?(?:朋友|同事|同学|家人|伴侣|丈夫|妻子|女儿|儿子|妈妈|爸爸|室友|客户|同伴)"
    r"|^(?:他|她|对方|别人)(?:的|通常|爱|喜欢|偏好)"
    r"|\b(?:my|(?:the )?user['\u2019]s) (?:friend|colleague|co-?worker|child|parent|partner|"
    r"mother|father|wife|husband|client|roommate|daughter|son)\b|^(?:he|she|they|his|her|their)\b",
    re.I,
)


def personal_taste(text: str) -> bool:
    """An owner's card can discuss someone else's tastes."""
    return not _THIRD_PARTY.search(text)


_ITEM = re.compile(
    r"^(?:请问|你还?记得)?([㐀-鿿a-z、]{1,32}?)(?:各自|分别)?(?:自己|亲自)?"
    r"((?:[定订][做制购]|选[择定购]|设计|绘制|制作|购买|收藏|编织|印制|雕刻)的[㐀-鿿a-z0-9]{2,32}?)"
    r"(?:各自|分别)?(?:是|为)?(?:什么|哪种|哪个|哪一个|啥)[呢吗?。]*$"
)


class PersonalItem(NamedTuple):
    people: tuple[str, ...]
    topic: str

    def matches(self, text: str, label: str) -> bool:
        """The visible actor and item must agree, even on a semantic hit."""
        prefix, found, _ = normalize_alias(text).partition(self.topic)
        actor = prefix.removesuffix("自己").removesuffix("亲自")
        return bool(found) and (actor in {"我", "本人", "用户"} if label == "我" else actor == label)


def personal_item(query: str) -> PersonalItem | None:
    """Recognize an explicit first-person maker, possibly in a comparison."""
    if len(query) > 100 or not ("我" in query or "本人" in query):
        return None
    match = _ITEM.fullmatch(normalize_alias(query))
    if not match:
        return None
    people = tuple("我" if p == "本人" else p for p in re.split(r"[和与、]", match[1]))
    if "我" not in people or len(people) > 4 or len(set(people)) != len(people):
        return None
    if len(people) > 1 and not re.search("分别|各自", query):
        return None
    return PersonalItem(people, match[2])


_DIRECT_PREFERENCE = re.compile(
    r"(?:我(?:平时|通常|一般|经常)?(?:最|更)?(?:喜欢|偏好|爱吃|爱喝|常用|使用|用|习惯|选|弹|穿|吃|喝|买)"
    r"|i (?:normally |usually |generally )?(?:use|play|wear|prefer|like|eat|drink) "
    r"|my (?:preferred|favou?rite) )[\w -]{1,120}[.。]?",
    re.I,
)
_QUALIFIED = re.compile(
    r"项目|同事|朋友|别人|示例|假如|如果|以前|曾经|不再|临时"
    r"|\b(?:project|if|example|previously|formerly|except|unless|temporarily|instead|for|during|when)\b",
    re.I,
)


def direct_statement(memory: Memory, atoms: Sequence[AtomCard]) -> AtomCard | None:
    """Verify one verbatim, unscoped Memory.store write; the reserved ID alone proves nothing."""
    if len(atoms) != 1:
        return None
    atom = atoms[0]
    if (
        atom.entity_id != UNASSIGNED_ENTITY_ID
        or atom.raw_event_ids != [atom.quote_event_id]
        or atom.verbatim_quote != atom.assertion
        or atom.superseded_by
        or not personal_taste(atom.assertion)
        or _QUALIFIED.search(atom.assertion)
    ):
        return None
    candidate = memory.get_candidate(atom.candidate_id)
    if (
        not candidate
        or candidate.extractor_version != "manual/v1"
        or candidate.status != "promoted"
        or candidate.decided_by != "user"
        or candidate.target_entity_id != UNASSIGNED_ENTITY_ID
        or candidate.subject_is_owner
        or candidate.raw_event_ids != atom.raw_event_ids
        or candidate.quote_event_id != atom.quote_event_id
        or candidate.verbatim_quote != atom.verbatim_quote
        or candidate.assertion != atom.assertion
        or candidate.payload.get("topics")
        or candidate.payload.get("metadata")
        or memory.atom_topic_names([atom.id]).get(atom.id)
    ):
        return None
    raw = memory.get_raw(atom.quote_event_id)
    if (
        not raw
        or raw.event_type != "manual"
        or raw.host != "manual"
        or raw.content != atom.assertion
        or raw.payload.get("manual_document_evidence")
        or raw.timestamp != atom.occurred_at
    ):
        return None
    return atom


def direct_preference(
    memory: Memory, parsed: ParsedQuery, at: datetime, owner_hits: Sequence[AtomCard] = ()
) -> list[AtomCard]:
    """Require the visible predicate and the requested object on the same short statement."""
    terms = topic_terms(parsed)
    if not terms or parsed.time_window:
        return []
    item = personal_item(parsed.text)
    if item:
        owner_hits = [a for a in owner_hits if item.matches(a.assertion, "我")]
    # A common verb is not an answer to a different property. A matching
    # owner assertion, even a withdrawn one, must never revive an old save.
    objects = set(terms) - {"use", "play", "prefer", "wear", "eat", "drink", "like"}
    if owner_hits and (not objects or any(objects.intersection(tokenize_text(a.assertion)) for a in owner_hits)):
        return []
    instant = as_utc(at)
    end = instant + timedelta(microseconds=1) if instant.year < 9999 else None
    hits = memory.search_atom_terms(terms, entity_ids=(UNASSIGNED_ENTITY_ID,), end=end, limit=17)
    if len(hits) > 16:
        return []
    # Count potentially conflicting statements before requiring a positive
    # declaration. A negation can intervene between the subject and verb.
    keys = {term for term in terms if not term.startswith("我")} or set(terms)
    matches = [a for a in hits if keys.issubset(tokenize_text(a.assertion))]
    atom = direct_statement(memory, matches)
    if not atom:
        return []
    if item:
        return [atom] if item.matches(atom.assertion, "我") else []
    if not _DIRECT_PREFERENCE.fullmatch(atom.assertion):
        return []
    return [atom] if set(terms).issubset(tokenize_text(atom.assertion)) else []


_HISTORY = re.compile(
    r"\b(?:have|has|had) (?:\w+ ){0,2}(?:visited|attended|tried|worked|been|used|completed|bought|read)\b"
    r"|\b(?:why|how|list|history|previously|over time|all|which \w+s|plan for|focus of)\b"
    r"|曾经|历史|哪些|去过|到过|做过|经历|多久|累计|计划|为什么|如何",
    re.I,
)
_TASTE = re.compile(r"\bmy (?:preferred|favou?rite)\b|我(?:的|最)?(?:喜欢|偏好|最爱)", re.I)
_SELF = re.compile(r"^(?:my |i |the user\b|user\b|我|用户)", re.I)
_SINCE = re.compile(r"\b(?:starting|effective|from|beginning)\s+(?:on )?(?:\d|[a-z]{3,9} \d)|(?:从|自)\s*\d", re.I)
_MODIFIERS = frozenset(
    {
        "preferred",
        "favorite",
        "favourite",
        "current",
        "used",
        "latest",
        "today",
        "yesterday",
        "我偏好",
        "我偏",
        "偏好",
        "喜欢",
        "最爱",
        "颜色",
        "我喜欢",
        "我最",
        "最喜欢",
        "我最喜欢",
        "最喜",
        "我最喜",
    }
)


def day_focus(parsed: ParsedQuery, clock: datetime | None) -> datetime | None:
    """A single state can change on the cutoff date. A set spans the whole window."""
    window = parsed.time_window
    if (
        not clock
        or not window
        or window.label != "as_of_day"
        or not window.end
        or asks_for_multiple(parsed.text)
        or _HISTORY.search(parsed.text)
    ):
        return None
    local_end = window.end.astimezone(clock.tzinfo or UTC)
    return (local_end - timedelta(days=1)).astimezone(UTC)


def as_of_ids(parsed: ParsedQuery, atoms: Sequence[AtomCard], start: datetime) -> set[str]:
    """Resolve the same applicable state across lexical and vector votes.

    A date or adjective alone cannot replace an earlier fact. Only narrow
    to same-day evidence when the statements address the requested topic.
    """
    specific = tuple(t for t in topic_terms(parsed) if t not in _MODIFIERS)
    taste = _TASTE.search(parsed.text)
    allowed: set[str] = set()
    fresh: set[str] = set()
    for atom in atoms:
        text = atom.assertion.strip()
        if taste and (not _SELF.match(text) or not personal_taste(text)):
            continue
        if _SINCE.search(text):
            date = state_instant(text, atom.occurred_at)
            if date and parsed.time_window and parsed.time_window.end and date >= parsed.time_window.end:
                continue
        topical = not specific or matches_topic(atom, specific, visible_only=True)
        if taste and not topical:
            continue
        allowed.add(atom.id)
        if topical and as_utc(atom.occurred_at) >= start:
            fresh.add(atom.id)
    return fresh or allowed


def supporting_feedback(hits: Sequence[AtomCard], local: Sequence[AtomCard]) -> list[AtomCard]:
    """A stated trade-off may be split across two standalone facts.

    Only extend a retrieved limitation with a concrete benefit grounded
    in the very same user statement, for the same entity. Never infer an
    adoption, general preference or permission from the benefit.
    """
    constraints = {
        (a.entity_id, a.quote_event_id)
        for a in hits
        if a.confidence == "high"
        and _CONSTRAINT.search(a.assertion)
        and _CONSTRAINT.search(a.verbatim_quote)
        and a.quote_event_id
        and a.raw_event_ids == [a.quote_event_id]
    }
    if len(constraints) != 1:
        return []
    benefits = [
        a
        for a in local
        if (a.entity_id, a.quote_event_id) in constraints
        and a.raw_event_ids == [a.quote_event_id]
        and a.confidence == "high"
        and _BENEFIT.search(a.assertion)
        and _BENEFIT.search(a.verbatim_quote)
        and not _CONSTRAINT.search(a.assertion)
        and public_fact(a.assertion)
        and a not in hits
    ]
    return benefits if len(benefits) == 1 else []
