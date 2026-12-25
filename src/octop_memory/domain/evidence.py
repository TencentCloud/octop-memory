"""Conservative, deterministic checks on one proposed fact and its cited text.

An absent signal is not proof of entailment. Only the primary quote supplies
the facts checked here. Other events can provide context, not a substitute
for a missing quote. Human approvals and direct saves have separate paths.
"""

from __future__ import annotations

import re
import unicodedata

from octop_memory.domain.evidence_values import value_risk
from octop_memory.types import Candidate, RawEvent

EVIDENCE_REVIEW_PREFIX = "evidence review: "

_TYPOGRAPHY = str.maketrans({"\u2018": "'", "\u2019": "'", "“": '"', "”": '"', "。": ".", "、": ","})


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).translate(_TYPOGRAPHY)
    return re.sub(r"\s+", " ", text).strip()


def _literal(text: str) -> str:
    # Permit presentation changes, without losing signs, decimals or units.
    return re.sub(r"\s*([,.:!?;])\s*", r"\1", text).rstrip(".,!?")


_NEGATION = re.compile(
    r"从未|不(?!错|仅|但|过|少|同|断|论|如)|没(?!问题)|(?<![特别识类级区差分离告性辨])别(?!人|的|名)|勿|禁止|拒绝|避免|取消"
    r"|\b(no(?! worries| problem| matter)|not(?! only| wait| believe)|never|without|avoid|"
    r"cannot|dont|wont|isnt|unable)\b"
    r"|n't\b(?! (?:wait|believe)\b)",
    re.I,
)
_LIMITS = (
    re.compile(
        r"暂时?|本次|这次|仅限|仅今天|(?<![优首领祖])先(?!生|前|后|进)|目前|现阶段|"
        r"\b(for now|temporarily|temporary|this time|only for|currently|for the time being|only today)\b",
        re.I,
    ),
    re.compile(r"如果|只有|除非|若|前提是|(?<!even )\b(if|unless|provided that|as long as)\b", re.I),
    re.compile(
        r"可能|也许|大概|或许|考虑|打算|\b(maybe|might|possibly|perhaps|considering|tentative|probably)\b", re.I
    ),
)
_PAST = re.compile(r"以前|曾经|原来|之前|过去|\b(used to|previously|formerly)\b", re.I)
_CURRENT = re.compile(r"现在|改为|改成|如今|改用|改到|\b(now|instead|switched to)\b", re.I)


_CHANGE = re.compile(
    r"(?:从|由)(?P<old>[^,;.!?]{1,48}?)(?:改为|改成|改到|调整为|调整到|换成|换到)"
    r"|\b(?:changed?|moved?|switch(?:ed)?)(?: [a-z]+){0,3} from (?P<previous>[^;!?]{1,48}?) to\b",
    re.I,
)


_STOP_WORDS = frozenset(
    "not never only this the and for that user prefers prefer likes like with has was his her they their "  # noqa: SIM905
    "you your are were have had she what how can will but said just some who about there when would been "
    "could from doing did does him them very all".split()
)


def _terms(text: str) -> set[str]:
    """Look for shared content, ignoring the usual first/third person boilerplate."""
    text = re.sub(r"用户|本人|偏好|喜欢|决定|习惯|自己|选择|现在|之前", " ", text.casefold())
    words = set(re.findall(r"[a-z]{3,}", text)) - _STOP_WORDS
    return words | set(re.findall(r"(?=([\u4e00-\u9fff]{2}))", text))


def _has_han(text: str) -> bool:
    return re.search(r"[\u4e00-\u9fff]", text) is not None


def _quote_risk(raw: str, quote: str) -> str | None:
    if not quote or quote not in raw:
        return "quote_not_found"
    # A substring can manufacture a claim by cutting off a sign, digit or
    # preceding modifier. Consider all occurrences, with bounded lookaround.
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
        if re.search(
            r"(?:不要|不再|不想|不许|不能|不|没|没有|从未|(?<!特)别|勿|禁止|暂时|仅限|这次|可能|也许"
            r"|\bnot|n't|\bnever|\bno(?: longer)?|\bfor now|\bmight|\bmaybe)[, ]*$",
            left,
            re.I,
        ):
            continue
        return None
    return "incomplete_quote"


def _negative_terms(text: str) -> set[str]:
    terms: set[str] = set()
    for clause in re.split(r"[,;.!?]|\bbut\b|但是", text, flags=re.I):
        if match := _NEGATION.search(clause):
            terms.update(_terms(clause[match.end() :]))
    return terms


def _modifier_at_risk(source: str, target: str, rule: re.Pattern[str]) -> bool:
    """Do not project a qualifier from a separate sentence onto the fact."""
    if not rule.search(source) or rule.search(target):
        return False
    # Direct deletion also matters in short clauses ("先不发，等通知")
    # where the object is a single character and cannot form a bigram.
    if _literal(_normalize(rule.sub("", source))) == _literal(target):
        return True
    split = r"[;!?]|\.(?!\d)|\bbut\b|但是|不过"
    if rule is _NEGATION:
        split += r"|,(?!\d)"
    clauses = [part for part in re.split(split, source, flags=re.I) if part.strip()]
    if len(clauses) <= 1:
        return True
    kept = _terms(target)
    independent = {term for part in clauses if not rule.search(part) for term in _terms(part)}
    for part in clauses:
        if match := rule.search(part):
            if rule is _NEGATION:
                stripped = _normalize(rule.sub("", part))
                if len(stripped) >= 2 and _has_han(stripped) and stripped in target:
                    return True
                affected = _terms(part[match.end() :])
            else:
                affected = _terms(part)
            # In a longer passage, a single shared topic word is weak evidence
            # of a reversal. Require overlap with half the shorter phrase.
            shared = (affected - independent) & kept
            if shared and 2 * len(shared) >= min(len(affected), len(kept)):
                return True
    return False


def _assertion_risk(quote: str, assertion: str) -> str | None:
    source, terms = _terms(quote), _terms(assertion)
    # Compare against the new value, even if the old one also occurs in
    # the source. A statement describing both sides can retain both values.
    change = _CHANGE.search(quote)
    current = _CURRENT.search(quote) if _PAST.search(quote) else None
    if (change or current) and not (_PAST.search(assertion) or _CHANGE.search(assertion)):
        if change:
            before = change["old"] or change["previous"]
            after = quote[change.end() :]
        else:
            assert current
            before, after = quote[: current.start()], quote[current.end() :]
        old, new = _terms(before), _terms(after)
        # Shared nouns or adverbs can appear in either clause. For a Chinese
        # correction, also compare distinct objects at the ends of both clauses.
        previous = re.search(r"([\u4e00-\u9fff]{2})[, ]*$", before)
        latest = re.search(r"([\u4e00-\u9fff]{2})[.!? ]*$", after)
        if previous and latest and previous[1] in (old - new) & terms and latest[1] not in terms:
            return "outdated_preference"
        if (terms & (old - new) and not terms & (new - old)) or value_risk(after, assertion):
            return "outdated_preference"
    if risk := value_risk(quote, assertion):
        return risk

    # Lexical alignment cannot judge translations. One source may also be
    # quoted as part of a longer summary containing independent facts.
    if _has_han(quote) != _has_han(assertion) and source.isdisjoint(terms):
        return None
    if len(source) >= 2 and len(terms) >= 2 and source.isdisjoint(terms):
        return "no_shared_terms"
    if _modifier_at_risk(quote, assertion, _NEGATION) or _modifier_at_risk(assertion, quote, _NEGATION):
        return "polarity_changed"
    if _NEGATION.search(quote) and _NEGATION.search(assertion):
        # "coffee, not tea" -> "tea, not coffee": both still contain "not".
        old, new = _negative_terms(quote), _negative_terms(assertion)
        if (old - new) & terms and (new - old) & source:
            return "negation_scope_changed"
    if any(_modifier_at_risk(quote, assertion, rule) for rule in _LIMITS):
        return "qualifier_lost"
    return None


def evidence_risk(candidate: Candidate, event: RawEvent) -> str | None:
    """Return a stable reason for review, never an automatic rejection."""
    if event.id != candidate.quote_event_id or event.id not in candidate.raw_event_ids:
        return "quote_event_mismatch"
    if candidate.payload.get("quote_truncated"):
        return "quote_truncated"
    quote = _normalize(candidate.verbatim_quote)
    assertion = _normalize(candidate.assertion)
    risk = _quote_risk(_literal(_normalize(event.content)), _literal(quote))
    if risk:
        return risk
    if not _literal(assertion):
        return "empty_assertion"
    if _literal(quote) == _literal(assertion):
        return None
    # Host facts are contractually third-person paraphrases at every priority.
    if candidate.importance == "high" and candidate.extractor_version != "host-facts/v2":
        return "high_importance_rewritten"
    return _assertion_risk(quote, assertion)
