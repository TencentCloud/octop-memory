"""Current employment is a time-bound fact about one resolved person.

The caller supplies an authorized identity and the requested local instant.
Never extend that person's history with another entity's first-person claims.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from octop_memory.domain.alias import normalize_alias
from octop_memory.domain.datetime import as_utc
from octop_memory.domain.employment import REFLECTION, ROLE_DAY, ROLE_EXIT, SELF_LABELS, normalize_role, role_claim
from octop_memory.domain.identity import GENERIC_USER_NAMES, UNASSIGNED_ENTITY_ID
from octop_memory.domain.retention import eligible_origins
from octop_memory.domain.role_versions import ended, ended_roles
from octop_memory.pipeline.recall.focus import direct_statement
from octop_memory.types import AtomCard

if TYPE_CHECKING:
    from octop_memory.core import Memory


_INTENT = re.compile(r"职位|职务|岗位|职业|工作|\b(?:title|occupation|role|position)\b", re.I)
_FIELD = r"(?:(?:current|latest|present) )?(?:job title|occupation|job role|job position|professional title)"
_NAME = r"[a-z][a-z'-]*(?: [a-z][a-z'-]*){0,3}"
_ASK = re.compile(
    rf"what(?: is| was|'s) (?:(my|{_NAME}'s) {_FIELD}|(?:the )?{_FIELD} of ({_NAME}))"
    rf"|what (?:job |professional )?(?:position|role) (?:do|does|did) ({_NAME}) (?:currently )?hold"
)
_CN_ASK = re.compile(
    r"(?:请问)?([\u3400-\u9fff]{1,10}?|[a-z][a-z'-]*(?: [a-z][a-z'-]*){0,3})"
    r"(?:的)?(?:(?:当前|目前|现在|最新|现任)(?:的)?)?"
    r"(?:(?:工作)?(?:职位|职务|岗位|职业)(?:是|为|叫)?(?:什么|哪个|啥|什么岗位|什么职位)"
    r"|(?:(?:担任|任|是|做的?是?)什么|在?哪个|何种)(?:职位|职务|岗位|工作))"
)


def role_subject(query: str) -> str | None:
    """Recognize single-person title questions. Leave dates to the query clock."""
    if len(query) > 240 or "@" in query or not _INTENT.search(query):
        return None
    text = normalize_role(query).strip(" ?.。")
    text = ROLE_DAY.sub("@", text)
    text = re.sub(r"(?:\d{4}年)?\d{1,2}月(?:底|末)?", "@", text)
    if text.count("@") > 1:
        return None
    text = re.sub(r"(?:as of |on |截止到?|截至|到|在)?@[, ]*", "", text).strip()
    text = re.sub(r"^(?:现在|目前|当前)", "", text)
    if re.fullmatch(
        r"(?:请)?(?:简述|概述|介绍一下|说说)(?:我|本人)的?(?:当前|目前|现在|现任)的?(?:职位|岗位|职务|职业)", text
    ):
        return "self"
    if re.fullmatch(rf"(?:please )?(?:describe|summarize|tell me) my {_FIELD}", text):
        return "self"
    match = _ASK.fullmatch(text) or _CN_ASK.fullmatch(text)
    if not match:
        return None
    name = next(s for s in match.groups() if s).removesuffix("'s").removesuffix(" currently")
    if name in {"my", "i", "我", "本人"}:
        return "self"
    if name in {"his", "her", "he", "she", "self", "他", "她", "我们", "同事", "朋友"}:
        return None
    if re.search(r"\b(?:and|or|the|my|our)\b|和|与|的|曾经|以前|之前|原来|过去", name):
        return None
    return name


_RECENT_LIMIT = 128
_TITLE_LABEL = re.compile(r"职位|职务|岗位|职业|\b(?:job title|occupation)\b", re.I)
_ROLE_LABELS = ("职位", "职务", "岗位", "职业", "担任", "现任", "调任", "升任", "转任", "晋升", "任命")
_ROLE_ENDS = ("离职", "辞职", "辞去", "卸任", "退休", "被裁", "不再担任")
_ROLE_HISTORY = (
    *_ROLE_LABELS,
    *_ROLE_ENDS,
    "job",
    "occupation",
    "position",
    "role",
    "promoted",
    "promotion",
    "appointed",
    "transitioned",
    "transition",
    "work as",
    "work at",
    "working as",
    "resigned",
    "retired",
    "quit",
    "unemployed",
    "layoff",
    "resignation",
    "laid off",
    "stepped down",
    "no longer",
    "career change",
)


def _recent(memory: Memory, entity_id: str, at: datetime, terms: tuple[str, ...] = ()) -> list[AtomCard]:
    # Empty terms order by time, so an old exact lexical hit cannot crowd out a resignation.
    instant = as_utc(at)
    end = instant + timedelta(microseconds=1) if instant.year < 9999 else None
    recent = memory.search_atom_terms(terms, entity_ids=(entity_id,), end=end, limit=16 if terms else _RECENT_LIMIT)
    if terms or len(recent) < _RECENT_LIMIT:
        return recent
    # A dense unrelated history can push a standing title off the first page.
    # Search older declarations and exits together, never a title in isolation.
    boundary = as_utc(recent[-1].occurred_at) + timedelta(microseconds=1)
    older = memory.search_atom_terms(_ROLE_HISTORY, entity_ids=(entity_id,), end=boundary, limit=33)
    if len(older) <= 32:
        seen = {a.id for a in recent}
        recent.extend(a for a in older if a.id not in seen)
    return recent


_INTRO = re.compile(rf"(?:my (?:full )?name is ({_NAME})|(?:我叫|我的姓名是|我的名字是)([㐀-鿿]{{2,8}}))(?=[,.。!]|$)")


def visible_owner_name(memory: Memory, entity_id: str, name: str, at: datetime) -> bool:
    """Confirm a trusted participant's exact self-introduction, never infer an account from a name."""
    name = normalize_alias(name)
    if not (" " in name or re.fullmatch(r"[㐀-鿿]{2,8}", name)) or memory.match_entity_names((name,)):
        return False
    owners = memory.list_entities(entity_type="User", limit=2)
    if len(owners) != 1 or owners[0].id != entity_id or not owners[0].is_owner:
        return False
    if normalize_alias(owners[0].canonical_name) not in GENERIC_USER_NAMES | {name.split()[0]}:
        return False
    facts = _recent(memory, entity_id, at, ("my name is", "my full name is", "我叫", "我的姓名是", "我的名字是"))
    if len(facts) >= 16:
        return False
    allowed = eligible_origins(memory.backend, facts)
    found = False
    for atom in facts:
        if atom.id not in allowed:
            continue
        matches = [_INTRO.match(normalize_role(s)) for s in (atom.assertion, atom.verbatim_quote)]
        if any(matches):
            if not all(m and (m[1] or m[2]) == name for m in matches):
                return False
            found = True
    return found


_DATED_ROLE = re.compile(
    r"职位|职务|岗位|担任|调任|升任|转任|晋升|任命|\b(?:promoted|appointed|job title|occupation|position)\b", re.I
)
_CAREER_EVENT = re.compile(
    r"未来|将来|即将|下月|下个月|明年|生效|履历|经历|历史|过往|曾经|以前|曾任|变更|变化|调任|升职|晋升|何时|什么时候"
    r"|\b(?:future|upcoming|next|will|effective|career history|previous|past|former|changes?|promotion|when)\b",
    re.I,
)
_NAMED = re.compile(
    rf"(?:{_NAME})(?= (?:will be|was|is|has been) (?:promoted|appointed))"
    r"|[㐀-鿿]{2,8}?(?=(?:的)?(?:职位|岗位|职务)|将于|自\d)"
)


def outside_role_window(atom: AtomCard, query: str, at: datetime) -> bool:
    """Exclude clearly dated inactive roles from ordinary, non-historical injection."""
    if not re.search(r"\d", atom.assertion) or not _DATED_ROLE.search(atom.assertion):
        return False
    if _CAREER_EVENT.search(query) or ROLE_DAY.search(normalize_role(query)):
        return False
    local = at if at.tzinfo else at.replace(tzinfo=UTC)
    spoken = as_utc(atom.occurred_at).astimezone(local.tzinfo)
    text = normalize_role(atom.assertion)
    if not ROLE_DAY.search(text):
        return False
    name = _NAMED.match(text)
    actors = (name[0], *SELF_LABELS) if name else SELF_LABELS
    claim = role_claim(text, actors, spoken, fragment=True)
    if not claim or not claim.title:
        return False
    if claim.start <= local and (not claim.through or claim.through >= local.date()):
        return False
    return claim == role_claim(atom.verbatim_quote, actors, spoken, fragment=True)


def _direct_role(memory: Memory, at: datetime) -> list[AtomCard]:
    """Do not combine unassigned facts into a person's employment history."""
    hits = _recent(memory, UNASSIGNED_ENTITY_ID, at, _ROLE_HISTORY)
    if atom := direct_statement(memory, hits):
        spoken = as_utc(atom.occurred_at).astimezone(at.tzinfo or UTC)
        claim = role_claim(atom.assertion, ("本人", "我", "i", "my"), spoken, fragment=False)
        if (
            claim
            and claim.title
            and _TITLE_LABEL.search(atom.assertion)
            and claim.start <= as_utc(at)
            and (not claim.through or claim.through >= at.date())
            and not ended(memory, atom, at.date())
        ):
            return [atom]
    return []


def current_role(
    memory: Memory, *, subject: str, entity_id: str | None, at: datetime, limit: int, direct_save: bool = False
) -> list[AtomCard]:
    """Return one live, independently corroborated state at the inclusive local cutoff."""
    if entity_id is None:
        return _direct_role(memory, at) if direct_save and subject == "self" and limit > 0 else []
    person = memory.get_entity(entity_id)
    if limit < 1 or person is None or person.entity_type != "Person":
        return []
    name = normalize_alias(person.canonical_name)
    subject = normalize_alias(subject)
    if person.is_owner and len(memory.list_entities(entity_type="User", limit=2)) != 1:
        return []
    if subject == "self" and not person.is_owner:
        return []
    names = {name if subject == "self" else subject}
    if subject != "self":
        hits = memory.match_entity_names((subject,)).get(subject, [])
        if hits:
            if len(hits) != 1 or hits[0].id != entity_id:
                return []
            # A manually registered alias may refer to the canonical name,
            # but never allow the spelling of a namesake to count as proof.
            if name != subject and any(
                a.alias == subject and a.created_by == "user" for a in memory.list_aliases(entity_id=entity_id)
            ):
                canonical = memory.match_entity_names((name,)).get(name, [])
                if len(canonical) == 1 and canonical[0].id == entity_id:
                    names.add(name)
        elif not person.is_owner or not visible_owner_name(memory, entity_id, subject, at):
            return []
    names -= GENERIC_USER_NAMES
    if person.is_owner:
        names.update(SELF_LABELS)
    actors = tuple(sorted(names, key=len, reverse=True))
    candidates: dict[str, tuple[datetime, str]] = {}
    facts: list[AtomCard] = []
    recent = _recent(memory, entity_id, at)
    for index, atom in enumerate(recent):
        spoken = as_utc(atom.occurred_at).astimezone(at.tzinfo or UTC)
        assertion = role_claim(atom.assertion, actors, spoken, fragment=False)
        if assertion is None or assertion.start > as_utc(at):
            continue
        quote = role_claim(atom.verbatim_quote, actors, spoken, fragment=person.is_owner)
        valid = assertion == quote and (assertion.through is None or assertion.through >= at.date())
        if index >= _RECENT_LIMIT:
            # A sparse older search may veto an obsolete title, but only a
            # direct field declaration can itself be offered as the answer.
            valid = valid and all(_TITLE_LABEL.search(s) for s in (atom.assertion, atom.verbatim_quote))
        candidates[atom.id] = (assertion.start, assertion.title if valid else "")
        facts.append(atom)
    if (
        not facts
        and direct_save
        and subject == "self"
        and not any(_DATED_ROLE.search(a.assertion) or ROLE_EXIT.search(normalize_role(a.assertion)) for a in recent)
    ):
        return _direct_role(memory, at)
    allowed = eligible_origins(memory.backend, facts)
    inactive = ended_roles(memory, facts, at.date())
    live = [a for a in facts if a.id in allowed and a.id not in inactive]
    if not live:
        return []
    latest = max(candidates[a.id][0] for a in live)
    winners = [a for a in live if candidates[a.id][0] == latest]
    values = {candidates[a.id][1] for a in winners}
    if len(values) != 1 or "" in values:
        return []
    # Looking back on a promotion is not a second effective date. Prefer its
    # direct announcement only for consecutive, agreeing observations.
    winner = winners[0]
    if person.is_owner and REFLECTION.match(normalize_role(winner.verbatim_quote).removeprefix("i")):
        prior = [a for a in live if candidates[a.id][0] < latest]
        if prior:
            previous = max(candidates[a.id][0] for a in prior)
            group = [a for a in prior if candidates[a.id][0] == previous]
            if any(ROLE_EXIT.search(normalize_role(a.assertion)) for a in group):
                return []
            if (
                len(group) == 1
                and candidates[group[0].id][1].startswith(candidates[winner.id][1] + " at ")
                and "promoted to" in normalize_role(group[0].verbatim_quote)
            ):
                return group
    return [winner]
