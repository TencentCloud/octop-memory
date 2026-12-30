"""Focus direct permission and seasonal schedule questions on the visible conditions."""

from __future__ import annotations

import re
from collections.abc import Sequence

from octop_memory.domain.alias import normalize_alias
from octop_memory.pipeline.promotion.comparison import seasonal_time
from octop_memory.types import AtomCard

# Small, single-clause predicates. Infer the English subject boundary from
# declarative evidence rather than guessing where a multi-word role ends.
_SUBJECT = r"([㐀-鿿a-z0-9 _-]{2,48}?)"
_ACTION = r"([㐀-鿿]{4,8})"
_ZH_QUESTION = re.compile(_SUBJECT + r"(?:是否可以|能不能|可以|能否|可否)" + _ACTION)
_ZH_RULE = re.compile(_SUBJECT + r"(?:不可以|不能|不得|不允许|可以|允许)" + _ACTION)
_ZH_GRANTEE = re.compile(_SUBJECT + r"(?:(?:仅|只|不)准|(?:仅|只|不)?允许|禁止)([㐀-鿿]{6,18})")
_EN_RULE = re.compile(
    r"([a-z][a-z0-9' -]{0,63}?) (?:cannot|can not|can't|can|may not|may|(?:is|are)(?: not)? allowed to)"
    r" ([a-z]+(?: [a-z]+){1,4})"
)
_QUALIFIED = re.compile(
    r"[和或及并且但再先后仅只才须需若在经时不全任各另除]|其[他它余]|别的|所有|一切|一律|"
    r"\b(?:and|or|but|then|first|only|if|unless|when|with|without|before|after|until|except|not|"
    r"all|any|other|else|anything|everything)\b"
)


def _terms(action: str) -> set[str]:
    # Even partial overlap (same operation or same object) may indicate
    # a useful restriction or alternative. Bias towards keeping it.
    if action.isascii():
        return {word[:3] for word in action.split() if word not in {"a", "an", "the"}}
    return set(action)


def _scoped_object(text: str, actor: str, action: str) -> tuple[str, str] | None:
    """Align 'authority permits role to do X' with 'authority role can do X?'.

    Only compare objects after both grants explicitly bind the same authority,
    role and two-character operation. A bare prohibition has no object to split.
    """
    if not (match := _ZH_GRANTEE.fullmatch(text)):
        return None
    authority, tail = match.groups()
    if not actor.startswith(authority):
        return None
    role = actor[len(authority) :].removeprefix("的")
    if len(role) < 2 or not tail.startswith(role + action[:2]):
        return None
    obj = tail[len(role) + 2 :]
    if not 2 <= len(obj) <= 6 or _QUALIFIED.search(obj):
        return None
    return authority, obj


def permission_ids(query: str, atoms: Sequence[AtomCard]) -> set[str]:
    """Drop only a plain, disjoint rule for the same entity and literal actor.

    Never use quotes or search hints to establish a permission. Preserve
    both polarities of a match, qualified rules and multi-action requests.
    """
    keep = {atom.id for atom in atoms}
    if asked := seasonal_time(query, question=True):
        for atom in atoms:
            if (fact := seasonal_time(atom.assertion)) and fact[:2] == asked[:2] and fact[2] != asked[2]:
                keep.discard(atom.id)
        return keep
    if len(keep) < 2:
        return keep
    question = normalize_alias(query)
    actor, action = "", ""
    if question.startswith(("can ", "may ")) and question.endswith("?"):
        target = question.partition(" ")[2][:-1].strip()
        rule = _EN_RULE
    elif question.endswith(("?", "吗")):
        match = _ZH_QUESTION.fullmatch(question.removesuffix("?").removesuffix("吗"))
        if not match:
            return keep
        actor, action = match.groups()
        if _QUALIFIED.search(action):
            return keep
        target = f"{actor} {action}"
        rule = _ZH_RULE
    else:
        return keep

    anchors: set[tuple[str, str, str, str]] = set()
    alternatives: list[tuple[AtomCard, str, str, str]] = []
    for atom in atoms:
        text = normalize_alias(atom.assertion).removesuffix("。").removesuffix(".")
        if actor and (scoped := _scoped_object(text, actor, action)):
            authority, obj = scoped
            if obj == action[2:]:
                anchors.add((atom.entity_id, authority, actor, obj))
            else:
                alternatives.append((atom, authority, actor, obj))
            continue
        match = rule.fullmatch(text)
        if not match:
            continue
        subject, predicate = match.groups()
        if _QUALIFIED.search(predicate):
            continue
        if f"{subject} {predicate}" == target:
            anchors.add((atom.entity_id, "", subject, predicate))
        else:
            alternatives.append((atom, "", subject, predicate))
    if len(anchors) == 1:
        owner, authority, actor, action = anchors.pop()
        terms = _terms(action)
        for atom, issuer, other_actor, other_action in alternatives:
            if (atom.entity_id, issuer, other_actor) == (owner, authority, actor) and terms.isdisjoint(
                _terms(other_action)
            ):
                keep.discard(atom.id)
    return keep
