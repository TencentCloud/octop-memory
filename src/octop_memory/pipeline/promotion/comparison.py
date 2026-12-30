"""Narrow, reversible checks on two claims. None can authorize a replacement."""

from __future__ import annotations

import re

from octop_memory.domain.alias import normalize_alias
from octop_memory.types import AtomCard, Candidate

# Only a named subject or a locative can disambiguate old, unlabelled
# facts. A changed port, version, date, assignee or project *value* cannot.
_SUBJECT = re.compile(
    r"^(?i:project) (?P<project>[A-Z][A-Za-z0-9_-]{1,48})(?= [a-z]|:)"
    r"|(?:^|\b(?i:for|in|on|within) )(?:(?i:the|my|our) )?(?P<named>[A-Z][A-Za-z0-9_-]{1,48}) (?i:project)\b"
    r"|^(?:(?:我的|我们的|用户的|关于|在) *)?(?P<han>[㐀-鿿]{2,6}|[A-Za-z][A-Za-z0-9_-]{1,48}) *项目"
    r"|^(?P<kind>(?i:ticket|issue|order|invoice)\b|工单|订单|发票) *#? *(?P<id>(?:[A-Za-z]+-)?\d+)(?= |:|[㐀-鿿])"
)
_OBJECT = re.compile(r"\b(?:project|ticket|issue|order|invoice)\b|项目|订单|发票|工单", re.I)
_EXCLUSIVE = re.compile(
    r"\b(?:only|sole|exclusive|instead|formerly|renamed?|replac(?:e[sd]?|ing))\b|唯一|仅有|取代|替换|改名|更名",
    re.I,
)
_UNSPECIFIED = re.compile(
    r"^(?:这|那|各|所有|其他|全部|当前|之前|上个|下个|我的|我们的|用户的|默认|临时)"
    r"|[和与及或]|^(?:the|my|our|your|his|her|their|a|an|old|new|every|this|that|another|next|current|last|other)$",
    re.I,
)

# A single season qualifies a recurring schedule, not an assertion about a
# replacement season. Retain the literal owner and predicate as a pair.
_SEASONAL_TIME = re.compile(
    r"([㐀-鿿a-z0-9 _-]{2,36}?)([春夏秋冬])(?:季|天)([㐀-鿿]{1,12}?[至到于为])"
    r"((?:[一二三四五六七八九十零两]{1,3}|[01]?\d|2[0-3]|几)点(?:半|[0-5]?\d分)?|(?:[01]?\d|2[0-3]):[0-5]\d)"
)


def seasonal_time(text: str, *, question: bool = False) -> tuple[str, str, str, str] | None:
    """Identify an explicit subject, time field, single season and clock value."""
    if len(text) > 96 or ("季" not in text and "天" not in text):
        return None
    normalized = normalize_alias(text).removesuffix("?") if question else normalize_alias(text).rstrip("。. ")
    if not (match := _SEASONAL_TIME.fullmatch(normalized)):
        return None
    owner, season, field, value = match.groups()
    if (
        (value == "几点") != question
        or _UNSPECIFIED.search(owner)
        or re.search(r"[春夏秋冬改换仅或与及和不]|替代|取代", owner + field)
    ):
        return None
    return owner, field, season, value


def _subject(text: str) -> tuple[str, str] | None:
    if len(text) > 512 or not (match := _SUBJECT.search(text)) or len(_OBJECT.findall(text)) != 1:
        return None
    if _EXCLUSIVE.search(text) or re.match(r"\s*(?:and\b|or\b|[和与及或、/])", text[match.end() :], re.I):
        return None
    if match["kind"]:
        identifier = re.sub(r"(?<!\d)0+(?=\d)", "", normalize_alias(match["id"]))
        return normalize_alias(match["kind"]), identifier
    name = match["project"] or match["named"] or match["han"]
    if _UNSPECIFIED.search(name):
        return None
    return "project", normalize_alias(name)


def different_objects(candidate: Candidate | AtomCard, atom: AtomCard) -> bool:
    """Each assertion and its own quote must independently identify one object."""
    if (
        (after := seasonal_time(candidate.assertion))
        and (before := seasonal_time(atom.assertion))
        and after[:2] == before[:2]
        and after[2] != before[2]
    ):
        return seasonal_time(candidate.verbatim_quote) == after and seasonal_time(atom.verbatim_quote) == before
    new = _subject(candidate.assertion)
    if not new or not (old := _subject(atom.assertion)) or old[0] != new[0] or old == new:
        return False
    return _subject(candidate.verbatim_quote) == new and _subject(atom.verbatim_quote) == old


def different_values(candidate: Candidate, atom: AtomCard, prior: object) -> bool:
    """Detect an identical sentence with only its quoted value changed despite label drift."""
    value = candidate.payload.get("value")
    if not isinstance(value, str) or not isinstance(prior, str) or not value or not prior or value == prior:
        return False
    if max(len(candidate.assertion), len(atom.assertion)) > 512:
        return False
    if value not in candidate.verbatim_quote or prior not in atom.verbatim_quote:
        return False
    new, old = normalize_alias(candidate.assertion), normalize_alias(atom.assertion)
    after, before = normalize_alias(value), normalize_alias(prior)
    if before == after or new.count(after) != 1 or old.count(before) != 1:
        return False
    left, right = new.split(after)
    return bool((left + right).strip(" .。")) and old == left + before + right


_NEGATION = re.compile(
    r"(?:do|does)(?: not|n't) |can't |cannot |never |not |no |disabled?\b|没有|从未|不|没|禁止|禁用|关闭"
)
_POSITIVE = {
    "cannot ": "can ",
    "can't ": "can ",
    "disabled": "enabled",
    "disable": "enable",
    "禁止": "允许",
    "禁用": "启用",
    "关闭": "开启",
}
_FREQUENCY = re.compile(r"\b(?:normally|usually|often|always) | (?:daily|weekly|monthly|yearly|regularly)$")
_CONTRAST = re.compile(r" (?:but not|rather than|instead of|and not) |,(?:而)?(?:只|不|仅)|而(?:非|不是)")


def _negates(claim: str, other: str) -> bool:
    for marker in _NEGATION.finditer(claim):
        before, after = claim[: marker.start()], claim[marker.end() :]
        # Check English word boundaries only at actual hits. This scan runs
        # against up to 200 claims, most of which have no negation at all.
        if marker[0].isascii() and before and (before[-1].isalnum() or before[-1] == "_"):
            continue
        if marker[0].startswith("does"):
            verb, space, tail = after.partition(" ")
            third_person = verb[:-1] + "ies" if verb.endswith("y") else verb + "es"
            if other in (before + verb + "s" + space + tail, before + third_person + space + tail):
                return True
        affirmative = before + _POSITIVE.get(marker[0], "") + after
        if affirmative == other or (marker[0] == "never " and affirmative == _FREQUENCY.sub("", other, count=1)):
            return True
    return False


def _swapped(left: str, right: str) -> bool:
    """A <contrast> B vs B <contrast> A, with the rest of both sentences identical."""
    if len(left) != len(right) or not (marker := _CONTRAST.search(left)):
        return False
    if not (other := _CONTRAST.search(right)) or other[0] != marker[0]:
        return False
    start = 0
    while start < min(marker.start(), other.start()) and left[start] == right[start]:
        start += 1
    a, b = left[start : marker.start()], right[start : other.start()]
    if not a or not b:
        return False
    # A shared verb or a common prefix can appear after the delimiter.
    tail, other_tail = left[marker.end() :], right[other.end() :]
    pos = tail.find(b)
    return pos >= 0 and other_tail == tail[:pos] + a + tail[pos + len(b) :]


def direct_opposition(left: str, right: str) -> bool:
    """Compare normalized *whole* statements, never isolated polarity fragments."""
    if not left or not right or left == right or max(len(left), len(right)) > 512:
        return False
    left = left.rstrip(".。!?").replace("\u2019", "'")
    right = right.rstrip(".。!?").replace("\u2019", "'")
    if not left or not right or left == right or abs(len(left) - len(right)) > 16:
        return False
    return _negates(left, right) or _negates(right, left) or _swapped(left, right)
