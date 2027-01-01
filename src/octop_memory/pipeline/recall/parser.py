"""Query parser — extract entity hints + time hints + topic from raw text (M4.1).

Used by :mod:`octop_memory.pipeline.recall.router` to decide which sources to
hit. Pure-Python heuristics, no LLM.

Coverage:

- **Entity hints** — Match the query against known canonical names and
  aliases via :func:`octop_memory.domain.alias.normalize_alias`
  (lowercased Latin / Han fragments). Multi-word names that appear
  as substrings in the query also count.
- **Time hints** — Recognise both English and Chinese relative time
  expressions ("yesterday", "上次", "上周", "刚才", ISO-8601 dates,
  etc.) and convert them to a ``[start, end]`` UTC window relative
  to a caller-supplied ``now`` so unit tests can pin time.
- **Co-reference markers** — flags like "那个", "this one", "前面那个"
  are surfaced so the router knows to consult the active-entity stack.

The parser is intentionally additive: any query gets at least one
output field set. A query with no hints → ``ParsedQuery(text=...)``
which the router falls back to topical FTS on.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from octop_memory.domain.alias import normalize_alias

# ---------------------------------------------------------------------------
# Public dataclass
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TimeWindow:
    """Half-open ``[start, end)`` window in UTC. Either bound may be ``None``."""

    start: datetime | None
    end: datetime | None
    label: str  # human-readable tag like "yesterday", "last week", or a CJK equivalent


@dataclass(frozen=True)
class ParsedQuery:
    """Structured view of a recall query.

    All fields are optional / additive; a "topical" query with no entity
    or time hints just has ``text`` and empty hint lists.
    """

    text: str
    """The raw query text, stripped of leading / trailing whitespace."""

    entity_hints: tuple[str, ...] = ()
    """Normalized fragments retained for callers inspecting the parsed query."""

    time_window: TimeWindow | None = None
    """If the query mentioned a relative or absolute time, the resolved
    UTC window. ``None`` means no time filter."""

    has_coreference: bool = False
    """``True`` if a pronoun-like marker is present and the router should
    consult the thread active-entity stack."""

    raw_tokens: tuple[str, ...] = field(default_factory=tuple)
    """Lowercased word-tokens (for FTS rendering / debug)."""

    topic: str | None = None
    """Query text with resolved entity mentions removed by the router."""


# ---------------------------------------------------------------------------
# Co-reference markers
# ---------------------------------------------------------------------------

# Chinese markers are matched via substring (Chinese has no word
# breaks); order longer phrases first so debugging output points at
# the most specific marker.
_COREFERENCE_MARKERS_CJK: tuple[str, ...] = (
    "前面那个",
    "刚才那",
    "刚刚那",
    "上次那",
    "那个",
    "这个",
)

# English markers MUST be word-bounded: a substring match on "it"
# flags "github" / "items" and pollutes recall with whatever entity
# happens to sit on top of the thread's active stack.
_COREFERENCE_MARKERS_EN_RE = re.compile(
    r"\b(?:this one|that one|the one|it)\b",
    re.IGNORECASE,
)


# Explicitly dependent questions need a unique current subject. A generic
# "it" in an English sentence remains a weaker, optional cue.
_FOLLOW_UP = re.compile(
    r"它的|其(?:端口|分支|负责人)|同一(?:个)?项目|^那(?!个).{1,48}呢[？?。!\uff01]*$"
    r"|\b(?:the same project|that project's)\b"
    r"|^(?:(?:what|which|who|how|where) (?:about|is|are|owns|manages|handles) |"
    r"(?:show|list|give|check|find|verify|describe)(?: me)? )?its\b"
    r"|^(?:what|which) (?:service |deployment )?(?:port|branch|image|tag|version) does it\b",
    re.I,
)
_LOCAL_ONLY = re.compile(
    r"^(?:请)?(?:只看|只根据|仅根据|仅用|只用)(?:当前|这条|本条|本次)(?:消息|输入|问题|提供的内容)"
    r"|^(?:请)?(?:仅|只)(?:把|将)?(?:这句话|这段话|这段文字|下文|以下内容|以下文字)?(?:翻译|翻成|译成|润色|改写)[^。？！?\n]{0,48}[:：\n]"  # noqa: RUF001
    r"|^(?:please )?(?:just |only )(?:translate|paraphrase|rephrase|rewrite) (?:this|the following)\b"
    r"|^(?:please )?(?:use|consider) only (?:this|the current) (?:message|input)\b",
    re.I,
)


# A turn can state a local value and ask to read that exact value back.
# Do not treat "last time" or a different property as a local restatement.
_INLINE_VALUE = re.compile(
    r"^(?:本轮|本次|当前|这次)(?P<key>[㐀-鿿a-zA-Z0-9_]{2,20})\s*(?:是|为|[:：])"
    r"[^。？\n]{1,80}[。\uff1b\n]\s*(?:请问)?(?P=key)(?:是|为)?(?:什么|多少|哪个|谁)[？?。 ]*$"
)


def needs_subject(query: str) -> bool:
    return bool(_FOLLOW_UP.search(query))


# Only a leading personal subject or possessive can request a person from
# the previous turn. In particular, 其他 and object pronouns in "I asked
# her" must not turn an ordinary topic into a lookup of the last person.
_PERSON_FOLLOW_UP = re.compile(
    r"^(?:请问|那么?)?\s*[他她](?!们|人)"
    r"|^(?:(?:what|which|where|when|why|who|how)(?: [a-z-]+){0,3}? )?"
    r"(?:does|did|is|was|has|had|can|could|will|would) (he|she)\b"
    r"|^(?:(?:what|which|where|who|when|how)(?: is| was| are| were| about|['\u2019]s)? )?(his|her)\b",
    re.I,
)


def person_follow_up_topic(query: str) -> str | None:
    """Strip a singular pronoun for field lookups on an already identified person."""
    match = _PERSON_FOLLOW_UP.match(query)
    if not match:
        return None
    prefix = query[: match.start(match.lastindex or 0)]
    return (prefix + query[match.end() :].lstrip()).strip()


def local_only(query: str) -> bool:
    return bool(_LOCAL_ONLY.search(query) or _INLINE_VALUE.search(query))


def _has_coreference(query: str) -> bool:
    if any(marker in query for marker in _COREFERENCE_MARKERS_CJK):
        return True
    return needs_subject(query) or _COREFERENCE_MARKERS_EN_RE.search(query) is not None


# ---------------------------------------------------------------------------
# Time hint parser
# ---------------------------------------------------------------------------

_ISO_DATE_RE = re.compile(r"(?<![0-9A-Za-z])(\d{4})-(\d{2})-(\d{2})(?![0-9A-Za-z])")
_HAN_DATE_RE = re.compile(r"(?<!\d)(\d{4})年(\d{1,2})月(\d{1,2})[日号]")
_BEFORE_TODAY = re.compile(r"\bbefore today\b|(?:今天|今日)(?:之|以)?前", re.I)
_MONTHS = [
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
]
_MONTH_NUMBERS = {key: i for i, name in enumerate(_MONTHS, 1) for key in (name, name[:3])}
_EN_FULL_DAY = re.compile(r"\b(" + "|".join(_MONTH_NUMBERS) + r")\.?\s+(\d{1,2}),?\s+([12]\d{3})\b", re.I)
_LOCAL_DAY = re.compile(r"(?<!\d)(?:(\d{4})年)?(\d{1,2})月(\d{1,2})[日号]")
_LOCAL_MONTH = re.compile(r"(?<!\d)(?:(\d{4})年)?(\d{1,2})月(?:底|末)?(?!\d)")


def state_instant(query: str, now: datetime) -> datetime | None:
    """Inclusive local end for one state lookup. A day of activity is a different query."""
    local = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    compact = re.sub(r"(?<=[\d年月])\s+(?=[\d年月日号])", "", query)
    days = [*_ISO_DATE_RE.finditer(compact), *_LOCAL_DAY.finditer(compact), *_EN_FULL_DAY.finditer(compact)]
    if len(days) > 1:
        return None
    try:
        if days:
            m = days[0]
            if m.re == _EN_FULL_DAY:
                year, month, day = int(m[3]), _MONTH_NUMBERS[m[1].lower()], int(m[2])
            else:
                year, month, day = int(m[1] or local.year), int(m[2]), int(m[3])
            end = datetime(year, month, day, tzinfo=local.tzinfo) + timedelta(days=1)
        elif token := _LOCAL_MONTH.search(compact):
            first = datetime(int(token[1] or local.year), int(token[2]), 1, tzinfo=local.tzinfo)
            end = (first + timedelta(days=32)).replace(day=1)
            if first <= local < end and not token[0].endswith(("末", "底")):
                return local
        else:
            return local
        return end - timedelta(microseconds=1)
    except (ValueError, OverflowError):
        return None


_MONTH_YEAR = re.compile(
    r"\b(" + "|".join(_MONTH_NUMBERS) + r")\.?,?\s+([12]\d{3})\b|(?<!\d)([12]\d{3})年(1[0-2]|0?[1-9])月",
    re.I,
)


def mentioned_month(query: str, now: datetime) -> TimeWindow | None:
    """A single month is a relevance cue, not proof of an event's recording date."""
    matches = list(_MONTH_YEAR.finditer(query))
    if len(matches) != 1:
        return None
    m = matches[0]
    if re.search(r"\b(?:before|after|since|until)\s*$", query[: m.start()], re.I) or re.match(
        r"(?:之前|之后|以前|以后|以来|前|后)", query[m.end() :]
    ):
        return None
    year = int(m[2] or m[3])
    month = _MONTH_NUMBERS[m[1].lower()] if m[1] else int(m[4])
    local = datetime(year, month, 1, tzinfo=now.tzinfo or UTC)
    end = (local + timedelta(days=32)).replace(day=1)
    return TimeWindow(local.astimezone(UTC), end.astimezone(UTC), "month")


_PREVIOUS_DAY = re.compile(r"\b(?:the )?day before yesterday\b|前天", re.I)


_DAYS = re.compile(
    r"\b(?:last|past|previous)\s+([1-9][0-9]{0,2}|one|two|three|four|five|six|seven|eight|nine|ten)\s+days?\b"
    r"|(?:最近|过去|近)\s*([1-9][0-9]{0,2}|[一二两三四五六七八九十])\s*天",
    re.I,
)
_DAY_NUMBERS = {
    word: value
    for value, word in enumerate(["one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"], 1)
}
_DAY_NUMBERS.update({word: value for value, word in enumerate("一二三四五六七八九十", 1)})
_DAY_NUMBERS["两"] = 2


def _parse_time_window(query: str, *, now: datetime) -> TimeWindow | None:
    """Detect the *first* recognised time hint and return its window.

    We deliberately stop at the first match — chains like "yesterday's
    last-week meeting" are too ambiguous to disambiguate without an LLM.
    """
    # Calendar boundaries are local to the caller. Convert each endpoint
    # separately so a DST transition need not be exactly 24 hours.
    local = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    today = local.replace(hour=0, minute=0, second=0, microsecond=0)
    monday = today - timedelta(days=today.weekday())
    tomorrow = today + timedelta(days=1)

    # "As of" is an upper bound, not a request to find events that
    # happened on the named day. Keep earlier, still-applicable claims.
    if re.search(r"\bas of yesterday\b|(?:截至|截止到?)(?:昨天|昨日)", query, re.I):
        return TimeWindow(None, today.astimezone(UTC), "as_of_day")
    if (
        re.search(r"\bas of\s+(?=[A-Za-z\d])|(?:截至|截止到?)\s*\d", query, re.I)
        and (instant := state_instant(query, local))
        and instant != local
    ):
        compact = re.sub(r"(?<=[\d年月])\s+(?=[\d年月日号])", "", query)
        daily = bool(_ISO_DATE_RE.search(compact) or _LOCAL_DAY.search(compact) or _EN_FULL_DAY.search(compact))
        return TimeWindow(
            None, (instant + timedelta(microseconds=1)).astimezone(UTC), "as_of_day" if daily else "as_of"
        )

    def window(start: datetime, end: datetime, label: str) -> TimeWindow:
        return TimeWindow(start=start.astimezone(UTC), end=end.astimezone(UTC), label=label)

    if days := _DAYS.search(query):
        amount = (days[1] or days[2]).lower()
        count = int(amount) if amount.isdecimal() else _DAY_NUMBERS[amount]
        # A rolling interval ends at the supplied instant, inclusive. Calendar
        # weeks below end at the next local Monday, exclusive.
        instant = local.astimezone(UTC)
        try:
            return window(instant - timedelta(days=count), instant + timedelta(microseconds=1), "past_days")
        except OverflowError:
            return None
    if _BEFORE_TODAY.search(query):
        return TimeWindow(start=None, end=today.astimezone(UTC), label="before_today")
    if _PREVIOUS_DAY.search(query):
        return window(today - timedelta(days=2), today - timedelta(days=1), "day_before_yesterday")
    if re.search(r"\byesterday\b|昨天|昨日", query, re.I):
        return window(today - timedelta(days=1), today, "yesterday")
    if re.search(r"\btoday\b|今天|今日", query, re.I):
        return window(today, tomorrow, "today")
    if re.search(r"\blast weekend\b|上周末|上个周末", query, re.I):
        return window(monday - timedelta(days=2), monday, "last_weekend")
    if re.search(r"\blast week\b|上周|上星期", query, re.I):
        return window(monday - timedelta(days=7), monday, "last_week")
    if re.search(r"\bthis week\b|本周|这周", query, re.I):
        return window(monday, tomorrow, "this_week")
    if re.search(r"\blast month\b|上个月|上月", query, re.I):
        first = today.replace(day=1)
        return window((first - timedelta(days=1)).replace(day=1), first, "last_month")
    if re.search(r"\bthis month\b|本月|这个月", query, re.I):
        return window(today.replace(day=1), tomorrow, "this_month")

    # A named "last time" query refers to the previous occurrence,
    # which can be older than a day.
    if "刚才" in query or "刚刚" in query or ("上次" in query and not topic_terms(ParsedQuery(text=query))):
        return window(local - timedelta(days=1), local, "recent")
    if "前几天" in query:
        return window(today - timedelta(days=3), today, "recent")

    m = _ISO_DATE_RE.search(query) or _HAN_DATE_RE.search(query)
    if m:
        try:
            day = datetime(int(m[1]), int(m[2]), int(m[3]), tzinfo=local.tzinfo)
            return window(day, day + timedelta(days=1), f"day:{m[0]}")
        except (ValueError, OverflowError):
            return None

    return None


# ---------------------------------------------------------------------------
# Entity hint extraction
# ---------------------------------------------------------------------------

# Match Latin words (≥2 chars) and Chinese sequences (≥2 Han chars).
# We deliberately drop length-1 fragments because they create too many
# false positives such as "a", "I", or single Han chars. For Han runs
# we additionally split into bigrams + trigrams so longer phrases like
# multi-word CJK queries yield searchable n-grams
# instead of one giant unsplittable string that matches no atom.
_LATIN_WORD = re.compile(r"[A-Za-z][A-Za-z0-9_-]{1,}")
_HAN_RUN = re.compile(r"[\u4e00-\u9fff]{2,}")


def _han_ngrams(run: str, *, n_min: int = 2, n_max: int = 4) -> list[str]:
    """Yield n-grams of a Han run for FTS-friendly search.

    Generates from longest to shortest (n_max → n_min) so that longer,
    more precise n-grams get lower token_idx values in _word_tokens and
    therefore rank higher in _per_token_atom_search. Shorter n-grams
    (bigrams) are appended last as a broader fallback.

    Example: ``那个项目最近`` → ``[那个项目最, 个项目最近, 那个项目, 个项目最, ..., 那个, 个项, ...]``.
    Caller is responsible for de-duping (we do at the parse-query level).
    """
    out: list[str] = []
    for n in range(n_max, n_min - 1, -1):
        if len(run) < n:
            continue
        for i in range(len(run) - n + 1):
            out.append(run[i : i + n])
    return out


def _word_tokens(query: str) -> tuple[str, ...]:
    """Return word-ish tokens for FTS / hint matching, lowercased.

    Han runs explode into bigrams + trigrams so substring matches work
    against entity names embedded in longer queries. ASCII words are
    returned as-is (lowercased). De-dup preserves first-seen order.
    """
    seen: set[str] = set()
    out: list[str] = []
    for m in _LATIN_WORD.finditer(query):
        t = m.group(0).lower()
        if t not in seen:
            seen.add(t)
            out.append(t)
    for m in _HAN_RUN.finditer(query):
        run = m.group(0)
        # Always include the full run so phrase-level matches still rank
        # high; then add n-grams for substring-level reach.
        if run not in seen:
            seen.add(run)
            out.append(run)
        for ngram in _han_ngrams(run):
            if ngram not in seen:
                seen.add(ngram)
                out.append(ngram)
    return tuple(out)


def tokenize_text(text: str) -> tuple[str, ...]:
    """Coverage terms, including numbers beside punctuation or Han text."""
    text = text or ""
    numbers = re.findall(r"(?<![A-Za-z0-9_])[0-9]+(?![A-Za-z0-9_])", text)
    return tuple(dict.fromkeys((*_word_tokens(text), *numbers)))


def _entity_hints(query: str) -> tuple[str, ...]:
    """Extract candidate entity-name fragments from ``query``.

    Returns a tuple of normalized strings (lowercased Latin, raw Han
    runs). The router feeds these one at a time into the alias table;
    a hit means we've found an entity to anchor recall on.

    NB: only emits the *whole* token forms (no n-grams) so we don't
    spam the alias lookup with low-information bigrams. False positives
    are still OK because ``find_entity_by_alias`` short-circuits on
    no match.
    """
    seen: set[str] = set()
    out: list[str] = []
    for m in _LATIN_WORD.finditer(query):
        norm = normalize_alias(m.group(0))
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    for m in _HAN_RUN.finditer(query):
        norm = normalize_alias(m.group(0))
        if norm and norm not in seen:
            seen.add(norm)
            out.append(norm)
    return tuple(out)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


# Common question scaffolding and broad overview requests carry no subject
# evidence. Dates are handled by the structured time window.
_SCAFFOLD = re.compile(
    r"那个项目|这个项目|前面那个|进度怎么样|进度\s*$|最近怎么样|现在怎么样|怎么样|什么时候|为什么|"
    r"是什么|是多少|什么|哪个|怎么|多少|多久|是否|了吗|聊过|我们|最近|上个月|上月|本月|这个月|上星期|上个周末|上周末|上周|"
    r"昨天|昨日|今天|今日|本周|这周|上次|前几天|刚才|刚刚|进展如何|的|呢|吗|谁|"
    r"\b(?:that project|this project|that one|this one|the one|last weekend|last week|this week|last month|this month|"
    r"yesterday|today|what|which|when|who|how|was|were|is|are|the|it|about)\b",
    re.I,
)


# Keep numeric references intact across Han/Latin boundaries. A bare number
# can be a count or date and must not constrain a general query.
_REFERENCE = re.compile(
    r"(?:#\s*|(?<![a-z0-9_])(?:pr|issue)\s+)([0-9]+)(?![a-z0-9_]|\.[0-9])"
    r"|(?<![a-z0-9_.])v?([0-9]+\.[0-9]+\.[0-9]+(?:-[a-z0-9]+(?:[.-][a-z0-9]+)*)?)(?![a-z0-9_-]|\.[0-9])",
    re.I,
)


def references(text: str) -> tuple[str, ...]:
    """Explicit tickets and three-part releases. A v prefix is optional."""
    return tuple(dict.fromkeys(ticket or version for ticket, version in _REFERENCE.findall(normalize_alias(text))))


def reference_spans(text: str, refs: set[str]) -> Iterator[tuple[int, int, str]]:
    """Return offsets in the original turn, without folding whitespace."""
    for match in _REFERENCE.finditer(text):
        value = (match[1] or match[2]).lower()
        if value in refs:
            yield match.start(), match.end(), value


def reference_terms(refs: tuple[str, ...]) -> tuple[str, ...]:
    """Probe literal identifiers before generic words can fill a bounded FTS pool."""
    return tuple(term for ref in refs[:16] for term in ((ref, "v" + ref) if "." in ref else (ref,)))


_INTERFACE = re.compile(
    r"^(?:(?:i(?: am|'m)|we(?: are|'re))\s+(?:using|working (?:on|in|with))\s+"
    r"[^.!?。\uff01？\n]{1,120}\b(?:app|platform|portal|website|workspace|dashboard)|"
    r"(?:我|我们)(?:正在|目前)?(?:使用|在用)[^.!?。\uff01？\n]{1,50}(?:系统|平台|网站|应用|工作区))"
    r"[.。]\s*(?=\S)",
    re.I,
)


def split_interface(query: str) -> tuple[str, str]:
    """Separate an explicit application introduction from a second sentence."""
    if prefix := _INTERFACE.match(query):
        return query[: prefix.end()], query[prefix.end() :]
    return "", query


def focused_topic(query: str, topic: str | None) -> str | None:
    """Keep a declared workspace for routing, then rank the concrete request."""
    if topic is None:
        return None

    normalized = normalize_alias(query)
    header, _ = split_interface(normalized)
    if not header or len(normalized) != len(topic):
        return topic
    subject = topic[len(header) :]
    return subject if subject.strip() else topic


# Remove low-information English glue only from the lexical subject.
# Preserve the original query for names, semantic recall and explicit
# coverage floors. Never treat negation as a stopword.
_QUESTION_WORDS_TEXT = (
    "a an the am is are was were be been being do did does doing done would could should can shall "
    "will may might must how where when who whom which why what has had having have it this that "
    "these those their his her our he she us him me my mine your yours we i you they them its and "
    "as by in for of or with on at to from into out off than up down about there some any such also "
    "yet then just please here tell give asked ask shared mentioned many much during both ever already "
)
_QUESTION_WORDS = frozenset(_QUESTION_WORDS_TEXT.split())

# Generic predicates can be the whole subject ("What does she like?").
# When specific concepts are present they would compete for the same FTS slots.
_GENERIC_TEXT = (
    "type types kind kinds different multiple thing things times example examples likely usually "
    "go get make got like think recent recently currently ago last first start help previously "
)
_GENERIC = frozenset(_GENERIC_TEXT.split())


def topic_terms(parsed: ParsedQuery) -> tuple[str, ...]:
    text = parsed.topic if parsed.topic is not None else parsed.text
    if parsed.time_window:
        if parsed.time_window.label == "as_of_day":
            text = re.sub(r"(?<=[\d年月])\s+(?=[\d年月日号])", "", text)
            text = _LOCAL_DAY.sub(" ", _EN_FULL_DAY.sub(" ", text))
            text = re.sub(r"(?:截至|截止到?)(?:昨天|昨日)?|\bas of yesterday\b", " ", text, flags=re.I)
        for date_pattern in (
            _ISO_DATE_RE,
            _HAN_DATE_RE,
            _DAYS,
            _BEFORE_TODAY,
            _PREVIOUS_DAY,
        ):
            text = date_pattern.sub(" ", text)
    text = _SCAFFOLD.sub(" ", text)
    terms = tuple(term for term in tokenize_text(text) if term not in _QUESTION_WORDS)
    specific = tuple(term for term in terms if term not in _GENERIC)
    return (specific or terms)[:96]


def parse_query(query: str, *, now: datetime | None = None) -> ParsedQuery:
    """Parse a free-form recall query into a :class:`ParsedQuery`.

    Args:
        query: raw user query.
        now: pin time for tests / determinism. Defaults to ``datetime.now(UTC)``.

    The output is always populated (no exceptions on malformed input);
    the router treats absent fields as "no hint".
    """
    text = (query or "").strip()
    if not text:
        return ParsedQuery(text="")
    cur = now or datetime.now(UTC)
    try:
        window = _parse_time_window(text, now=cur)
    except OverflowError:
        # Calendar arithmetic at the representable datetime boundaries.
        window = None
    return ParsedQuery(
        text=text,
        entity_hints=_entity_hints(text),
        time_window=window,
        has_coreference=_has_coreference(text),
        raw_tokens=_word_tokens(text),
    )


__all__ = ["ParsedQuery", "TimeWindow", "parse_query"]
