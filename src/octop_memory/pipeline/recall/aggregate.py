"""Selection signals for explicit requests to count or compare past events."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

from octop_memory.types import RawEvent

_AGGREGATE = re.compile(
    r"\b(?:how (?:many|much)|in total|total (?:amount|number|cost|time|distance)|combined|altogether|"
    r"difference between|compared (?:with|to))\b|一共|合计|总共|总计|加起来|分别花|相差|几次|多少次",
    re.I,
)
# Count operators and shared units seldom identify which events to combine.
_GENERIC = re.compile(
    r"many|much|total|number|amount|all|altogether|combined|different|more|less|times|we|compared|"
    r"last|past|month|months|week|weeks|days|year|years|recently|"
    r"一共|合计|总共|总计|用了|耗时|分钟|小时|多少|几次|分别|相差"
)
_COST = re.compile(r"\b(?:spen[dt]|paid|pay|costs?|price|expensive|fee|fare|budget)\b|花费|花了|费用|预算|多少钱", re.I)
_MONEY = re.compile(r"[$£€¥￥]\s*\d|\d\s*(?:元|块|美元|英镑|欧元|dollars?\b|pounds?\b|euros?\b|USD\b)", re.I)
_DISTANCE = re.compile(r"\b(?:distance|miles?|kilometers?)\b|里程|距离|公里", re.I)
_LENGTH = re.compile(r"\d[- ]?(?:km|miles?|kilometers?|公里|英里)", re.I)
_DURATION = re.compile(r"\b(?:minutes?|hours?|duration)\b|耗时|分钟|小时", re.I)
_INTERVAL = re.compile(r"\d[- ]?(?:h(?:ou)?rs?|mins?|minutes?|分钟|小时)", re.I)
# Only presence matters. Checking the final numeral before a unit is sufficient
# and avoids retrying every suffix of a long digit sequence with no unit.
_NUMBER = re.compile(r"\d|[一二三四五六七八九十](?:次|个|项|分钟|小时|元)")
_SETTING = re.compile(r"(?:端口号?|版本号?|\b(?:port|version)\b)\s*(?:是|为|is|[=:：])?\s*v?\d+(?:\.\d+)*", re.I)
_CONNECTORS = re.compile(
    r"一共|合计|总共|总计|加起来|分别|相差|多少次|几次|多少|用了|花了|(?<=[㐀-鿿]{2})[和与及](?=[㐀-鿿]{2})"
)
_ESTIMATE_WORDS = (
    "estimate",
    "estimated",
    "estimates",
    "estimating",
    "projected",
    "might",
    "suggested",
    "forecast",
    "forecasts",
    "set aside",
)
_ESTIMATE_HAN = ("估计", "预估", "预计", "估算", "建议", "计划")
_ESTIMATE = re.compile(r"\b(?:" + "|".join(_ESTIMATE_WORDS) + r")\b", re.I)


def _has_estimate(text: str) -> bool:
    if not text.isascii():
        if any(word in text for word in _ESTIMATE_HAN):
            return True
        # Unicode IGNORECASE includes non-ASCII equivalents of ASCII
        # letters. A plain lowercase substring filter could miss them.
        if "\u0130" in text or "\u0131" in text or "\u017f" in text or "\u212a" in text:
            return bool(_ESTIMATE.search(text))
    lower = text.lower()
    return any(word in lower for word in _ESTIMATE_WORDS) and bool(_ESTIMATE.search(text))


def split_subjects(topic: str) -> str:
    """Prevent overlapping Han n-grams across subjects and count operators."""
    return _CONNECTORS.sub(" ", topic)


def term_weight(token: str) -> float:
    return 0.15 if _GENERIC.fullmatch(token) else 1.0


@dataclass(frozen=True)
class AggregateQuery:
    """Shared signals for a question about multiple pieces of evidence."""

    estimates: bool
    units: tuple[re.Pattern[str], ...]

    @staticmethod
    def is_quantity_cue(token: str) -> bool:
        """Look up subjects before the cost, distance and duration cues they have in common."""
        return bool(
            _GENERIC.fullmatch(token)
            or _COST.fullmatch(token)
            or _DISTANCE.fullmatch(token)
            or _DURATION.fullmatch(token)
        )

    def unrelated_setting(self, text: str) -> bool:
        """A port or version alone does not answer a request for measured quantities."""
        if not self.units or not _SETTING.search(text):
            return False
        # Keep mixed statements, including values expressed in a different unit.
        residual = _SETTING.sub(" ", text)
        return not _NUMBER.search(residual) and not re.search(
            r"耗时|时长|花费|免费|半小时|\b(?:took|duration|cost|free|paid|spent|distance)\b", residual, re.I
        )

    def evidence_weight(self, text: str) -> float:
        """Favor direct values. Counting events need not involve explicit numbers."""
        if not self.estimates and _has_estimate(text):
            return 0.6
        # Each unit pattern requires a digit.
        if _NUMBER.search(text):
            return 2.0 if any(unit.search(text) for unit in self.units) else 1.35
        if text.endswith(("?", "？")):
            return 0.5
        return 1.0


def aggregate_query(query: str) -> AggregateQuery | None:
    if not _AGGREGATE.search(query):
        return None
    units = ((_COST, _MONEY), (_DISTANCE, _LENGTH), (_DURATION, _INTERVAL))
    return AggregateQuery(
        estimates=_has_estimate(query),
        units=tuple(unit for cue, unit in units if cue.search(query)),
    )


def spread_evidence(
    events: list[RawEvent],
    scores: Mapping[str, float],
    matched: Mapping[str, list[str]],
    weights: Mapping[str, float],
) -> list[RawEvent]:
    """Discount repeated subjects and sessions without imposing a session cap."""
    covered: set[str] = set()
    sessions: set[str] = set()

    def marginal(event: RawEvent) -> float:
        terms = matched[event.id]
        weight = sum(weights[t] for t in terms)
        overlap = sum(weights[t] for t in terms if t in covered) / weight
        same_session = event.session_id and event.session_id in sessions
        return scores[event.id] * (1 - (0.75 if same_session else 0.4) * overlap)

    # Reorder a bounded head, leaving lower ranks and stable ties intact.
    for i in range(min(8, len(events))):
        best = max(range(i, len(events)), key=lambda k: marginal(events[k]))
        event = events.pop(best)
        events.insert(i, event)
        covered.update(matched[event.id])
        if event.session_id:
            sessions.add(event.session_id)
    return events
