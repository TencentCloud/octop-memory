"""Query-dependent ranking for canonical facts. No I/O or model calls."""

from __future__ import annotations

import itertools
import math
import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from octop_memory.domain.datetime import as_utc
from octop_memory.pipeline.recall.parser import mentioned_month
from octop_memory.types import AtomCard

if TYPE_CHECKING:
    from octop_memory.pipeline.recall.rerank import RerankCandidate

# Strong lexical or semantic support should outweigh the recency of an
# unrelated fact. Broad entity overviews keep their original recency prior.
TOPICAL_WEIGHTS = (0.80, 0.07, 0.05, 0.05, 0.03)
_WORD = re.compile(r"[a-z0-9_]+(?:-[a-z0-9_]+)*")

_MULTI = re.compile(
    r"\b(?:how many|how much|both|total|sum|different|each|all|combined|altogether|between|which of|"
    r"earlier|first|changes?|versus|more recently|compared|last two|times|together|either|compare|in order)\b"
    r"|合计|多少|几次|分别|各自|一共|总共|之间|变化|对比|比较|先后|共同",
    re.I,
)
# Soft tie-breakers. Dates and amounts make a candidate useful for the
# corresponding questions, but their absence is never grounds for rejection.
_VALUE_SIGNALS = (
    (
        re.compile(
            r"\b(?:when|what date|what time|which day|how long|earlier|earliest|first|before|after|since|latest)\b"
            r"|时间|何时|日期|几月|多久|几天|先后|上次",
            re.I,
        ),
        re.compile(
            r"\d{1,4}[/:-]\d{1,2}|\b(?:today|tomorrow|yesterday|ago|since|"
            r"(?:next|last|this|previous) (?:year|day|week|month|weekend)|(?:mon|tues|wednes|thurs|fri|satur|sun)day|"
            r"\d+\s*(?:days?|minutes?|months?|weeks?|years?|hours?))\b|\d+[天日周年月时点]|今天|昨天|上个?[年月周]",
            re.I,
        ),
    ),
    (
        re.compile(
            r"\b(?:how much|how many|how long|total|number of|amount|price|difference|cost|spend|paid)\b"
            r"|合计|一共|总共|多少|几[人个口位台件天月年]|金额|价格|费用",
            re.I,
        ),
        re.compile(
            r"\d|\b(?:one|two|three|four|five|six|seven|eight|nine|ten|half|dozen|hundred|thousand)\b"
            r"|[一二两三四五六七八九十百千万]+(?:元|天|次|个|年|周|小时)",
            re.I,
        ),
    ),
    (
        re.compile(r"\b(?:money|pay|spend|cost|price|paid|spent|save|dollars?)\b|价格|开销|花费|总价|费用", re.I),
        re.compile(r"[$¥￥€£]|\b(?:dollars?|cents?|USD|EUR|GBP)\b|元|块钱", re.I),
    ),
)


def asks_for_multiple(query: str) -> bool:
    return _MULTI.search(query) is not None


# Irregular English forms and common nominalizations that suffix rules miss.
_FAMILIES = (
    "buy bought buying buys",
    "sell sold selling sells",
    "take took taken taking takes",
    "win won winning wins",
    "feel felt feeling feels",
    "meet met meeting meets",
    "speak spoke spoken speaking speaks",
    "eat ate eaten eating eats",
    "write wrote written writing writes",
    "choose chose chosen chooses choosing",
    "paint painting paintings painted paints",
    "think thoughts thought thinking thinks",
    "spend spent spending spends",
    "pay paid paying pays",
    "build built building builds",
    "learn learnt learned learning learns",
    "teach taught teaching teaches",
    "find found finding finds",
    "wear wore worn wears wearing",
    "send sent sending sends",
    "lose lost losing loses",
    "run ran running runs",
    "drink drank drunk drinking drinks",
    "leave left leaves leaving",
    "bring brought bringing brings",
    "read reading reads",
    "drive drove driven driving drives",
    "plan planned plans planning",
    "lead led leading leads",
    "fly flew flown flying flies",
    "move moved moving moves",
    "recommend recommended recommendation recommendations recommends",
    "advise advice advised advising advises",
)
_IRREGULAR = {word: tuple(family.split()) for family in _FAMILIES for word in family.split()}


def _forms(term: str) -> tuple[str, ...]:
    """Small inflection families. Keep IDs, code, numbers and Han terms exact."""
    if term in _IRREGULAR:
        return _IRREGULAR[term]
    if len(term) < 4 or not (term.isascii() and term.isalpha()):
        return (term,)
    if term.endswith("ies") and len(term) > 4:
        return term, term[:-3] + "y"
    if term.endswith("s") and not term.endswith(("ss", "us", "is")):
        extra = (term[:-2],) if term.endswith(("ses", "xes", "zes", "ches", "shes")) else ()
        return term, term[:-1], *extra
    if term.endswith("ing") and len(term) > 5:
        base = term[:-3]
    elif term.endswith("ed") and len(term) > 4:
        base = term[:-2]
    else:
        suffix = "es" if term.endswith(("s", "x", "z", "ch", "sh")) else "s"
        plural = term[:-1] + "ies" if term.endswith("y") else term + suffix
        stem = term[:-1] if term.endswith("e") else term
        return term, plural, stem + "ed", stem + "ing"
    extra = (base[:-1],) if base[-1] == base[-2] else ()
    return term, base, base + "e", *extra


def expanded_terms(terms: tuple[str, ...]) -> tuple[str, ...]:
    """All original terms take precedence over variants within the SQL bound."""
    expanded = dict.fromkeys(terms[:96])
    # Give contiguous hits a phrase vote as well as the isolated word hits.
    for first, second in itertools.pairwise(terms):
        if len(expanded) >= 96:
            return tuple(expanded)
        if first.isascii() and first.isalpha() and second.isascii() and second.isalpha():
            expanded[f"{first} {second}"] = None
    for term in terms:
        for variant in _forms(term):
            if len(expanded) >= 96:
                return tuple(expanded)
            expanded[variant] = None
    return tuple(expanded)


def _rank_vote(rank: int | None) -> float:
    return 0.0 if rank is None else 5.0 / (5.0 + rank)


def _matches(atom: AtomCard, groups: list[frozenset[str]], *, visible_only: bool = False) -> set[int]:
    body = atom.assertion if visible_only else " ".join((atom.assertion, atom.verbatim_quote, *atom.search_terms))
    text = body.lower()
    words = set(_WORD.findall(text))
    return {
        i
        for i, group in enumerate(groups)
        if not group.isdisjoint(words) or any(not term.isascii() and term in text for term in group)
    }


def matches_topic(atom: AtomCard, terms: tuple[str, ...], *, visible_only: bool = False) -> bool:
    return bool(_matches(atom, [frozenset(_forms(term)) for term in terms], visible_only=visible_only))


def apply_relevance(
    candidates: Sequence[RerankCandidate], terms: tuple[str, ...], query: str, *, now: datetime | None = None
) -> None:
    """Fuse ranks on a common scale and count each query concept only once.

    IDF is local to the admitted pool. No corpus scan or stored statistics
    are needed. Absent expansions have neither a vote nor a penalty.
    """
    groups = list(dict.fromkeys(frozenset(_forms(term)) for term in terms[:96]))
    matched = [_matches(c.raw_payload, groups) if isinstance(c.raw_payload, AtomCard) else set() for c in candidates]
    dfs = [sum(i in hits for hits in matched) for i in range(len(groups))]
    idfs = [1.0 + math.log((1.0 + len(candidates)) / (1.0 + df)) if df else 0.0 for df in dfs]
    total = sum(idfs)
    hybrid = any(c.vector_rank is not None for c in candidates)
    aggregate = hybrid and asks_for_multiple(query)
    signals = [value for question, value in _VALUE_SIGNALS if question.search(query)]
    month = mentioned_month(query, now or datetime.now(UTC))
    for c, hits in zip(candidates, matched, strict=True):
        if aggregate and hits and isinstance(c.raw_payload, AtomCard):
            c.visible_terms = frozenset(_matches(c.raw_payload, groups, visible_only=True))
        lexical = _rank_vote(c.lexical_rank)
        semantic = _rank_vote(c.vector_rank)
        coverage = sum(idfs[i] for i in hits) / total if total else 0.0
        lexical_score = 0.5 * lexical + 0.5 * coverage if total else lexical
        score = 0.55 * lexical_score + 0.45 * semantic if hybrid else lexical_score
        support = sum(bool(pattern.search(c.text)) for pattern in signals)
        score = min(1.0, score + 0.075 * support)
        if month and month.start and month.end:
            # Statements can be reported after the event. Prefer the cited
            # month, give the following week partial credit and keep older
            # evidence eligible. Do not substitute ingestion time for a date.
            stamp = as_utc(c.occurred_at)
            proximity = 1.0 if month.start <= stamp < month.end else 0.0
            if month.end <= stamp < month.end + timedelta(days=7):
                proximity = 0.5
            score = 0.7 * score + 0.3 * proximity
        c.retrieval_score = score
