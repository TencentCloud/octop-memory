"""Pre-injection suppression — rule-based by default (D44-A).

Drops or downranks snippets that would duplicate information the
host already has. Two scenarios:

1. **Self-duplicate within recall**: two atoms with very similar
   ``assertion`` text — keep the higher-scored one.
2. **Manual document vs atom**: actual session USER.md/MEMORY.md
   snapshots suppress exact duplicate facts. Semantic duplicates
   require a validated audit with the same document revision.

D44-A means we **default to rule-based** similarity:

- Normalised string equality (case + whitespace folded).
- Jaccard similarity over word-tokens with a default ``0.85`` threshold.

The opt-in LLM path is wired but disabled by default; the dogfood
script flips ``--llm-suppress`` to A/B test it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from octop_memory.domain.identity import document_identifies_subject
from octop_memory.domain.retention import MANUAL_DOCUMENTS_RECALL_KEY, manual_documents_revision, normalize_manual_fact
from octop_memory.pipeline.recall.rerank import RankedSnippet

if TYPE_CHECKING:
    from octop_memory.core import Memory
    from octop_memory.types import AtomCard


def manual_recall_policy(memory: Memory) -> dict[str, Any]:
    """Small audit manifest; file contents never need rereading for recall."""
    return dict(json.loads(memory.get_meta(MANUAL_DOCUMENTS_RECALL_KEY) or "{}"))


def duplicates_manual_context(
    memory: Memory, atom: AtomCard, policy: dict[str, Any], context: dict[str, str] | None
) -> bool:
    """Suppress duplicates only against the actual session's document snapshot."""
    if context is None:
        return False
    if (
        policy.get("revision") == manual_documents_revision(context)
        and policy.get("duplicates", {}).get(atom.id) == atom.assertion
    ):
        return True
    normalized = normalize_manual_fact(atom.assertion)
    if not normalized or not any(
        normalized == normalize_manual_fact(line) for body in context.values() for line in body.splitlines()
    ):
        return False
    # Equal first-person statements can belong to two different people.
    return document_identifies_subject(memory, memory.get_entity(atom.entity_id), atom.assertion)


DEFAULT_JACCARD_THRESHOLD = 0.85
"""Two snippets with Jaccard ≥ this are deemed redundant. Tuned high
so we only suppress near-duplicates; lower thresholds drop legitimate
related-but-distinct atoms."""


@dataclass(frozen=True)
class SuppressionResult:
    """Snippets kept and dropped by duplicate suppression.

    Output of :func:`suppress_duplicates`. ``kept`` is the result
    list to pass downstream; ``dropped`` is the suppressed snippets
    (paired with the snippet that beat them) for debug rendering."""

    kept: list[RankedSnippet]
    dropped: list[tuple[RankedSnippet, RankedSnippet]]


_WORD_RE = re.compile(r"[\w\u4e00-\u9fff]+")
_HAN = re.compile(r"[\u4e00-\u9fff]")
_CONTRAST = re.compile(r"\d+(?:[.:-]\d+)*|\b(?:no|not|never|without|cannot|[a-z]+n't)\b|[不无禁止非未没]", re.I)


def _tokenize(text: str) -> set[str]:
    """Coarse tokens for Jaccard similarity.

    Coarse tokeniser for Jaccard. Split on non-word boundaries,
    lowercased, then explode multi-Han runs into single chars so
    Chinese substring overlap is captured."""
    pieces = _WORD_RE.findall(text.lower())
    if text.isascii() or not _HAN.search(text):
        return set(pieces)
    tokens: set[str] = set()
    for piece in pieces:
        # Preserve the original treatment of mixed words such as "v2项目".
        if han := _HAN.findall(piece):
            tokens.update(han)
        else:
            tokens.add(piece)
    return tokens


def jaccard(a: str, b: str) -> float:
    """Word-token Jaccard similarity in ``[0.0, 1.0]``.

    Empty inputs always score 0 — empty == empty makes no sense to
    return 1.0 since "no information" can't duplicate "no information".
    """
    return _similarity(_tokenize(a), _tokenize(b))


def _similarity(ta: set[str], tb: set[str]) -> float:
    if not ta or not tb:
        return 0.0
    inter = len(ta & tb)
    union = len(ta) + len(tb) - inter
    return inter / union if union else 0.0


def same_contrast(a: str, b: str) -> bool:
    """A changed number or a polarity reversal can carry the entire answer."""
    return _CONTRAST.findall(a.lower()) == _CONTRAST.findall(b.lower())


def near_duplicate(a: str, b: str, threshold: float) -> bool:
    return jaccard(a, b) >= threshold and same_contrast(a, b)


def suppress_duplicates(
    ranked: Iterable[RankedSnippet],
    *,
    threshold: float = DEFAULT_JACCARD_THRESHOLD,
    distinct_owners: frozenset[str] = frozenset(),
) -> SuppressionResult:
    """Greedy pass: keep highest-scored, drop later snippets too similar.

    Iterates input in order — caller is responsible for sorting by
    score DESC first (typically reranker → diversifier → suppress).
    Within-call complexity is ``O(n^2)`` on snippet text length but
    n is small (≤ recall limit, typically 5-20) so this is cheap.
    """
    kept: list[RankedSnippet] = []
    kept_tokens: list[set[str]] = []
    dropped: list[tuple[RankedSnippet, RankedSnippet]] = []
    for snippet in ranked:
        loser_for: RankedSnippet | None = None
        tokens = _tokenize(snippet.candidate.text)
        size = len(tokens)
        for prior, prior_tokens in zip(kept, kept_tokens, strict=True):
            # Even a subset scores at most smaller / larger. Use the same
            # division as Jaccard to preserve equality at custom thresholds.
            other = len(prior_tokens)
            if size != other and (size / other if size < other else other / size) < threshold:
                continue
            # Identical values can answer separate parts of a comparison.
            left, right = snippet.candidate.entity_id, prior.candidate.entity_id
            if left != right and left in distinct_owners and right in distinct_owners:
                continue
            if _similarity(tokens, prior_tokens) >= threshold and same_contrast(
                snippet.candidate.text, prior.candidate.text
            ):
                loser_for = prior
                break
        if loser_for is None:
            kept.append(snippet)
            kept_tokens.append(tokens)
        else:
            dropped.append((snippet, loser_for))
    return SuppressionResult(kept=kept, dropped=dropped)


__all__ = [
    "DEFAULT_JACCARD_THRESHOLD",
    "SuppressionResult",
    "jaccard",
    "same_contrast",
    "suppress_duplicates",
]
