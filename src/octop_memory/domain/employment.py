"""Dated employment statements shared by review and point-in-time recall."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime

from octop_memory.domain.alias import normalize_alias

ROLE_DAY = re.compile(
    r"(?<!\d)(?:\d{4}-\d{2}-\d{2}|(?:\d{4}年)?\d{1,2}月\d{1,2}[日号]"
    r"|[a-z]{3,9} \d{1,2},? \d{4})(?!\d)"
)

SELF_LABELS = ("我", "用户", "本人", "i", "my", "user", "the user")


def normalize_role(text: str) -> str:
    return re.sub(r"(?<=[\d㐀-鿿]) +(?=[\d㐀-鿿])", "", normalize_alias(text).replace("\u2019", "'"))


ROLE_EXIT = re.compile(
    r"离职|辞职|辞去|卸任|退休|被裁|不再担任"
    r"|\b(?:resigned|retired|laid off|unemployed|stepped down|(?:quit|lost|left) (?:my|the) (?:job|role)"
    r"|no longer (?:employed|works? (?:as|at|for)|serves? as))\b"
)
_BEFORE_EXIT = re.compile(
    r"(?:今天|昨天|上周|最近|目前|刚刚|已经|已|正式|刚)*"
    r"|(?:'ve |'m |'s | )(?:(?:just|recently|finally|officially|now|was|am|is|got|been|has|have|will|be) )*"
)
_UNCERTAIN = re.compile(
    r"[?\"“”]|可能|打算|计划|假如|如果|希望|并未|没有|暂未|尚未|不是|曾经|以前|原来|取消|拒绝|据说|曾任"
    r"|\b(?:if|maybe|might|could|would|not|never|hope|wish|want|expect|plan|considering|declined|"
    r"former|previously|was working|was serving|applying|hypothetical|offered|claimed|rumor|"
    r"example|joke|game|fictional)\b"
)
_CN_FIELD = r"(?:工作)?(?:职位|职务|岗位|职业)"
_CN_ROLE = re.compile(
    r"(?:的)?(?:当前|目前|现在|正式|刚刚|已经|已)?(?:的)?"
    rf"(?:{_CN_FIELD}(?:是|为|变更?为|调整为|: ?)"
    rf"|(?:{_CN_FIELD})?(?:从|由)(?P<previous>[㐀-鿿]{{1,15}}?)(?:调任|升任|转任|晋升为|变更?为|调整为)"
    r"|担任|现任|调任|升任|转任|晋升为|被任命为)(?P<title>[㐀-鿿a-z][㐀-鿿a-z -]{0,30})$"
)
REFLECTION = re.compile(
    r"^(?:'ve |'m | )(?:(?:have|has|been|really) )*"
    r"(?:reflecting on|excited about|thrilled about|feeling (?:quite )?[a-z]+ (?:with|about)) "
    r"(?:my|their) (?:recent )?"
    r"(?=transition to |promotion to |new role as )"
)
_EMPLOYED = re.compile(
    r"^(i|user|the user) (?:am|is) (?:currently )?employed(?:,? (?:working )?in [^.!?]{1,80})?\. (?=\1 )"
)
_EN_FIELD = r"(?:current |new )?(?:job title|(?:job )?position|occupation)"
_EN_ROLE = re.compile(
    r"(?:'s |'ve |'m | )?(?:(?:recently|just|now|currently|officially|finally|was|am|is|got|been|has|have|will|be) )*"
    rf"(?:{_EN_FIELD}(?: is | will be |: ?)|(?:{_EN_FIELD} (?:changes|will change)|promoted)"
    r"(?: from (?P<previous>[^,.!?]{1,60}))? to |"
    r"promotion to |appointed (?:as )?|"
    r"(?:work|working|serve|serving|employed|hired)(?: at (?P<org>[^,.!?]{1,72}))? as |"
    r"(?:transition(?:ed)?|moved)(?: from (?P<origin>[^,.!?]{1,72}?))? to (?:[^,.!?]{1,72} as |(?=(?:a|an|the) ))|"
    r"(?:in )?(?:a |my |the )?new role as |(?:secured|started) a new position in )"
    r"(?:(?:the|a|an) )?(?P<title>[a-z][a-z'& -]{0,96})$"
)


def _day(token: str, spoken: datetime) -> datetime:
    if "月" in token:
        parts = [int(s) for s in re.findall(r"\d+", token)]
        year, month, day = parts if len(parts) == 3 else [spoken.year, *parts]
        return datetime(year, month, day, tzinfo=spoken.tzinfo)
    if token[0].isdigit():
        return datetime.fromisoformat(token).replace(tzinfo=spoken.tzinfo)
    fmt = "%b" if len(token.split(maxsplit=1)[0]) == 3 else "%B"
    return datetime.strptime(token.replace(",", ""), fmt + " %d %Y").replace(tzinfo=spoken.tzinfo)


@dataclass(frozen=True, slots=True)
class RoleClaim:
    """Compare the resulting appointment. Review separately verifies the evidence for a transition."""

    start: datetime
    title: str
    through: date | None = None
    previous: str | None = field(default=None, compare=False)
    explicit_start: bool = field(default=False, compare=False)


def role_claim(text: str, actors: tuple[str, ...], spoken: datetime, *, fragment: bool) -> RoleClaim | None:
    """Separate an announcement date from the effective date. Empty value means employment ended."""
    text = normalize_role(text).strip(" !。.")
    if not text or _UNCERTAIN.search(text):
        return None
    if "i" in actors and re.search(r"\bmy (?:recent )?(?:layoff|resignation|career change)\b", text):
        return RoleClaim(spoken, "")  # Employment changed but no new title is established.
    text = _EMPLOYED.sub("", text)
    text = re.sub(r"^i(?:'m| am) (?:excited|happy|pleased) to (?:share|announce) that (?=i[' ])", "", text)
    if ROLE_EXIT.search(text):
        # An introductory time phrase does not change the speaker. The
        # following actor and its direct predicate must still be explicit.
        text = re.sub(r"^(?:昨天|上周|上个月|最近|(?:yesterday|recently|last (?:week|month|year))\b),? *", "", text)
    # Drop only the date of an explicit announcement, never a competing effective date.
    text = re.sub(r"^(?:\d{4}年)?\d{1,2}月\d{1,2}日(?=.{0,10}宣布)", "", text)
    actor = next(
        (a for a in actors if text.startswith(a) and (not a.isascii() or text[len(a) :].startswith((" ", "'")))), None
    )
    if actor is not None:
        text = text[len(actor) :]
    elif not fragment:
        return None
    if "宣布" in text:
        text = re.sub(r"^(?:在.{1,14}日)?宣布,?", "", text)
    matches = list(ROLE_DAY.finditer(text))
    if len(matches) > 1 or (not matches and re.search(r"将|下月|明年|\b(?:will|next|tomorrow)\b", text)):
        return None
    start = spoken
    through = None
    if matches:
        if re.search(r"[。!?]|\.\s", text[: matches[0].start()]):
            return None  # An unrelated sentence's date cannot establish a role boundary.
        try:
            start = _day(matches[0][0], spoken)
        except ValueError:
            return None
        if start.date() < spoken.date() and re.search(r"将|\bwill\b", text):
            return None
        text = ROLE_DAY.sub("@", text)
        if re.search(r"至@| through @", text):
            through, start = start.date(), spoken
            text = re.sub(r"至@| through @", "", text)
        text = re.sub(r"(?:将)?(?:从|于|自|在)?@(?:起|开始)?| (?:effective|starting|on|as of) @", "", text)
    if exit_match := ROLE_EXIT.search(text):
        # A possessive can introduce a different person ("my colleague
        # retired"). Only a direct predicate can end this person's role.
        return RoleClaim(start, "") if _BEFORE_EXIT.fullmatch(text[: exit_match.start()]) else None
    text = re.sub(r"\b(inc|ltd|co|corp)\.(?= as )", r"\1", text)
    text = re.split(r"[,!.。]| and (?=has |is |how )", text, maxsplit=1)[0]
    text = REFLECTION.sub("", text)
    explicit_start = bool(matches) and through is None
    if match := _CN_ROLE.fullmatch(text):
        return RoleClaim(start, match["title"].strip(), through, match["previous"], explicit_start)
    if not (match := _EN_ROLE.fullmatch(text)):
        return None
    value = match["title"].strip()
    if value.endswith(" role"):
        return None  # A move to a field or kind of work does not give a new job title.
    previous = match["previous"] or match["origin"]
    if previous:
        previous = re.sub(r"^(?:the|a|an) ", "", previous.strip())
    title = value + (" at " + match["org"] if match["org"] else "")
    return RoleClaim(start, title, through, previous, explicit_start)
