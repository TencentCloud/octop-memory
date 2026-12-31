"""Source integrity for automatic writes. Entailment belongs to the extractor."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from typing import Any

from octop_memory.domain.evidence_values import value_risk
from octop_memory.types import Candidate, RawEvent

EVIDENCE_REVIEW_PREFIX = "evidence review: "
QUOTE_LIMIT = 200

_TYPOGRAPHY = str.maketrans({"\u2018": "'", "\u2019": "'", "“": '"', "”": '"', "。": ".", "、": ","})

# Match a complete rule, including its actor and operation. A prohibition
# elsewhere in the message is not evidence about an unrelated operation.
_CLAUSE = re.compile(r"[.,;!?]+|但是?|然而|\b(?:but|however)\b")
_PERMISSION = re.compile(
    r"(?P<deny>严禁|禁止|不允许|不可以|不可|不得|不能|不准|不许|无权|请勿|切勿|不要"
    r"|\b(?:(?:do|does)(?: not|n't) allow|(?:is|are) not (?:allowed|permitted)(?: to)?"
    r"|(?:is|are) (?:forbidden|prohibited|banned)(?: to| from)?|forbids?|prohibits?"
    r"|cannot|can not|can't|may not|must not|mustn't|do not|don't|no(?= [a-z]+ing\b))\b)"
    r"|允许|可以|准许|有权|必须|\b(?:(?:is|are) (?:allowed|permitted)(?: to)?|allows?|permits?|can|may|must)\b"
)
_APPROVAL = re.compile(
    r"(?:仅|只有)?(?:未经|未获|经|获得|取得)[㐀-鿿]{0,6}?(?:批准|许可|审批|授权|同意)(?:后)?(?:才|方)?"
    r"|\b(?:only )?(?:with|without|after|before) (?:prior )?(?:approval|consent|permission|authorization)\b"
)


def _rule(clause: str) -> tuple[str, int, str] | None:
    """Return the literal operation, direction and optional approval condition."""
    text = clause.strip().casefold()
    if not text or len(text) > 512:
        return None
    conditions = _APPROVAL.findall(text)
    if len(conditions) > 1:
        return None
    if conditions:
        text = _APPROVAL.sub("", text).strip()
    direction = 0
    if marker := _PERMISSION.search(text):
        before, after = text[: marker.start()].rstrip(), text[marker.end() :].lstrip()
        # Decline to assign a direction to multiple modals or a double negative.
        if (
            _PERMISSION.search(after)
            or before.endswith(("不", "不是", "并非", "没有", "未", "not", "never"))
            or after.startswith(("不", "没有", "not ", "never "))
        ):
            return None
        direction = -1 if marker["deny"] else 1
        text = (before + (" " if marker[0].isascii() else "") + after).strip()
    # A locative can precede or follow the modal. Never discard the place
    # itself, a named actor, or any part of the action to obtain a match.
    action = text.removeprefix("请").removeprefix("在").removeprefix("please ").removeprefix("you ")
    return (action, direction, conditions[0] if conditions else "") if action else None


def _permission_changed(raw: str, quote: str, assertion: str) -> bool:
    if raw == assertion:
        return False
    # A short quote may omit the modal. Restore only the containing clause
    # of a unique occurrence, never a restriction from an adjacent claim.
    start = raw.find(quote)
    end = start + len(quote)
    if start >= 0 and raw.find(quote, start + 1) < 0:
        left = _CLAUSE.split(raw[max(0, start - 128) : start])[-1]
        right = _CLAUSE.split(raw[end : end + 128], maxsplit=1)[0]
        quote = left + quote + right
    if quote == assertion or not _PERMISSION.search(quote.casefold()):
        return False
    targets = [_rule(part) for part in _CLAUSE.split(assertion)]
    for part in _CLAUSE.split(quote):
        if not (source := _rule(part)):
            continue
        action, polarity, condition = source
        for target in targets:
            if not target or target[0] != action or (target[2] and target[2] != condition):
                continue
            if (polarity < 0 <= target[1]) or (polarity > 0 > target[1]) or (condition and not target[2]):
                return True
    return False


def _literal(text: str) -> str:
    # Preserve signs, decimal marks and word boundaries.
    text = unicodedata.normalize("NFKC", text).translate(_TYPOGRAPHY)
    text = re.sub(r"\s+", " ", text).strip()
    return re.sub(r"\s*([,.:!?;])\s*", r"\1", text).rstrip(".,!?")


def quote_span(raw: str, quote: str) -> dict[str, Any] | None:
    """Bind a long excerpt to the batch, without persisting a second raw copy."""
    start = raw.find(quote)
    if start < 0:
        return None
    return {"start": start, "end": start + len(quote), "sha256": hashlib.sha256(quote.encode()).hexdigest()}


def _source_quote(candidate: Candidate, raw: str) -> str | None:
    preview = candidate.verbatim_quote
    if not candidate.payload.get("quote_truncated"):
        # Earlier extractors kept only the first 200 characters. Recover the
        # full text only if the assertion itself is an exact raw passage.
        if len(preview) == QUOTE_LIMIT and candidate.assertion.startswith(preview) and candidate.assertion in raw:
            return candidate.assertion
        return preview
    span = candidate.payload.get("quote_span")
    if not isinstance(span, dict):
        return None
    start, end = span.get("start"), span.get("end")
    if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(raw):
        return None
    quote = raw[start:end]
    if len(quote) <= QUOTE_LIMIT or quote[:QUOTE_LIMIT] != preview:
        return None
    return quote if hashlib.sha256(quote.encode()).hexdigest() == span.get("sha256") else None


def _quote_risk(raw: str, quote: str) -> str | None:
    if not quote or quote not in raw:
        return "quote_not_found"
    # Reject a partial word, signed amount or decimal. Never infer which
    # noun a negation applies to from the words next to this excerpt.
    for match in re.finditer(re.escape(quote), raw):
        left = raw[max(0, match.start() - 32) : match.start()]
        right = raw[match.end() : match.end() + 2]
        if re.search(r"[a-zA-Z]$", left) and re.match(r"[a-zA-Z]", quote):
            continue
        if quote[0] in "$¥€£" and re.search(r"(?<!\d)[\-\u2212] *$", left):
            continue
        if quote[0].isdigit() and re.search(r"[\d.+\-\u2212]$|\d,$", left):
            continue
        if quote[-1].isdigit() and re.match(r"\d|[.,]\d|%", right):
            continue
        return None
    return "incomplete_quote"


def _requires_quoted_value(version: str) -> bool:
    """Generic v3+ proposals carry literal values. Other protocols have their own checks."""
    return re.match(r"v(?:[3-9]|[1-9][0-9]+)(?:\.|$)", version) is not None


def evidence_risk(candidate: Candidate, event: RawEvent) -> str | None:
    """Return a stable reason for review, never an automatic rejection."""
    if event.id != candidate.quote_event_id or event.id not in candidate.raw_event_ids:
        return "quote_event_mismatch"
    quote = _source_quote(candidate, event.content)
    if quote is None:
        return "quote_truncated"
    raw, excerpt, claim = _literal(event.content), _literal(quote), _literal(candidate.assertion)
    if risk := _quote_risk(raw, excerpt):
        return risk
    if not claim:
        return "empty_assertion"
    # Only new generic extractions set this bit. Historical suggestions
    # and host-facts proposals use different review semantics.
    if candidate.payload.get("model_deferred") is True:
        return "model_deferred"
    value = candidate.payload.get("value")
    if (
        value
        and _requires_quoted_value(candidate.extractor_version)
        and (not isinstance(value, str) or value not in quote)
    ):
        return "unquoted_value"
    if len(set(candidate.raw_event_ids)) == 1 and (risk := value_risk(quote, candidate.assertion)):
        return risk
    if event.event_type == "user_message" and _permission_changed(raw, excerpt, claim):
        return "permission_changed"
    return None
