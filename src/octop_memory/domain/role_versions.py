"""Preserve a verified older appointment only until an approved change takes effect."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from datetime import date

from octop_memory.domain.datetime import as_utc
from octop_memory.domain.employment import ROLE_DAY, SELF_LABELS, RoleClaim, normalize_role, role_claim
from octop_memory.domain.identity import transcript_speaker
from octop_memory.domain.proposals import property_key
from octop_memory.types import AtomCard, Candidate, RawEvent

_JOB_CUE = re.compile(
    r"职位|职务|岗位|职业|担任|现任|任命|调任|升任|转任|晋升"
    r"|\b(?:job title|job position|occupation|promoted|appointed|new role as)\b",
    re.I,
)
_ROLE = re.compile(_JOB_CUE.pattern + r"|\bposition\b", re.I)
_CORRECTION = re.compile(
    r"更正|纠正|记错|说错|写错|一直是|误会|不对|纠错|"
    r"\b(?:correct(?:ion)?|wrong|mistake|instead|always been|misspoke|actually)\b",
    re.I,
)


def cutoff_key(atom_id: str) -> str:
    return "role_until/v1/" + hashlib.sha256(atom_id.encode()).hexdigest()


def ended(source: object, atom: AtomCard, day: date) -> bool:
    """An earlier role stays ended even if the newer evidence is withdrawn."""
    if not _ROLE.search(atom.assertion) or not hasattr(source, "get_meta"):
        return False
    cutoff = source.get_meta(cutoff_key(atom.id))
    return bool(cutoff and day.isoformat() >= cutoff)


def ended_roles(source: object, atoms: Iterable[AtomCard], day: date) -> set[str]:
    """One scoped lookup per stage, with no cross-request cache of mutable cutoffs."""
    rows = [a for a in atoms if _ROLE.search(a.assertion)]
    if not rows:
        return set()
    backend = getattr(source, "backend", source)
    read = getattr(backend, "role_cutoffs", None)
    if read is None:
        return {a.id for a in rows if ended(source, a, day)}
    ids = {cutoff_key(a.id): a.id for a in rows}
    at = day.isoformat()
    return {ids[k] for k, cutoff in read(list(ids)).items() if k in ids and cutoff and at >= cutoff}


def dated_role_change(candidate: Candidate) -> bool:
    if not (
        candidate.extractor_version.startswith("v")
        and candidate.subject_is_owner
        and candidate.candidate_type == "Fact"
        and candidate.payload.get("relation") == "change"
    ):
        return False
    texts = candidate.assertion, candidate.verbatim_quote
    # A bare English "position" can describe a ranking or a location.
    # Require job context before changing its ordinary review path.
    key = property_key(candidate.payload)
    work = key and (key[0] in {"work", "career", "employment", "工作", "职业"} or _JOB_CUE.fullmatch(key[1]))
    cue = _ROLE if work else _JOB_CUE
    return any(cue.search(s) for s in texts) and any(ROLE_DAY.search(normalize_role(s)) for s in texts)


def _appointment(candidate: Candidate, event: RawEvent) -> RoleClaim | None:
    """The quote may omit the speaker, but cannot introduce a different appointment."""
    if (
        event.event_type != "user_message"
        or event.payload.get("role", "user") != "user"
        or ("speaker" in event.payload and (transcript_speaker(event) or {}).get("role") != "owner")
        or candidate.verbatim_quote not in event.content
    ):
        return None
    spoken = as_utc(event.timestamp)
    source = role_claim(event.content, SELF_LABELS, spoken, fragment=False)
    if not source or not source.title or not source.explicit_start:
        return None
    for text, fragment in ((candidate.assertion, False), (candidate.verbatim_quote, True)):
        claim = role_claim(text, SELF_LABELS, spoken, fragment=fragment)
        if not claim or claim != source or not claim.explicit_start or claim.previous not in (None, source.previous):
            return None
    return source


def _change(candidate: Candidate, event: RawEvent | None, *, approving: bool) -> RoleClaim | None:
    if not dated_role_change(candidate) or (event and _CORRECTION.search(event.content)):
        return None
    change = _appointment(candidate, event) if event else None
    if approving and not change:
        raise ValueError("the full source does not confirm this role or its effective date")
    return change


def effective_day(candidate: Candidate, event: RawEvent | None, *, approving: bool = False) -> date | None:
    """Use the announced date only when the full statement supports the same change."""
    change = _change(candidate, event, approving=approving)
    return change.start.date() if change else None


def _previous_role(candidate: Candidate, target: AtomCard, previous: Candidate | None) -> RoleClaim | None:
    """Recheck the linked candidate and both texts of the record being closed."""
    if (
        not previous
        or previous.id != target.candidate_id
        or not previous.subject_is_owner
        or not property_key(previous.payload)
        or property_key(candidate.payload) != property_key(previous.payload)
    ):
        return None
    before = previous.payload.get("value")
    spoken = as_utc(target.occurred_at)
    prior = role_claim(target.assertion, SELF_LABELS, spoken, fragment=False)
    if (
        not prior
        or prior.through
        or not prior.title
        or not isinstance(before, str)
        or prior.title != normalize_role(before)
        or role_claim(target.verbatim_quote, SELF_LABELS, spoken, fragment=True) != prior
    ):
        return None
    return prior


def transition_day(
    candidate: Candidate,
    event: RawEvent | None,
    target: AtomCard,
    previous: Candidate | None,
    *,
    approving: bool = False,
) -> date | None:
    """Only for an explicit approval with a live, confirmed replacement target.

    A correction must not create a fictitious prior career. Require the same
    employer scope, property, role holder and the effective date in both
    the assertion and its primary quotation. Never use the approval clock.
    """
    change = _change(candidate, event, approving=approving)
    if not change:
        return None
    value = candidate.payload.get("value")
    prior = _previous_role(candidate, target, previous)
    if (
        candidate.raw_event_ids == [candidate.quote_event_id]
        and isinstance(value, str)
        and normalize_role(value) == change.title
        and value in candidate.verbatim_quote
        and prior
        and prior.title != change.title
        and change.previous in (None, prior.title)
        and prior.start < change.start
    ):
        return change.start.date()
    # Returning no cutoff during approval would let the ordinary replacement
    # path retire the target immediately, including for a future appointment.
    if approving:
        raise ValueError("the full source does not confirm this change from the previous role")
    return None
