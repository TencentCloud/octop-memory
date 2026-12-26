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


def evidence_risk(candidate: Candidate, event: RawEvent) -> str | None:
    """Return a stable reason for review, never an automatic rejection."""
    if event.id != candidate.quote_event_id or event.id not in candidate.raw_event_ids:
        return "quote_event_mismatch"
    quote = _source_quote(candidate, event.content)
    if quote is None:
        return "quote_truncated"
    if risk := _quote_risk(_literal(event.content), _literal(quote)):
        return risk
    if not _literal(candidate.assertion):
        return "empty_assertion"
    # Only new generic extractions set this bit. Historical suggestions
    # and host-facts proposals use different review semantics.
    if candidate.payload.get("model_deferred") is True:
        return "model_deferred"
    value = candidate.payload.get("value")
    if candidate.extractor_version == "v3.0" and value and (not isinstance(value, str) or value not in quote):
        return "unquoted_value"
    if len(set(candidate.raw_event_ids)) == 1:
        return value_risk(quote, candidate.assertion)
    return None
