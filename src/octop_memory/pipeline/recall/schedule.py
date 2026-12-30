"""Resolve a single owner's weekly routine and explicit one-week exceptions.

The calendar week of a relative instruction begins on the local Monday of
the statement, not when an Atom is promoted or a later question is asked.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Literal

from octop_memory.domain.alias import normalize_alias
from octop_memory.domain.datetime import as_utc
from octop_memory.domain.retention import eligible_origins
from octop_memory.types import AtomCard

if TYPE_CHECKING:
    from octop_memory.core import Memory


@dataclass(frozen=True)
class ScheduleQuery:
    activity: str
    week: int | None  # None is an explicit question about the standing routine.


_TERMS = {
    "report": ("周报", "weekly report", "weekly reports"),
    "meeting": ("例会", "weekly meeting", "weekly meetings"),
}
_ACTIVITY = re.compile(r"周报|例会|\bweekly (?:reports?|meetings?)\b", re.I)
_WHEN = re.compile(r"这周|本周|下周|本星期|下星期|\b(?:this|next) week\b", re.I)
_ROUTINE = re.compile(r"默认|通常|平时|固定|每(?=@)|\b(?:normally|usually|by default|every(?= @))\b")
_RESUME = re.compile(r"[,。.] *(?:下周照旧|下周恢复(?:原样)?|back to normal next week|next week as usual)$")
_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_TIME_TERMS = (
    "这周",
    "本周",
    "下周",
    "本星期",
    "下星期",
    "默认",
    "通常",
    "平时",
    "固定",
    "每周",
    "每星期",
    "normally",
    "usually",
    "every",
    "this week",
    "next week",
    "by default",
    *(day + "s" for day in _DAYS),
)
_DAY = re.compile(
    r"(?:(?:周|星期)([一二三四五六日天])|\b(" + "|".join(_DAYS) + r")(s?)\b)"
    r"(?P<time>(?:上午|下午|中午|晚上|早上)?(?:[一二三四五六七八九十两\d]{1,3}点半?|[01]?\d:[0-5]\d|2[0-3]:[0-5]\d)"
    r"| (?:morning|afternoon|evening|at (?:[01]?\d|2[0-3]):[0-5]\d|at (?:1[0-2]|[1-9]) ?[ap]m))?"
)
_WHICH = r"(?:哪天|周几|星期几)"
_ASK = {
    "report": re.compile(
        rf"(?:周报{_WHICH}发(?:送)?|{_WHICH}发(?:送)?周报)"
        r"|(?:when|what day) (?:do i send (?:my|the) weekly report|is (?:my|the) weekly report sent"
        r"|does (?:my|the) weekly report go out)"
    ),
    "meeting": re.compile(
        rf"(?:例会(?:在|是)?{_WHICH}(?:开|举行)?|{_WHICH}开例会)"
        r"|(?:when|what day) is (?:my|the) weekly meeting(?: held)?"
    ),
}
_RULE = {
    "report": re.compile(
        r"(?:周报(?:改到|改为|改成|改?在)?@发(?:送)?|(?:改到|改为|改成|改?在)?@发(?:送)?周报|周报发送日(?:为|是)@)"
        r"|(?:(?:i )?send (?:my|the) weekly reports?|(?:my|the) weekly report (?:is sent|goes out)"
        r"|weekly reports (?:are sent|go out)) (?:on )?@"
    ),
    "meeting": re.compile(
        r"(?:例会(?:改到|改为|改?在|是)?@(?:开|举行)?|@开例会)"
        r"|(?:my|the) weekly meeting (?:is (?:held |moved )?|moves |(?:will take|takes) place )(?:to |on )?@"
    ),
}
_CANCEL = {
    "report": re.compile(
        r"周报(?:不发(?:送)?|取消|暂停发送)|(?:不发|取消)周报"
        r"|(?:my|the) weekly report (?:is cancel(?:l)?ed|will not be sent)|i won't send (?:my|the) weekly report"
    ),
    "meeting": re.compile(r"例会(?:取消|不开|暂停)|取消例会|(?:my|the) weekly meeting is (?:cancel(?:l)?ed|off)"),
}
_Slot = tuple[int, str] | Literal["cancelled", "unresolved"]
_ASSIGNMENT = re.compile(
    r"^(?:周报|例会)(?:@|改|调|推迟|延期|取消|暂停|不发|不开)"
    r"|^(?:my|the) weekly (?:meeting|report) (?:will|is|has|moves?)\b"
)


def _clean(text: str) -> str:
    text = normalize_alias(text)
    if "周" in text or "例会" in text:
        text = text.replace(" ", "")
    return text


def _scope(text: str, *, fact: bool) -> tuple[ScheduleQuery, str] | None:
    """Consume exactly one activity and time scope. Other names or clauses stay unmatched."""
    activities = _ACTIVITY.findall(text)
    if len(activities) != 1:
        return None
    kind = "report" if activities[0] in _TERMS["report"] else "meeting"
    times = _WHEN.findall(text)
    if len(times) == 1 and not _ROUTINE.search(text):
        week = int(times[0].startswith(("下", "next")))
        text = _WHEN.sub("", text)
        if fact:
            text = re.sub(r"临时|暂时|\bonly\b| instead$", "", text)
    elif not times and _ROUTINE.search(text):
        week = None
        text = _ROUTINE.sub("", text)
    else:
        return None
    text = re.sub(r"^(?:我|用户)?的?", "", text.lstrip(", "))
    return ScheduleQuery(kind, week), " ".join(text.split())


def schedule_query(query: str, *, assume_current: bool = False) -> ScheduleQuery | None:
    """Leave named, project, ambiguous and non-calendar requests to ordinary routing."""
    if len(query) > 160 or not _ACTIVITY.search(query):
        return None
    text = _clean(query).removeprefix("请问").rstrip(" ?。")
    if assume_current and not _WHEN.search(text) and not _ROUTINE.search(text):
        text = "this week " + text
    scoped = _scope(text, fact=False)
    if scoped and _ASK[scoped[0].activity].fullmatch(scoped[1]):
        return scoped[0]
    return None


def _statement(text: str) -> tuple[ScheduleQuery, _Slot] | None:
    text = _clean(text).rstrip(" .。")
    if "@" in text:
        return None
    body = _RESUME.sub("", text)
    body = re.sub(r"([本这下]周)(?=[一二三四五六日天])", r"\1周", body)
    days = list(_DAY.finditer(body))
    slot: _Slot = "cancelled"
    if len(days) == 2:
        # An explicit "from A to B" has one destination. Alternatives
        # ("A or B"), conflicting days and ranges remain unresolved.
        previous, destination = days
        before = body[: previous.start()]
        between = body[previous.end() : destination.start()]
        if between in ("改到", "改为", "调整到", "改成", "推迟到", "提前到"):
            body = before.removesuffix("从") + "改到" + body[destination.start() :]
            days = [destination]
        elif before.endswith(" from ") and between == " to ":
            body = before.removesuffix("from ") + "to " + body[destination.start() :]
            days = [destination]
    if days:
        day = days[0]
        weekday = "一二三四五六日".index(day[1].replace("天", "日")) if day[1] else _DAYS.index(day[2])
        slot = (weekday, day["time"] or "")
        body = _DAY.sub("@", body)
        if day[3] and not _ROUTINE.search(body):
            body += " by default"
    scoped = _scope(body, fact=True)
    if not scoped:
        return None
    scope, clause = scoped
    if _RESUME.search(text) and scope.week != 0:
        return None
    if not days and scope.week is not None and _CANCEL[scope.activity].fullmatch(clause):
        return scope, slot
    # An explicit change in venue does not change the stated day.
    clause = re.sub(r", *(?:改为?|转)?(?:线上|线下|远程|现场|online|in person)$", "", clause)
    if len(days) == 1 and _RULE[scope.activity].fullmatch(clause):
        return scope, slot
    # A direct but unclear change (two times, omitted day, ambiguous
    # qualification) must not silently turn into the old standing day.
    if scope.week is not None and "?" not in clause and _ASSIGNMENT.match(clause):
        return scope, "unresolved"
    return None


def _relative_week(atom: AtomCard, at: datetime, offset: int) -> int | None:
    # Promotion dates multi-source facts by their earliest source. Only a
    # single cited statement can anchor a relative instruction here.
    if not atom.quote_event_id or atom.raw_event_ids != [atom.quote_event_id] or at.utcoffset() is None:
        return None
    local = as_utc(atom.occurred_at).astimezone(at.tzinfo)
    monday = at.date() - timedelta(days=at.weekday())
    return (local.date() - monday).days // 7 + offset


_HISTORY = re.compile(
    r"以前|之前|历史|上周|上星期|上次|变化|变更|哪次|何时改|哪周|哪一周|\d+[年月日/-]"
    r"|\b(?:last week|previous|past|history|historical|changes?|changed|which week)\b",
    re.I,
)


def outside_schedule_window(atom: AtomCard, query: str, at: datetime) -> bool:
    """Suppress out-of-week exceptions on ordinary queries; do not rewrite history."""
    if not _WHEN.search(atom.assertion):
        return False
    claim = _statement(atom.assertion)
    if not claim or claim[0].week is None or _HISTORY.search(query):
        return False
    if claim != _statement(atom.verbatim_quote):
        return False
    current = _relative_week(atom, at, claim[0].week)
    if current is None:
        return False
    text = _clean(query)
    if _ROUTINE.search(text):
        return True
    periods = _WHEN.findall(text)
    if len(periods) > 1:
        return False
    requested = 1 if periods and periods[0].startswith(("下", "next")) else 0
    return current != requested


def current_schedule(
    memory: Memory, *, query: ScheduleQuery, entity_id: str, at: datetime, limit: int
) -> list[AtomCard]:
    """Return at most one confirmed instruction, without materializing a new default."""
    if limit <= 0 or at.utcoffset() is None or query.activity not in _TERMS or query.week not in (None, 0, 1):
        return []
    owners = memory.list_entities(entity_type="User", limit=2)
    if len(owners) != 1 or not owners[0].is_owner or owners[0].id != entity_id:
        return []
    instant = as_utc(at)
    end = instant + timedelta(microseconds=1) if instant.year < 9999 else None
    atoms = memory.search_atom_terms(_TERMS[query.activity], entity_ids=(entity_id,), end=end, limit=65)
    if len(atoms) > 64:
        # Generic meeting notes can fill the first page. Every recognized
        # instruction also has a week or routine marker; try that index once.
        atoms = memory.search_atom_terms(_TIME_TERMS, entity_ids=(entity_id,), end=end, limit=65)
        if len(atoms) > 64:
            return []  # A truncated relevance rank cannot rule out a conflict.
    allowed = eligible_origins(memory.backend, atoms)
    defaults: dict[_Slot, AtomCard] = {}
    exceptions: dict[_Slot, AtomCard] = {}
    for atom in atoms:
        if atom.id not in allowed or atom.superseded_by or atom.confidence != "high":
            continue
        if not atom.quote_event_id or atom.quote_event_id not in atom.raw_event_ids:
            continue
        claim = _statement(atom.assertion)
        if not claim or claim[0].activity != query.activity:
            continue
        scope, slot = claim
        if scope.week is not None:
            if query.week is None:
                continue
            week = _relative_week(atom, at, scope.week)
            if week is None:
                return []
            if week != query.week:
                continue
        if slot == "unresolved" or claim != _statement(atom.verbatim_quote):
            return []
        bucket = defaults if scope.week is None else exceptions
        bucket[slot] = atom
    if len(defaults) > 1 or len(exceptions) > 1:
        return []
    return list((exceptions or defaults).values())
