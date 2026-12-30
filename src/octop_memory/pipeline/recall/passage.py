"""Find an intact, query-relevant passage of a projected conversation turn."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from heapq import merge

from octop_memory.pipeline.recall.observations import is_observation
from octop_memory.pipeline.recall.parser import reference_spans

# Some hosts show only 200 characters. Leave room for the words around
# the match, while providing more of the surrounding turn to other readers.
_VISIBLE = 200
_LENGTH = 480
_BOUNDARY = re.compile(r"[。\uff01？\n]|[.!?](?=\s)")


def passage_pattern(terms: dict[str, float]) -> re.Pattern[str] | None:
    """Compile the query once for all candidate passages in this request."""
    # Match Han phrases without word boundaries. Latin words must not
    # align to pieces of unrelated longer words such as "port" in "report".
    words = sorted(terms, key=len, reverse=True)
    latin = "|".join(re.escape(word) for word in words if word.isascii())
    han = "|".join(re.escape(word) for word in words if not word.isascii())
    parts = []
    if latin:
        parts.append(rf"(?<![a-z0-9])(?:{latin})(?![a-z0-9])")
    if han:
        parts.append(han)
    return re.compile("|".join(parts), re.I) if parts else None


def window_preview(text: str, pattern: re.Pattern[str] | None) -> str:
    """Bring a late match into the host preview without clipping later evidence."""
    if len(text) <= _VISIBLE or not pattern or "\n…\n" in text or is_observation(text):
        return text
    first = pattern.search(text)
    if not first or first.end() <= _VISIBLE - 24:
        return text
    # Only elide the prefix before the first query term. Preserve the
    # indexed passage's remaining context, including any exact quotation.
    start = max(0, first.start() - 96)
    return "…" + text[start:] if start else text


def _best_span(matches: Iterable[tuple[int, int, str]], weights: dict[str, float], *, named: bool) -> tuple[int, int]:
    """Prefer distinct specific terms that occur in close proximity."""
    # One latest occurrence per term suffices. Repetition cannot boost a span.
    latest: dict[str, int] = {}
    best = (False, 0.0, 0)
    start = end = 0
    for left, right, key in matches:
        latest.pop(key, None)
        latest[key] = left
        while len(latest) > 1 and right - next(iter(latest.values())) > 144:
            del latest[next(iter(latest))]
        first = next(iter(latest.values()))
        if not key and len(latest) == 1:
            continue
        together = named and "" in latest and len(latest) > 1
        score = (together, sum(weights.get(k, 1.0) for k in latest if k), first - right)
        if score > best:
            best = score
            start, end = first, right
    return start, end


def excerpt(
    text: str, weights: dict[str, float], refs: set[str], owner: re.Pattern[str] | None, pattern: re.Pattern[str] | None
) -> str:
    """Keep the strongest match within the host preview and mark omitted text."""
    if len(text) <= _VISIBLE:
        return text
    matches: Iterable[tuple[int, int, str]] = ()
    if refs:
        matches = reference_spans(text, refs)
    elif pattern:
        matches = ((m.start(), m.end(), m[0].lower()) for m in pattern.finditer(text))
    if owner:
        # The same reference can occur under several projects in one turn.
        # An empty key marks the owner, which cannot be a match by itself.
        names = ((m.start(), m.end(), "") for m in owner.finditer(text))
        matches = merge(matches, names)
    first, last = _best_span(matches, weights, named=owner is not None)
    start = 0
    if last > _VISIBLE - 24 and first < last:
        # Start on a nearby sentence or word when possible, never join
        # distant clauses into a new assertion.
        start = min(first, max(0, first - 96, last - (_VISIBLE - 24)))
        for match in _BOUNDARY.finditer(text, start, first):
            start = match.end()
        if start and not text[start - 1].isspace() and not text[start].isspace():
            space = text.find(" ", start, first)
            if space != -1 and space - start < 16:
                start = space + 1
    prefix = "…" if start else ""
    stop = start + _LENGTH - len(prefix)
    suffix = "…" if stop < len(text) else ""
    return prefix + text[start : stop - len(suffix)].strip() + suffix


# These cues apply only to direct questions about a personal event. Keep
# ordinary keyword searches broad so the caller can still inspect the archive.
_ROLES = (
    ("dad", "father", "爸爸", "父亲", "老爸"),
    ("mom", "mother", "mum", "妈妈", "母亲", "老妈"),
    ("sister",),
    ("姐姐",),
    ("妹妹",),
    ("brother",),
    ("哥哥",),
    ("弟弟",),
    ("uncle",),
    ("叔叔",),
    ("舅舅",),
    ("aunt",),
    ("阿姨",),
    ("姑姑",),
    ("manager", "boss", "主管", "老板"),
    ("colleague", "coworker", "同事"),
    ("friend", "朋友"),
    ("mentor", "导师"),
    ("wife", "妻子"),
    ("husband", "丈夫"),
)
_PARTICIPANT = re.compile(
    r"\b(?:did|does|has|will|would|can) (?:my|our) ([a-z]+)\b"
    r"|(?:我的?|我们(?:的)?)([㐀-鿿]{2})(?=让|要|送|给|说|提|推荐|建议|安排|决定|要求|负责|批准|选|买)",
    re.I,
)
_PLACE = re.compile(
    r"\b(?:where|(?:at|in|to|from|on) (?:what|which) [a-z-]+) did (?:i|we) "
    r"([a-z-]+) (?:a|an|the|my|our) (?:(?:new|first|last|old) )?([a-z-]+)\b",
    re.I,
)
_FILLER = {
    "when",
    "where",
    "what",
    "would",
    "which",
    "could",
    "please",
    "have",
    "does",
    "last",
    "first",
    "before",
    "after",
    "让我",
    "我在",
    "了我",
    "送了",
    "给我",
    "推荐",
    "建议",
    "安排",
    "要求",
    "负责",
    "批准",
}


def _form(term: str) -> str:
    # Allow common suffixes (deliver/delivered, ticket/tickets).
    if term.isascii():
        return rf"(?<![a-z]){re.escape(term)}(?:s|ed|d|ing)?(?![a-z])"
    return re.escape(term)


@dataclass(frozen=True)
class PersonalQuestion:
    subject: re.Pattern[str]
    detail: re.Pattern[str]

    def supported(self, passage: str) -> bool:
        return any(
            self.detail.search(sentence, max(0, m.start() - 120), m.end() + 120)
            for sentence in _BOUNDARY.split(passage)
            for m in self.subject.finditer(sentence)
        )


def personal_question(query: str, terms: tuple[str, ...]) -> PersonalQuestion | None:
    """Do not bind a participant or an action to a different event."""
    role = ""
    participant = _PARTICIPANT.search(query)
    place = _PLACE.search(query)
    if participant:
        role = (participant[1] or participant[2]).lower()
        subject = next((names for names in _ROLES if role in names), ())
        if not subject:
            return None
    elif place:
        subject = (place[1].lower(), place[2].lower())
    else:
        return None
    detail = [
        term
        for term in terms
        if term not in subject
        and term not in _FILLER
        and (len(term) >= 4 if term.isascii() else len(term) == 2 and not any(c in term for c in role))
    ]
    if not detail:
        return None
    return PersonalQuestion(
        re.compile("|".join(map(_form, subject)), re.I), re.compile("|".join(map(_form, detail)), re.I)
    )
