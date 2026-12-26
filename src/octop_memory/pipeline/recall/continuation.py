"""Fill unused slots for a two-part question about a named subject's contact."""

from __future__ import annotations

import re
from dataclasses import replace
from datetime import datetime
from typing import TYPE_CHECKING

from octop_memory.domain.alias import normalize_alias
from octop_memory.domain.datetime import as_utc
from octop_memory.domain.identity import HUMAN_TYPES
from octop_memory.pipeline.recall.budget import BudgetState, estimate_tokens
from octop_memory.pipeline.recall.fields import supports_requested_format
from octop_memory.pipeline.recall.multi_source import checked_origins, gather_candidates
from octop_memory.pipeline.recall.names import resolve_mentions
from octop_memory.pipeline.recall.parser import ParsedQuery, tokenize_text, topic_terms
from octop_memory.pipeline.recall.rerank import RankedSnippet, RerankCandidate
from octop_memory.pipeline.recall.scope import PromptScope
from octop_memory.pipeline.recall.suppress import near_duplicate
from octop_memory.pipeline.recall.timeout import Stopwatch

if TYPE_CHECKING:
    from octop_memory.core import Memory

_WHO = re.compile(r"\bwhom?\b|谁|哪一?位", re.I)
_SPLIT = re.compile(
    r"[,，;\uff1b?？、]|\band\b|(?:并且|以及|然后|同时|并)?(?<!其)"
    r"(?=(?:他|她|这位(?:负责人)?|对方|此人)(?:要求|需要|希望|想|要|偏好|喜欢))",
    re.I,
)
_FOLLOW = re.compile(
    r"\b(?:what|where|when|which|how|their|they|his|her)\b|哪|几|什么|怎么|多久|多少|何时|这位|这人", re.I
)
_PERSON = re.compile(r"\b(?:they|them|their|he|him|his|she|her)\b|[他她]|这位|这人|这个人|对方|此人", re.I)
_OTHER = re.compile(
    r"\b(?:my|mine|our|you|your|we|i|someone|another|others?)\b|[我你您]的|我们|你们|其他|其它|以外|另外|别人"
    r"|(?:这位|这个人|[他她]).{0,5}的(?:同事|朋友|家人|老板)"
    r"|\b(?:his|her|their) (?:brother|sister|friend|boss|colleague)\b",
    re.I,
)
_UNCERTAIN = re.compile(
    r"\b(?:not|no|never|neither|may|might|maybe|possibly|formerly|denied|refused|missed|stopped)\b|n['\u2019]t\b"
    r"|尚未|不再|不是|并非|不负责|没有|未曾|可能|或许|以前|曾经|[?？]",
    re.I,
)
# Entity resolution cannot flag an unindexed third party in reported speech.
# Neither hop may infer the speaker's role from someone else's request.
_INDIRECT = re.compile(
    r"\b(?:says?|said|told|heard|reports?|reported|mentions?|mentioned|knows?|knew|"
    r"remembers?|remembered|thinks?|thought|believes?|believed)\b"
    r"|说(?!明)|得知|知道|记得|听闻|听到|转述|提到|告诉|认为|表示",
    re.I,
)
# Do not bring a phone number or a third party's email along with an
# implied person. Contact lookups have their own explicit ownership checks.
_CONTACT = re.compile(r"(?<=\S)@(?=\S)|(?:\d[ ().+-]*){7}")
_SENTENCE_BREAK = re.compile(
    r"[。\uff01？\uff1b;\n]|\.\s+|\b(?:but|however|instead|although|reassigned|handed over)\b"
    r"|但|不过|而是|另由|改由|改为|移交|接替|已转交",
    re.I,
)
_ASSIGNMENT = re.compile(
    r"(?:\s+(?:prepares?|arranges?|handles?|organizes?|organises?|coordinates?|leads?|manages?|"
    r"oversees?|runs?|is (?:responsible for|in charge of))\b|负责|办理|管理|组织|安排|协调|统筹|主持)"
)


def _direct_assignment(text: str, name: str, anchor: str) -> bool:
    """Co-mention alone is insufficient. Require the person to act or to receive the assignment."""
    body = normalize_alias(text).rstrip(".。!\uff01 ")
    if re.search(r"[,，]|原先|原由|原来|拟|准备|计划将|未|不再|曾经|打算|而|接手", body):
        return False
    if body.startswith(name):
        return bool(_ASSIGNMENT.match(body, len(name)))
    if re.search(r"\b(?:prepared|arranged|managed|run|coordinated|handled) by " + re.escape(name) + "$", body):
        return True
    if not body.startswith(anchor):
        return False
    before, _, after = body[len(anchor) :].partition(name)
    if not after:
        return before.endswith(("交给", "托给", "是")) and body.endswith(name)
    return (before.endswith("由") or before in {"委托", "请"}) and after.startswith(
        ("负责", "安排", "协调", "管理", "设计", "保管", "制作", "完成", "担任", "在")
    )


def _requested_object(clause: str, assertion: str) -> bool:
    """Don't let a shared role or file type stand in for a different requested object."""
    match = re.search(
        r"(?:谁负责\s*的?|(?:要求|希望|需要))([\u3400-\u9fff]{2,}?)(?:用什么格式|是什么格式|$)", clause.strip()
    )
    return not match or match[1] in assertion


_WEAK = frozenset(
    {
        "file",
        "files",
        "format",
        "want",
        "wants",
        "like",
        "use",
        "uses",
        "need",
        "needs",
        "文件",
        "格式",
        "要求",
        "希望",
        "使用",
        "这位",
        "这人",
        "什么",
        "这个",
        "这个人",
        "个人",
    }
)


def _supports(terms: set[str], text: str) -> bool:
    """Require a phrase or two words, never a lone generic field label."""
    if (
        len(text) > 1024
        or _CONTACT.search(text)
        or _UNCERTAIN.search(text)
        or _INDIRECT.search(text)
        or _SENTENCE_BREAK.search(text.rstrip(".。!\uff01 "))
    ):
        return False
    matched = terms.intersection(tokenize_text(text)) - _WEAK
    return len(matched) >= 2 or any(re.fullmatch("[㐀-鿿]{2,}", term) for term in matched)


def complete_relation(
    memory: Memory,
    selected: list[RankedSnippet],
    *,
    parsed: ParsedQuery,
    anchor: str,
    participants: tuple[str, ...],
    scope: PromptScope,
    sw: Stopwatch,
    budget: BudgetState,
    cap: int,
    limit: int,
    threshold: float,
    now: datetime,
    manual_context: dict[str, str] | None,
) -> None:
    """Use visible assertions to follow one unambiguous link, never a whole profile."""
    topic = parsed.topic or ""
    if (
        cap < 2
        or len(selected) >= limit
        or (not selected and limit < 2)
        or len(parsed.text) > 512
        or scope.handles
        or scope.products
        or scope.environments
        or scope.properties
        or sw.incomplete
        or sw.expired
    ):
        return
    who = _WHO.search(topic)
    split = _SPLIT.search(topic, who.end()) if who else None
    if not split or not _FOLLOW.search(topic, split.end()):
        return
    first, rest = topic[: split.start()], topic[split.end() :]
    # The router masks names with spaces. The first clause must actually
    # name the anchor. The second must not switch the subject back to it.
    original = normalize_alias(parsed.text)
    if (
        len(original) != len(topic)
        or original[: split.start()] == first
        or original[split.end() :] != rest
        or _INDIRECT.search(first)
        or re.search(r"还有|同事|另外|由[^谁\s]|别人", first)
        or (
            re.search("[他她]|这位|这人|这个人|对方|此人", rest)
            and not re.match(r"\s*(?:[他她](?:要求|需要|希望|想|要|用|偏好|喜欢)|这位|这人|这个人|对方|此人)", rest)
        )
        or _OTHER.search(rest)
        or not _PERSON.search(rest)
    ):
        return
    first_terms = set(topic_terms(replace(parsed, topic=first)))
    detail_terms = set(topic_terms(replace(parsed, topic=rest)))
    if not first_terms or not detail_terms:
        return

    def probe(part: str, owner: str) -> list[RerankCandidate]:
        # Both hops share the original clock, time window, suppression policy
        # and deadline. A second model or raw-history read is never scheduled.
        timer = Stopwatch(total_budget_ms=min(15, sw.remaining_ms))
        hits = gather_candidates(
            memory,
            replace(parsed, topic=part, text=part),
            sources=("atom",),
            entity_anchor_ids=(owner,),
            prompt_scope=scope,
            per_source_limit=6,
            sw=timer,
            manual_context=manual_context,
        )
        if timer.incomplete or timer.expired or sw.expired:
            sw.split("continuation_timeout")
            return []
        sw.split("continuation")
        return [h for h in hits if as_utc(h.occurred_at) <= now]

    # A field requested in the second clause can hide the bridge in the
    # initial search. Restore it only if the pair can actually be completed.
    seeds = [s.candidate for s in selected] if selected else probe(first, anchor)
    # Count competing people before excluding long or uncertain text.
    # Otherwise a second sentence could turn two contacts into one.
    owners = {c.entity_id for c in seeds if c.entity_id and c.entity_id != anchor}
    # The project itself may own the assignment. Never choose between
    # competing assignments or infer an owner from separate project facts.
    for seed in seeds:
        if seed.entity_id == anchor:
            names, _, ambiguous, _ = resolve_mentions(memory, seed.text)
            if ambiguous or sw.expired:
                return
            owners.update(names.keys() - {anchor})
    if len(owners) != 1 or sw.expired:
        return
    owner = next(iter(owners))
    if participants and owner not in participants:
        return
    person = memory.get_entity(owner)
    if not person or person.entity_type not in HUMAN_TYPES:
        return
    for seed in seeds:
        if (
            seed.entity_id not in (anchor, owner)
            or as_utc(seed.occurred_at) > now
            or not _supports(first_terms, seed.text)
            or _WHO.search(seed.text)
        ):
            continue
        names, _, ambiguous, _ = resolve_mentions(memory, seed.text)
        if (
            ambiguous
            or names.keys() != {anchor, owner}
            or not _direct_assignment(seed.text, names[owner], names[anchor])
            or not _requested_object(first, seed.text)
        ):
            continue
        if seed.entity_id == anchor:
            project = memory.get_entity(anchor)
            if len(seeds) != 1 or not project or project.entity_type != "Project":
                continue
        if sw.expired:
            sw.split("continuation_timeout")
            return
        bridge = seed
        break
    else:
        return
    shown = [s.candidate for s in selected] or [bridge]
    room = min(limit - len(shown), cap - sum(c.entity_id == owner for c in shown))
    if room < 1:
        return
    for hit in shown:
        detail_terms.difference_update(tokenize_text(hit.text))
    if not detail_terms:
        return
    hits = probe(rest, owner)
    if sw.incomplete:
        # The FTS reader may still hold the connection. Let the caller
        # revalidate the original selection under the remaining deadline.
        return
    names, _, ambiguous, _ = resolve_mentions(memory, bridge.text)
    if ambiguous or names.keys() != {anchor, owner} or sw.expired:
        hits = []
    pending: list[RerankCandidate] = []
    for hit in hits:
        if (
            hit.entity_id != owner
            or not room
            or not supports_requested_format(rest, hit.text)
            or not _requested_object(rest, hit.text)
        ):
            continue
        if not _supports(detail_terms, hit.text) or any(
            hit.source_id == c.source_id or near_duplicate(hit.text, c.text, threshold) for c in shown
        ):
            continue
        targets, _, ambiguous, _ = resolve_mentions(memory, hit.text)
        if ambiguous or targets.keys() != {owner} or sw.expired:
            continue
        # A substring at position zero may be a different name. A
        # possessive may introduce someone else's request.
        name = targets[owner]
        prefix = re.escape(name) + (r"(?![a-z0-9_]|['\u2019.-]\w)" if name.isascii() else "(?!的)")
        if not re.match(prefix, normalize_alias(hit.text)):
            continue
        additions = [hit] if selected or pending else [bridge, hit]
        if not budget.try_charge("atom", sum(estimate_tokens(c.text.strip()) for c in additions)):
            continue
        pending.extend(additions)
        shown.append(hit)
        detail_terms.difference_update(tokenize_text(hit.text))
        room -= 1

    # A withdrawal may have arrived even during the final alias lookup.
    # Release a new pair together or keep only the still-live initial hits.
    if pending:
        names, _, ambiguous, _ = resolve_mentions(memory, bridge.text)
        person = memory.get_entity(owner)
        if ambiguous or names.keys() != {anchor, owner} or not person or person.entity_type not in HUMAN_TYPES:
            pending.clear()
    allowed = checked_origins(memory, shown)
    if any(c.source_id not in allowed for c in shown):
        selected[:] = [s for s in selected if s.candidate.source_id in allowed]
    elif sw.expired:
        sw.split("continuation_timeout")
    else:
        selected.extend(RankedSnippet(c, 0.0) for c in pending)
