"""Opt-in, evidence-aware allocation for explicit tool searches."""

from __future__ import annotations

import re
import time
from collections import Counter
from dataclasses import dataclass
from itertools import pairwise
from typing import TYPE_CHECKING

from octop_memory.domain.raw_search import WINDOW_CHARS, WINDOW_OVERLAP, focused_excerpt, raw_search_text, windows
from octop_memory.domain.retention import eligible_history, is_runtime_error, withdrawal_target
from octop_memory.pipeline.recall.budget import BudgetState, estimate_tokens
from octop_memory.pipeline.recall.observations import is_observation
from octop_memory.pipeline.recall.parser import ParsedQuery, tokenize_text, topic_terms
from octop_memory.pipeline.recall.rerank import RankedSnippet
from octop_memory.pipeline.recall.suppress import jaccard, manual_recall_policy
from octop_memory.storage.backends import RawWindowIndex
from octop_memory.types import Episode, RawEvent

if TYPE_CHECKING:
    from octop_memory.core import Memory

# Only signals from the request are used. No classifier or additional model call.
_DETAIL = re.compile(
    r"原文|原话|菜单|按钮|选项|字段|界面|命令|名称|具体|精确|逐字|"
    r"\b(?:exact\w*|verbatim|quot\w*|wording|menus?|buttons?|options?|labels?|fields?|"
    r"names?|commands?|dropdown|screen|tabs?|columns?|values?|links?|items?|list)\b",
    re.I,
)
_PROCESS = re.compile(
    r"怎么|如何|步骤|经过|操作|过程|部署|配置|"
    r"\b(?:how (?:did|do|can|was|were|to)|steps?|procedure|workflow|deploy|configure)\b",
    re.I,
)
_HISTORY = re.compile(
    r"以前|原来|当时|曾经|后来|之前|之后|变化|变更|上次|"
    r"\b(?:previous\w*|formerly|earlier|before|after|last time|changed?|history|originally)\b",
    re.I,
)
_SUMMARY = re.compile(r"概览|总结|综述|总览|\b(?:summari[sz]e|summary|overview|recap)\b", re.I)
# Time, first person and procedural wording are each insufficient to open the diary.
_SELF = re.compile(r"我(?!们)|\b(?:i|me|my|mine|myself)\b", re.I)
# In requests such as "show me", the speaker is the recipient, not the subject.
_REQUEST = re.compile(
    r"(?:帮|替|教|给|告诉|提醒)我|我(?:想知道|想了解|想问|想看)|"
    r"\b(?:(?:show|tell|teach|help|remind|give|send|for)\s+me|i (?:want|need|would like) to)\b",
    re.I,
)
_TASK = re.compile(
    r"如何(?:准备|使用|部署|操作|安装)|怎么(?:准备|使用|操作|安装)|项目(?:进度|历史|概览|总结|的进度)|"
    r"步骤|操作流程|操作指南|面试题|使用体验|用户体验|"
    r"\b(?:steps?|procedure|workflow|tutorial|instructions?|user experience|interview questions?|"
    r"project (?:history|overview|summary|progress)|deploy|install|implement|how should i)\b",
    re.I,
)
_FEELING = re.compile(
    r"心情|情绪|感受|感觉如何|感觉怎么样|焦虑|紧张|压力很大|压力大|难过|低落|伤心|生气|沮丧|开心|高兴|兴奋|害怕|担心|不安|疲惫|烦恼|失落|委屈|感到|当时的心态|"
    r"\b(?:felt|feel(?:ing)?s?|mood|emotions?|anxious|anxiety|nervous|worried|stress(?:ed)?|"
    r"sad|upset|angry|happy|excited|frustrated|afraid|overwhelmed|exhausted)\b",
    re.I,
)
_EXPERIENCE = re.compile(
    r"亲历|亲身|经历|遭遇|我(?:昨天|今天|上周|最近|上个月|身上)*发生了什么|我.{0,6}过得|面试|旅行|旅游|出差|生病|住院|毕业|生日|搬家|婚礼|约会|吵架|争吵|矛盾|闹翻|"
    r"\b(?:happened to me|did i go through|my (?:day|week|weekend|life)|personal experience|"
    r"my experiences?|i experienced|interviews?|trips?|vacations?|birthday|wedding|"
    r"graduation|hospital stay|illness|argument with|fight|disagreement)\b",
    re.I,
)
# Exclude literal lookups and technical requests even when the topic names a life event.
_NON_DIARY = re.compile(
    r"原话|原文|逐字|命令|按钮|菜单|字段|路径|界面|参数|代码|脚本|日志|配置|怎么部署|怎么设置|叫什么|几月几|哪一天|如何实现|"
    r"\b(?:verbatim|commands?|buttons?|menus?|fields?|settings?|screens?|parameters?|"
    r"code|scripts?|logs?|configure|how to|how (?:do|can) i (?!feel\b)|what is the name of|what time)\b",
    re.I,
)
_FUNCTION_WORDS = """
a an the or of to with my your his her their we you me it this that are were was is be
which what how when who where can could do does did would should will have has had then
and if into on from at by for about as any all there in during previously before after
please tell give list show names name page value options option menu button field exact
exactly called steps used use using find
我想 想要 什么 哪些 多少 如何 怎么 是否 那个 这个 之前 上次 当时 现在 告诉 我的 一个
"""
_STOP = frozenset(_FUNCTION_WORDS.split())
# Cover overlapping Chinese n-grams from generic, first-person diary prompts.
_DIARY_WORDS = frozenset(["happened", "feel", "felt", "feeling", "mood", "yesterday", "today", "last", "week"]).union(
    tokenize_text("我心情 我的心情 心情不好 我经历了 经历了 我发生了 发生了什么 我感受 我的感受 昨天 今天 事情")
)


def phrases(text: str) -> tuple[str, ...]:
    normalized = text.translate(str.maketrans("\u201c\u201d\u2018\u2019\x60", '"' * 5))
    return tuple(dict.fromkeys(p.strip() for p in re.findall(r'"([^"\n]{2,120})"', normalized) if p.strip()))[:4]


@dataclass(frozen=True)
class Intent:
    targets: tuple[str, ...]
    date_only: bool
    anchors: tuple[str, ...]
    terms: frozenset[str]

    @property
    def episodes(self) -> bool:
        return "episode" in self.targets

    @property
    def summary(self) -> bool:
        return "page_headline" in self.targets


def _targets(parsed: ParsedQuery, anchors: tuple[str, ...]) -> tuple[str, ...]:
    """Preferred order for the first five positions. Only diary intents admit Episodes."""
    text = parsed.text
    # Quoted labels are evidence anchors, not assertions about the person asking.
    subject = text
    for anchor in anchors:
        subject = subject.replace(anchor, " ")
    subject = _REQUEST.sub(" ", subject)
    if _SELF.search(subject) and not (_NON_DIARY.search(subject) or _TASK.search(subject)):
        if _FEELING.search(subject):
            return ("episode", "raw", "episode", "atom", "episode")
        if _EXPERIENCE.search(subject):
            return ("episode", "raw", "atom", "episode", "raw")
    if anchors or _DETAIL.search(text) or (_PROCESS.search(text) and not _SUMMARY.search(text)):
        return ("raw", "atom", "raw", "atom", "raw")
    if _SUMMARY.search(text):
        return ("page_headline", "atom", "raw", "atom", "raw")
    if parsed.time_window or _HISTORY.search(text):
        return ("atom", "raw", "atom", "raw", "raw")
    return ("atom", "atom", "atom", "atom", "raw")


def intent_for(parsed: ParsedQuery) -> Intent:
    text = parsed.text
    anchors = phrases(text)
    tokens = frozenset(tokenize_text(text))
    targets = _targets(parsed, anchors)
    # Only a personal, time-scoped question can use date alone as evidence.
    date_only = bool(
        "episode" in targets and parsed.time_window and not (set(topic_terms(parsed)) - _STOP - _DIARY_WORDS)
    )
    return Intent(targets, date_only, anchors, (tokens - _STOP) or tokens)


def visible_episode(memory: Memory, episode: Episode, scope: frozenset[str]) -> bool:
    """Do not reintroduce hidden evidence through a derived summary."""
    ids = set(episode.raw_event_ids) | {episode.quote_event_id}
    if episode.session_id in scope or ids.intersection(manual_recall_policy(memory).get("demoted_raw_ids", ())):
        return False
    if not episode.quote_event_id or withdrawal_target(episode.summary) or withdrawal_target(episode.verbatim_quote):
        return False
    parents = eligible_history(memory.backend, memory.get_raw_events_by_ids(sorted(ids)))
    return len(parents) == len(ids) and all(
        e.session_id not in scope
        and e.thread_id not in scope
        and not e.payload.get("manual_document_evidence")
        and not e.payload.get("content_redacted")
        and not is_runtime_error(e)
        for e in parents
    )


@dataclass(frozen=True)
class _Match:
    item: RankedSnippet
    terms: frozenset[str]
    anchors: frozenset[str]


def _matches(ranked: list[RankedSnippet], intent: Intent) -> list[_Match]:
    result = []
    for item in ranked:
        c = item.candidate
        if not c.text.strip() or (c.layer == "episode" and not intent.episodes):
            continue
        lower = c.text.casefold()
        terms = intent.terms.intersection(tokenize_text(c.text))
        anchors = frozenset(a for a in intent.anchors if a.casefold() in lower)
        # An Atom may match through an alias or a verified semantic index.
        if c.layer != "atom" and not (
            terms
            or anchors
            or (c.layer == "page_headline" and intent.summary)
            or (c.layer == "episode" and intent.date_only)
        ):
            continue
        result.append(_Match(item, terms, anchors))
    return result


def allocate(
    ranked: list[RankedSnippet],
    intent: Intent,
    *,
    limit: int,
    budget: BudgetState,
    entity_cap: int,
    threshold: float,
) -> list[RankedSnippet]:
    """Protect intent-specific leads, then lend weak slots to stronger evidence."""
    eligible = _matches(ranked, intent)
    selected: list[RankedSnippet] = []
    counts: Counter[str] = Counter()
    covered: set[str] = set()
    quoted: set[str] = set()

    def priority(hit: _Match) -> tuple[bool, float]:
        # Protect the first requested source and its complement. Later slots
        # are soft preferences, so repeated labels cannot monopolize the list.
        position = len(selected)
        target = intent.targets[position] if position < len(intent.targets) else None
        preferred = hit.item.candidate.layer == target
        novel = hit.terms - covered
        score = hit.item.score
        score += 0.65 * (len(novel) + 0.25 * len(hit.terms & covered)) / max(1, len(intent.terms))
        score += 0.55 * len(hit.anchors - quoted) / max(1, len(intent.anchors))
        if preferred:
            score += 0.06
        return preferred and position < 2, score

    while len(selected) < limit:
        for hit in sorted(eligible, key=priority, reverse=True):
            item = hit.item
            c = item.candidate
            if c.layer == "page_headline" and any(x.candidate.layer == c.layer for x in selected):
                continue
            if c.scope_key and counts[c.scope_key] >= entity_cap:
                continue
            if any(
                (c.layer, c.source_id) == (x.candidate.layer, x.candidate.source_id)
                or jaccard(c.text, x.candidate.text) >= threshold
                for x in selected
            ):
                continue
            if not budget.try_charge(
                "page_headline" if c.layer == "page_headline" else "atom", estimate_tokens(c.text.strip())
            ):
                continue
            selected.append(item)
            covered.update(hit.terms)
            quoted.update(hit.anchors)
            if c.scope_key:
                counts[c.scope_key] += 1
            break
        else:
            break
    return selected


def _passage(text: str, spans: list[tuple[int, int]], terms: tuple[str, ...], anchors: tuple[str, ...]) -> str:
    """Keep one passage per event, with its original page title when it fits."""
    if len(text) <= WINDOW_CHARS:
        return text
    candidates = (text[i : i + n] for i, n in spans) if spans[0][1] else (part for _, part in windows(text))

    def relevance(part: str) -> int:
        # Preserve native FTS order among equally well anchored passages.
        lower = part.casefold()
        return sum(t.casefold() in lower for t in anchors or terms[:64])

    best = max(candidates, key=relevance)
    if not is_observation(text) or text.startswith(best):
        return best
    title = text.partition("\n")[0]
    if len(title) > WINDOW_OVERLAP:
        return best
    # Never splice two observations or hide the gap. A header must not
    # displace the terms that caused this observation to be retrieved.
    prefix = title + "\n…\n"
    excerpt = focused_excerpt(best, anchors or terms, WINDOW_CHARS - len(prefix))
    return prefix + excerpt if relevance(excerpt) >= relevance(best) else best


def window_hits(
    memory: Memory, parsed: ParsedQuery, intent: Intent, *, limit: int, deadline: float
) -> list[tuple[RawEvent, str]]:
    """Fetch only bounded passage locations, then rejoin the immutable parents."""
    backend = memory.backend
    if not isinstance(backend, RawWindowIndex):
        return []
    tokens = tokenize_text(parsed.text) or parsed.raw_tokens or (parsed.text,)
    anchors = [p for p in intent.anchors if len(re.findall(r"\w+", p)) > 1] or list(intent.anchors)
    if not anchors and len(tokens) > 6:
        words = re.findall(r"[a-z0-9_-]+", parsed.text.casefold())
        pairs = [(a, b) for a, b in pairwise(words) if a in intent.terms and b in intent.terms]
        anchors = [" ".join(p) for p in sorted(pairs, key=lambda p: -len(p[0]) - len(p[1]))[:4]]
    terms = tuple(t for t in tokens if t in intent.terms) or tokens
    terms = tuple(sorted(terms, key=lambda t: (not any(ch.isdigit() for ch in t), -len(t))))
    limit = min(limit, 24)
    locations: dict[str, list[tuple[int, int]]] = {}
    for group in (anchors, terms[:3], terms[3:6]):
        if not group or time.monotonic() >= deadline:
            continue
        for eid, offset, size in backend.search_raw_windows(group, limit=limit):
            locations.setdefault(eid, []).append((offset, size))
        if locations:
            break
    if not locations or time.monotonic() >= deadline:
        return []
    events = {e.id: e for e in memory.get_raw_events_by_ids(list(locations))}

    def coverage(part: str) -> int:
        lower = part.casefold()
        return sum(t in lower for t in terms[:64])

    hits: list[tuple[RawEvent, str]] = []
    for eid, spans in locations.items():
        event = events.get(eid)
        if (
            not event
            or is_runtime_error(event)
            or event.payload.get("manual_document_evidence")
            or event.payload.get("content_redacted")
        ):
            continue
        text = raw_search_text(event.content)
        hits.append((event, _passage(text, spans, terms, intent.anchors)))
    hits.sort(key=lambda hit: coverage(hit[1]), reverse=True)
    return hits[:limit]
