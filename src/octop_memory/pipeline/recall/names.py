"""Exact query mentions with token boundaries and longest-name precedence."""

from __future__ import annotations

import re
from collections.abc import Container, Iterable
from typing import TYPE_CHECKING

from octop_memory.domain.alias import normalize_alias
from octop_memory.domain.topics import topic_id

if TYPE_CHECKING:
    from octop_memory.core import Memory
    from octop_memory.types import Entity

# Chinese has no whitespace boundary; a Latin identifier, including a hyphenated
# project name, is indivisible. Multiword names can span whitespace.
_UNIT = re.compile(r"[㐀-鿿]|(?:(?![㐀-鿿])\w)+(?:[-.](?:(?![㐀-鿿])\w)+)*")


def name_spans(text: str) -> Iterable[tuple[int, int, str]]:
    units = list(_UNIT.finditer(text))
    for i, unit in enumerate(units):
        end = unit.start()
        for other in units[i : i + 24]:
            if text[end : other.start()].strip():
                break
            end = other.end()
            yield unit.start(), end, text[unit.start() : end]


def mention_owners(memory: Memory, texts: list[str]) -> dict[str, list[Entity]]:
    keys = {name for text in texts for _, _, name in name_spans(text)}
    # Whole names (also punctuation-bearing or unusually long identifiers).
    keys.update(text for text in texts if text)
    return memory.match_entity_names(tuple(keys))


def mentions(text: str, owners: Container[str]) -> list[tuple[int, int, str]]:
    if text in owners:
        return [(0, len(text), text)]
    hits = sorted((span for span in name_spans(text) if span[2] in owners), key=lambda span: (span[0], -span[1]))
    accepted: list[tuple[int, int, str]] = []
    for span in hits:
        if not accepted or span[0] >= accepted[-1][1]:
            accepted.append(span)
    return accepted


# Keep unfamiliar project identifiers in strongly marked positions.
# Do not infer a project from an arbitrary capitalized word in prose.
_PROJECT_CONTEXT = re.compile(
    r"\b(?:projects?|repos?|repositories|repository|pull requests?|branches|branch|releases?|deployments?|"
    r"runners?|builds?|ports?|budgets?|rollouts?|reviewers?|maintainers?|owners?)\b",
    re.I,
)
_PROJECT_HINT = re.compile(
    r"^(?:(?:请|现在|接下来|再|我们)?(?:切换?到|换到|改问|(?:改|换)(?:看|查|聊))|(?i:switch(?: back)? to ))"
    r"\s*([A-Za-z][A-Za-z0-9_.-]*[A-Za-z0-9_]|[㐀-鿿]{2,8}?(?=的|\s*[,，]\s*(?:它|该项目|这个项目)))"
    r"(?=\s|的|[,，。？\uff01?!.]|$)"
    r"|^(?i:(?:how|what) about (?:the )?)([A-Z][A-Za-z0-9_-]+)"
    r"(?=\s+(?i:deployment|project|port|repo|build|release|rollout)\b)"
    r"|^(?:项目|仓库|[Pp]roject |[Rr]epo )?([A-Za-z][A-Za-z0-9_.-]+?)\s*(?=的|项目|仓库)"
    r"|^([A-Z][a-zA-Z0-9_.-]+|[a-z]+[-_][a-z0-9_-]+)\s+(?=(?:[Pp][Rr]|[Ii]ssue)\s*#?\d|#\d)"
    r"|\b(?:for|of) (?P<suffix>[A-Z][A-Za-z0-9_-]+)\s*[?.!]*$"
    r"|^([㐀-鿿]{2,8})(?=(?:项目|仓库)的)"
)


def project_hint(query: str) -> str | None:
    match = _PROJECT_HINT.search(query)
    if not match or (match["suffix"] and not _PROJECT_CONTEXT.search(query)):
        return None
    key = normalize_alias(next(s for s in match.groups() if s))
    if key in {
        "check",
        "review",
        "open",
        "merge",
        "see",
        "revert",
        "fix",
        "pr",
        "issue",
        "the",
        "api",
        "那个",
        "这个",
        "上述",
        "同一",
        "同一个",
    }:
        return None
    return key


def resolve_topics(memory: Memory, residual: str) -> tuple[dict[str, str], str]:
    """Match active labels only in text left after real subjects were resolved."""
    text = residual.strip()
    if not text:
        return {}, residual
    keys = {name: topic_id(name) for _, _, name in name_spans(text)}
    keys[text] = topic_id(text)
    live = memory.match_topic_ids(tuple(keys.values()))
    if not live:
        return {}, residual
    selected: dict[str, str] = {}
    remaining = list(text)
    for start, end, name in mentions(text, {key for key, tid in keys.items() if tid in live}):
        selected[keys[name]] = name
        remaining[start:end] = " " * (end - start)
    return selected, "".join(remaining)


def resolve_mentions(
    memory: Memory, query: str, *, context_entity_ids: tuple[str, ...] = ()
) -> tuple[dict[str, str], str, tuple[str, ...], bool]:
    """Resolve names, reporting unresolved ambiguity and any use of trusted context.

    A host may identify participants by stored ID. Only an exact, unique
    intersection with an ambiguous name can disambiguate it. A recent
    mention, one much larger profile, or a string in a message cannot.
    """
    text = normalize_alias(query)
    owners = mention_owners(memory, [text])
    labels: dict[str, str] = {}
    residual = list(text)
    ambiguous: list[str] = []
    contextual = False
    context = set(context_entity_ids)
    for start, end, name in mentions(text, owners):
        matches = owners[name]
        if len(matches) > 1 and context:
            matches = [e for e in matches if e.id in context]
            contextual = True
        if len(matches) == 1:
            labels[matches[0].id] = name
        else:
            ambiguous.append(name)
        residual[start:end] = " " * (end - start)
    return labels, "".join(residual), tuple(dict.fromkeys(ambiguous)), contextual
