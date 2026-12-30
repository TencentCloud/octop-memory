"""Rank archived accessibility snapshots for an explicit tool lookup only."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass

from octop_memory.domain.datetime import as_utc
from octop_memory.pipeline.recall.parser import parse_query, split_interface, topic_terms
from octop_memory.types import RawEvent

# A root line and a control on the next line are structural evidence. A
# sentence mentioning a website alone is still ordinary conversation.
_ROOT = re.compile(
    r"^\s*(?:\[\d+\]\s*)?RootWebArea\b[^\n]{0,512}\n\s*"
    r"(?:\[\d+\]\s*\w|(?:link|heading|button|navigation|textbox|region|StaticText)\b)",
    re.I,
)
_CONTEXT = re.compile(
    r"^((?:I am|I'm|We are) (?:using|working (?:on|in|with)) [^.!?\n]{1,90}?"
    r"\b(?:website|dashboard|portal|app|platform|workspace))\s+(?:and|while|on|to)\s+(.+)",
    re.I | re.S,
)
_PRODUCT = re.compile(
    r"(?:(?i:\b(?:our|the|in|using|with|my))\s+|使用|在用)"
    r"([A-Z][A-Za-z0-9_.-]{1,40})(?:\s+(?i:app|website|portal|workspace)\b|(?:的)?(?:系统|平台|网站|工作区))"
)
_FAMILIES = (
    re.compile(r"\b(?:admin(?:istration|istrative|istrator)?|back ?office|control panel)\b|后台|管理面板", re.I),
    re.compile(r"\b(?:forums?|social network|discussion board|upvotes?|downvotes?|community)\b|论坛|社区", re.I),
    re.compile(r"\b(?:shopping|my cart|e-?commerce|basket|shop|store logo|checkout)\b|电商|商城|购物车", re.I),
)
_QUOTED = re.compile(r"""["\x60“]([^"\x60”\n]{2,68})["\x60”]""")
_CONTROL_WORDS = (
    "page pages new currently inside list menu screen find complete final answer show button buttons form forms "
    "options option tab displayed dropdown portal application want terms turn right left top bottom please follow "
    "user website click clicking clicks select selected view details label labels name available field fields "
    "heading shown section using choose below number first last open set enter create see different many next "
    "following directly 系统 页面 点击 按钮 选择 选项"
)
_GENERIC = frozenset(_CONTROL_WORDS.split())
_NODE = re.compile(r"\[\d+\](?=\s+\w)")


def is_observation(text: str) -> bool:
    return _ROOT.match(text, 0, 1024) is not None


def _family(text: str) -> int | None:
    # Navigation is usually more specific than an isolated word in the body.
    return next((i for i, pattern in enumerate(_FAMILIES) if pattern.search(text)), None)


def _positions(term: str, text: str) -> Iterator[int]:
    """Bound repeated interface chrome, using exact terms without a dynamic regex."""
    start = 0
    for _ in range(12):
        pos = text.find(term, start)
        if pos < 0:
            break
        start = pos + len(term)
        if term.isascii() and (
            (pos > 0 and text[pos - 1].isascii() and text[pos - 1].isalnum())
            or (start < len(text) and text[start].isascii() and text[start].isalnum())
        ):
            continue
        yield pos


@dataclass(frozen=True)
class ScreenQuery:
    family: int | None
    product: str | None
    weights: dict[str, float]

    @classmethod
    def parse(cls, query: str) -> ScreenQuery | None:
        header, body = split_interface(query)
        if not header:
            context = _CONTEXT.match(query)
            if not context:
                return None
            header, body = context.groups()
        focus = re.split(r"[?？]|\n\n", body[:680], maxsplit=1)[0]
        labels = dict.fromkeys(
            p.lower().strip()
            for p in _QUOTED.findall(focus)
            if len(p.split()) <= 7 and "\x00" not in p and re.search(r"\w\w", p)
        )
        words = [
            w for w in topic_terms(parse_query(focus)) if 1 < len(w) <= 58 and w not in _GENERIC and not w.isdigit()
        ]
        # Prefer quoted labels to general page language. Only ordinary search
        # phrases are sent to the index, never raw FTS syntax.
        terms = list(dict.fromkeys([*labels, *words]))[:14]
        if not terms:
            return None
        weights = {w: (2.8 if w in labels else 1.0) * (1 + min(0.65, len(w) / 26)) for w in terms}
        product = _PRODUCT.search(header)
        name = product[1].lower() if product and not _family_word(product[1]) else None
        return cls(_family(header), name, weights)

    def permits(self, text: str) -> bool:
        """A missing or filtered observation must not widen a named lookup."""
        navigation = text[:2800]
        if self.family is not None and _family(navigation) not in (self.family, None):
            return False
        return not self.product or next(_positions(self.product, navigation.lower()), None) is not None

    def _span(self, text: str, length: int) -> tuple[float, str]:
        folded = text.lower()
        title = folded[:512].partition("\n")[0]
        matches = sorted((p, t) for t in self.weights for p in _positions(t, folded))
        if not matches:
            return 0.0, ""
        # Reward a cluster of distinct controls. Repeated navigation never
        # increases its vote. Keep an unmodified contiguous source excerpt.
        latest: dict[str, int] = {}
        best, start = 0.0, 0
        for pos, term in matches:
            latest[term] = pos
            active = [t for t, p in latest.items() if pos - p <= max(0, length - 132)]
            score = sum(self.weights[t] for t in active)
            if score > best:
                best = score
                first = min(latest[t] for t in active)
                start = max(0, min(first - 64, len(text) - length))
        title_vote = sum(weight for t, weight in self.weights.items() if t in title)
        coverage = sum(self.weights[t] for t in latest)
        return best + 0.75 * title_vote + 0.17 * coverage, text[start : start + length]

    def select(
        self,
        events: dict[str, RawEvent],
        texts: dict[str, str],
        ranks: dict[str, dict[str, int]],
        *,
        limit: int,
        length: int,
    ) -> list[tuple[RawEvent, str]]:
        candidates: list[tuple[float, str, str, str]] = []
        for key, text in texts.items():
            if not is_observation(text):
                continue
            family = _family(text[:2800])
            score, snippet = self._span(text, length)
            if not snippet:
                continue
            score += 0.28 * sum(6 / (6 + rank) for rank in ranks[key].values())
            if self.family is not None and family == self.family:
                score += 4.0
            candidates.append((score, as_utc(events[key].timestamp).isoformat(), key, snippet))

        seen: set[str] = set()
        out: list[tuple[RawEvent, str]] = []
        for _, _, key, snippet in sorted(candidates, reverse=True):
            # Node IDs change on each capture. Keep prices, dates and other actual values.
            signature = " ".join(_NODE.sub("", snippet).split())
            if signature in seen:
                continue
            seen.add(signature)
            out.append((events[key], snippet))
            if len(out) >= limit:
                break
        return out


def _family_word(word: str) -> bool:
    return _family(word) is not None or word.lower() in {"custom", "web", "company", "mobile", "desktop"}
