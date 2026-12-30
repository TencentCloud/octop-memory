"""5-check promotion logic for L1 Candidate → L2 AtomCard (design §8.3.2).

Demotion-only philosophy: every candidate becomes an atom by default. We
only step away from the happy path in these cases:

1. ``importance=low AND confidence=low`` → drop (chit-chat noise)
2. Synthetic runtime failure as evidence → drop (unless explicitly user-retained)
3. Unverified quote or risky rewrite → needs_review
4. Existing atom is identical → merge (no new row)
5. Existing atom directly contradicts → needs_review / conflict

The five checks run in fixed order. The first one that produces a
terminal outcome wins; later checks are skipped. Only entity resolution
and conflict screening can use the optional ``LLMEscalationHook``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from difflib import SequenceMatcher
from typing import Literal, Protocol

from octop_memory.domain.alias import normalize_alias
from octop_memory.domain.evidence import EVIDENCE_REVIEW_PREFIX, evidence_risk
from octop_memory.domain.identity import (
    GENERIC_USER_NAMES,
    UNASSIGNED_ENTITY_ID,
    AccountDirectory,
    AmbiguousAccount,
    account_owner,
    transcript_speaker,
)
from octop_memory.domain.proposals import can_merge, property_key
from octop_memory.domain.retention import eligible_fact_history, eligible_origins, is_runtime_error_candidate
from octop_memory.domain.role_versions import dated_role_change, effective_day, ended_roles
from octop_memory.domain.search_terms import search_phrases
from octop_memory.pipeline.promotion.comparison import different_objects, different_values, direct_opposition
from octop_memory.types import AtomCard, Candidate, RawEvent

PromotionOutcomeKind = Literal[
    "promote",  # new atom should be created
    "merge",  # equivalent atom already exists; reuse it
    "conflict",  # candidate contradicts an existing atom
    "needs_review",  # rule could not decide; queue for human
    "drop",  # low+low or evidence problem
]


@dataclass(frozen=True)
class PromotionOutcome:
    """The result of running the 5 checks against one candidate.

    Carries everything the worker needs to perform the database write
    without having to re-run any check.
    """

    kind: PromotionOutcomeKind
    reason: str
    # Filled when the candidate resolved (or proposed) an entity.
    entity_id: str | None = None
    # Filled for ``merge`` / ``conflict`` (the existing atom involved).
    matched_atom_id: str | None = None
    # When set, the worker should create a new entity row before writing
    # the atom (kind="promote" with no existing entity match).
    new_entity_canonical_name: str | None = None
    new_entity_type: str | None = None
    # Number of LLM escalations consumed by this candidate (for budget
    # tracking + telemetry). Pure-rule path always returns 0.
    llm_calls: int = 0
    # Retrieval alone may flag a pair, never authorize retiring a fact.
    confirmed_target: bool = False


# ---------------------------------------------------------------------------
# Optional LLM escalation contract
# ---------------------------------------------------------------------------


class LLMEscalationHook(Protocol):
    """Optional bridge to call the host LLM for grey-zone disambiguation.

    Each method returns ``None`` to mean "I am not confident either way;
    let the rule path's tentative answer stand". Implementations MUST
    NOT raise into the promotion loop — they should swallow
    ``LLMClientError`` and return ``None``.

    Per design §8.3.2 each candidate is allotted **at most 1** LLM
    escalation across the whole 5-check pipeline. Hooks are therefore
    designed so a single call can answer the question (e.g.
    ``resolve_entity_match`` is given the WHOLE candidate set in one
    shot, not one-pair-at-a-time).
    """

    def resolve_entity_match(
        self,
        *,
        candidate_subject: str,
        candidate_entity_type: str,
        candidates: list[tuple[str, str]],
    ) -> str | None:
        """Resolve ``candidate_subject`` to an existing entity id.

        Pick the entity id whose canonical_name is the same entity as
        ``candidate_subject``, or ``None`` if none match.

        ``candidates`` is a list of ``(entity_id, canonical_name)`` pairs
        the worker pre-filtered (typically same entity_type, capped at
        a handful). Returning an id NOT in the input list is treated as
        "uncertain" and silently dropped.
        """
        ...

    def same_assertion(
        self,
        *,
        candidate_assertion: str,
        existing_assertion: str,
    ) -> bool | None:
        """Do these two assertions claim the same fact?

        Used separately by lifecycle consolidation.
        """
        ...

    def is_contradiction(
        self,
        *,
        candidate_assertion: str,
        existing_assertion: str,
    ) -> bool | None:
        """Do these two assertions contradict each other?

        Legacy boolean hooks can still classify one pair at a time.
        """
        ...


# ---------------------------------------------------------------------------
# Check 1 — long-term value
# ---------------------------------------------------------------------------


def check_value(candidate: Candidate) -> PromotionOutcome | None:
    """Drop iff importance=low AND confidence=low.

    Returns None to indicate "this candidate is value-worthy enough to
    keep going". The next checks run as usual.
    """
    if candidate.importance == "low" and candidate.confidence == "low":
        return PromotionOutcome(
            kind="drop",
            reason="low importance + low confidence (likely chit-chat)",
        )
    return None


# ---------------------------------------------------------------------------
# Check 2 — evidence
# ---------------------------------------------------------------------------


class EvidenceLookup(Protocol):
    """Minimal duck-typed interface for the worker's raw-event store."""

    def get_raw(self, event_id: str) -> RawEvent | None:
        """Return the raw event for ``event_id``, or ``None``."""
        ...


def check_evidence(
    candidate: Candidate,
    *,
    evidence_store: EvidenceLookup,
    now: datetime | None = None,
) -> PromotionOutcome | None:
    """Validate primary source, membership, withdrawals and previous review holds."""
    del now  # reserved for future "future-dated event" check
    events = {
        key: evidence_store.get_raw(key)
        for key in dict.fromkeys([*candidate.raw_event_ids, candidate.quote_event_id])
        if key
    }
    if is_runtime_error_candidate(candidate, events.get):
        return PromotionOutcome(kind="drop", reason="synthetic runtime failure has no durable memory value")
    if not candidate.raw_event_ids:
        return PromotionOutcome(
            kind="drop",
            reason="evidence missing: candidate cites zero raw events",
        )
    for ev_id in candidate.raw_event_ids:
        if events.get(ev_id) is None:
            return PromotionOutcome(
                kind="needs_review",
                reason=f"evidence missing: raw_event_id {ev_id!r} not found in L0",
            )
    source = getattr(evidence_store, "backend", evidence_store)
    refs = [event for event in events.values() if event]
    visible = eligible_fact_history(source, refs, candidate)
    if len(visible) != len(refs) or any(e.payload.get("content_redacted") for e in refs):
        return PromotionOutcome("needs_review", EVIDENCE_REVIEW_PREFIX + "unavailable_source")
    # A prior hold requires explicit review, including on retries.
    if candidate.status == "needs_review" and candidate.promotion_reason.startswith(EVIDENCE_REVIEW_PREFIX):
        return PromotionOutcome(kind="needs_review", reason=candidate.promotion_reason)
    event = next((item for item in visible if item.id == candidate.quote_event_id), None)
    risk = evidence_risk(candidate, event) if event else "quote_event_mismatch"
    if risk:
        return PromotionOutcome(kind="needs_review", reason=EVIDENCE_REVIEW_PREFIX + risk)
    # Older drafts may carry an exception without the model_deferred flag.
    if candidate.payload.get("relation") == "exception":
        return PromotionOutcome("needs_review", EVIDENCE_REVIEW_PREFIX + "temporary exception")
    if direct_opposition(normalize_alias(candidate.assertion), normalize_alias(candidate.verbatim_quote)):
        return PromotionOutcome("needs_review", EVIDENCE_REVIEW_PREFIX + "assertion opposes quote")
    return None


# ---------------------------------------------------------------------------
# Check 3 — entity resolution
# ---------------------------------------------------------------------------


class EntityResolver(AccountDirectory, EvidenceLookup, Protocol):
    """Duck-typed interface for entity / alias lookups."""


# Cap how many existing entities we surface to the LLM in a single
# escalation. The LLM has to scan all of them in one call (we use ONE
# call per candidate per design §8.3.2), so keep the prompt cheap.
_LLM_ENTITY_RESOLVE_CANDIDATES = 20


def check_entity(
    candidate: Candidate,
    *,
    resolver: EntityResolver,
    llm_hook: LLMEscalationHook | None = None,
) -> PromotionOutcome:
    """Resolve which entity this candidate's atom should hang off.

    Reuse the account owner or one exact match for the declared type and role.
    Ambiguous exact names and model-suggested aliases enter review with
    their evidence intact. Unmatched names start separate entities.
    """
    subject = candidate.subject_name.strip()
    if not subject:
        # Extractor parser already enforces non-empty subject_name, but
        # be defensive — a malformed manual insert shouldn't crash here.
        return PromotionOutcome(
            kind="needs_review",
            reason="subject_name empty; cannot resolve entity",
        )

    normalized = normalize_alias(subject)

    # A message's speaker and a fact's subject can differ. An unconfirmed
    # owner label must never rename an account from a participant quote.
    if candidate.subject_is_owner:
        if candidate.quote_event_id not in candidate.raw_event_ids:
            return PromotionOutcome(kind="needs_review", reason="ambiguous account: quote outside cited events")
        quote = resolver.get_raw(candidate.quote_event_id)
        speaker = transcript_speaker(quote) if quote is not None else None
        if quote is not None:
            if quote.event_type not in ("user_message", "manual"):
                return PromotionOutcome(kind="needs_review", reason="ambiguous account: no user-authored evidence")
            if quote.payload.get("speaker") is not None and (not speaker or speaker["role"] != "owner"):
                return PromotionOutcome(kind="needs_review", reason="ambiguous account: unverified account speaker")
            if speaker and (
                not candidate.verbatim_quote.strip()
                or candidate.verbatim_quote not in quote.content
                or (normalized not in GENERIC_USER_NAMES and normalize_alias(speaker["name"]) != normalized)
            ):
                return PromotionOutcome(kind="needs_review", reason="ambiguous account: speaker or quote mismatch")
        try:
            # A single host-attributed quote can identify an owner even
            # when a participant has the same name. Mixed evidence cannot.
            account = account_owner(resolver, subject, inferred=speaker is None or len(candidate.raw_event_ids) != 1)
        except AmbiguousAccount as exc:
            return PromotionOutcome(kind="needs_review", reason=str(exc))
        if account is not None:
            return PromotionOutcome(kind="promote", reason="unique account in this namespace", entity_id=account.id)
        return PromotionOutcome(
            kind="promote",
            reason="first account in this namespace",
            new_entity_canonical_name=subject,
            new_entity_type="Person",
        )

    owners = [
        e
        for e in resolver.match_entity_names([normalized]).get(normalized, [])
        if e.id != UNASSIGNED_ENTITY_ID and e.entity_type == candidate.subject_entity_type and not e.is_owner
    ]
    if len(owners) > 1:
        return PromotionOutcome(kind="needs_review", reason=f"ambiguous entity name: {subject!r}")
    if owners:
        return PromotionOutcome(
            kind="promote", reason=f"entity resolved by name or alias {normalized!r}", entity_id=owners[0].id
        )

    # 3. Count the lookup even if the hook abstains or handles a client error.
    llm_calls = 0
    if llm_hook is not None:
        existing = resolver.list_entities(
            entity_type=candidate.subject_entity_type,
            limit=_LLM_ENTITY_RESOLVE_CANDIDATES,
        )
        if existing:
            pairs: list[tuple[str, str]] = [
                (e.id, e.canonical_name)
                for e in existing
                if e.id != UNASSIGNED_ENTITY_ID and not e.is_owner and e.id and e.canonical_name
            ]
            if pairs:
                allowed_ids = {pid for pid, _ in pairs}
                llm_calls = 1
                picked = llm_hook.resolve_entity_match(
                    candidate_subject=subject,
                    candidate_entity_type=candidate.subject_entity_type,
                    candidates=pairs,
                )
                # Hook is allowed to return None (uncertain) or a non-
                # member id (treated as uncertain). Both fall through.
                if picked is not None and picked in allowed_ids:
                    return PromotionOutcome(
                        kind="needs_review",
                        reason=f"possible entity alias {subject!r}; review match with {picked}",
                        entity_id=picked,
                        llm_calls=llm_calls,
                    )

    # 4. New entity
    return PromotionOutcome(
        kind="promote",
        reason=f"no existing entity matched {subject!r}; will create",
        new_entity_canonical_name=subject,
        new_entity_type=candidate.subject_entity_type,
        llm_calls=llm_calls,
    )


# ---------------------------------------------------------------------------
# Check 4 — duplicate detection
# ---------------------------------------------------------------------------


class AtomLookup(EvidenceLookup, Protocol):
    """Duck-typed interface for finding existing atoms within an entity."""

    def list_atoms(
        self,
        *,
        entity_id: str | None = ...,
        importance: str | None = ...,
        include_deprecated: bool = ...,
        limit: int = ...,
    ) -> list[AtomCard]:
        """List atoms matching the given filters."""
        ...


def check_duplicate(
    candidate: Candidate,
    *,
    entity_id: str,
    atom_lookup: AtomLookup,
    llm_hook: LLMEscalationHook | None = None,
) -> PromotionOutcome | None:
    """Explicit approval may reuse an exact active assertion within the same entity."""
    del llm_hook  # Semantic duplicate escalation is not used in this check.
    sig = normalize_alias(candidate.assertion)
    existing = [
        a
        for a in atom_lookup.list_atoms(entity_id=entity_id, include_deprecated=False, limit=200)
        if sig and normalize_alias(a.assertion) == sig
    ]
    allowed = eligible_origins(getattr(atom_lookup, "backend", atom_lookup), existing)
    if matched := next(iter(allowed), None):
        return PromotionOutcome("merge", "exact-match assertion already in atom store", entity_id, matched)
    return None


def _near(left: str, right: str) -> bool:
    """Bound pair selection by surface similarity, independent of language or polarity."""
    if not left or not right or max(len(left), len(right)) > 512:
        return False
    shorter, longer = sorted((left, right), key=len)
    if longer.startswith(shorter + " "):
        return False
    # Cheap length and character bounds avoid constructing a matcher for most rows.
    size = len(shorter) + len(longer)
    if 5 * len(shorter) < 2 * size:
        words = shorter.split()
        return len(words) == 2 and longer.startswith(words[0] + " ") and longer.endswith(" " + words[-1])
    # Long claims need at least two shared fragments to warrant a full comparison.
    if len(shorter) >= 24:
        hits = 0
        for i in range(0, len(shorter) - 3, 4):
            if shorter[i : i + 4] in longer:
                hits += 1
                if hits >= len(shorter) // 12:
                    break
        else:
            return False
    pair = SequenceMatcher(None, shorter, longer)
    return pair.quick_ratio() >= 0.8 and pair.ratio() >= 0.8


def check_conflict(
    candidate: Candidate,
    *,
    entity_id: str,
    atom_lookup: AtomLookup,
    llm_hook: LLMEscalationHook | None = None,
    can_compare: Callable[[Candidate, AtomCard], bool] | None = None,
) -> PromotionOutcome | None:
    """Resolve exact and structured matches before a single optional model comparison."""
    signature = normalize_alias(candidate.assertion)
    source = getattr(atom_lookup, "backend", atom_lookup)
    relation = candidate.payload.get("relation")
    key = property_key(candidate.payload)
    lookup = getattr(source, "property_atoms", None)
    labelled = dict()
    exact, nearby, guarded = [], [], []
    matches: list[AtomCard] = []
    if key and lookup:
        for atom, labels in lookup(entity_id):
            if stored := property_key(labels):
                labelled[atom.id] = labels
                if stored == key:
                    matches.append(atom)
    matched_ids = {a.id for a in matches}
    existing = atom_lookup.list_atoms(entity_id=entity_id, include_deprecated=False, limit=200)
    for atom in existing:
        if labels := labelled.get(atom.id):
            # A changed property name alone cannot clear an otherwise
            # identical correction. Keep this extra check on the bounded scan.
            if atom.id in matched_ids:
                continue
            changed = direct_opposition(signature, normalize_alias(atom.assertion)) or different_values(
                candidate, atom, labels.get("value")
            )
            if changed and not different_objects(candidate, atom):
                guarded.append(atom)
            continue
        old = normalize_alias(atom.assertion)
        if signature == old:
            exact.append(atom)
        elif _near(signature, old):
            nearby.append(atom)
        elif direct_opposition(signature, old):
            guarded.append(atom)
    # Never use a withdrawn statement as an append or replacement target.
    allowed = eligible_origins(source, matches + exact + nearby + guarded)
    if allowed and key and dated_role_change(candidate):
        raw = getattr(atom_lookup, "get_raw", None)
        event = raw(candidate.quote_event_id) if raw else None
        day = effective_day(candidate, event) or (event.timestamp if event else candidate.created_at).date()
        for old_id in ended_roles(source, matches + exact + nearby + guarded, day):
            allowed.pop(old_id, None)

    def live(rows: list[AtomCard]) -> list[AtomCard]:
        return [a for a in rows if a.id in allowed]

    if live(guarded):
        # Extra counterexamples can veto a write, but cannot spend another
        # model call or designate any record for later retirement.
        return PromotionOutcome("conflict", "opposing statements require review", entity_id)
    targets = live(matches) or live(exact)
    if not targets:
        possible = live(nearby)
        targets = [atom for atom in possible if not different_objects(candidate, atom)]
        if len(possible) > 1 and targets:
            # Filtering must not convert ambiguity into authority to replace.
            return PromotionOutcome("conflict", "multiple possible matches require review", entity_id)
    if not targets:
        # A standalone current value can be the first fact in a fresh store.
        # A reaffirmed setting can stand alone when unrelated properties already exist.
        first = (
            (not existing or relation == "repeat")
            and candidate.status == "pending"
            and key
            and candidate.payload.get("value")
        )
        if relation == "conflict" or (relation in ("change", "repeat") and not first):
            return PromotionOutcome("conflict", "no verified previous fact", entity_id)
        return None
    if len(targets) > 1:
        return PromotionOutcome("conflict", "multiple possible matches require review", entity_id)
    target = targets[0]
    old = normalize_alias(target.assertion)
    identical = signature == old
    prior = labelled.get(target.id, {})
    if prior and different_objects(candidate, target):
        return PromotionOutcome("conflict", "property labels disagree with source objects", entity_id)
    opposed = direct_opposition(signature, old) or direct_opposition(
        normalize_alias(candidate.verbatim_quote), normalize_alias(target.verbatim_quote)
    )
    calls = 0
    verdict = None
    merge = can_merge(candidate.payload, prior, identical=identical, quote=candidate.verbatim_quote)
    if not merge and relation in (None, "new") and llm_hook and can_compare and can_compare(candidate, target):
        calls = 1
        classify = getattr(llm_hook, "classify_relation", None)
        kwargs = dict(candidate_assertion=candidate.assertion, existing_assertion=target.assertion)
        if classify:
            verdict = classify(**kwargs)
        else:
            legacy = llm_hook.is_contradiction(**kwargs)
            if isinstance(legacy, bool):
                verdict = "conflict" if legacy else "new"
        if verdict == "new" and not prior and not opposed:
            return PromotionOutcome("promote", "model found independent claims", entity_id, llm_calls=calls)
        if verdict == "exception":
            return PromotionOutcome(
                "needs_review", EVIDENCE_REVIEW_PREFIX + "temporary exception", entity_id, llm_calls=calls
            )
        merge = verdict == "repeat" and (
            not prior
            or can_merge(
                {**candidate.payload, "relation": "repeat"}, prior, identical=identical, quote=candidate.verbatim_quote
            )
        )
    if merge and not opposed:
        if not identical:
            event = atom_lookup.get_raw(candidate.quote_event_id)
            risk = evidence_risk(replace(candidate, assertion=target.assertion), event) if event else "missing_source"
            if risk:
                return PromotionOutcome("needs_review", EVIDENCE_REVIEW_PREFIX + risk, entity_id, llm_calls=calls)
        return PromotionOutcome("merge", "same assertion or verified repeat", entity_id, target.id, llm_calls=calls)
    confirmed = verdict in ("conflict", "change") or (bool(prior) and relation == "change")
    return PromotionOutcome(
        "conflict",
        "possible conflict requires review",
        entity_id,
        target.id,
        llm_calls=calls,
        confirmed_target=confirmed,
    )


def build_atom_from_candidate(
    candidate: Candidate,
    *,
    atom_id: str,
    entity_id: str,
    now: datetime | None = None,
    occurred_at: datetime | None = None,
) -> AtomCard:
    """Materialize a Candidate into an AtomCard ready to write.

    Conservative defaults:
    - ``occurred_at`` = the ``occurred_at`` argument (preferred), otherwise
      falls back to candidate.created_at (extraction time). Callers should
      pass the earliest timestamp among the underlying raw_events, so it
      reflects when the event actually happened rather than when it was
      extracted.
    - The index includes the subject and optional lexical paraphrases. The
      assertion and its supporting quote remain the evidence for this atom.
    """
    when = now or datetime.now(UTC)
    terms = [candidate.subject_name] if candidate.subject_name else []
    terms.extend(search_phrases(candidate.payload.get("search_phrases"), subject=candidate.subject_name))
    return AtomCard(
        id=atom_id,
        entity_id=entity_id,
        candidate_id=candidate.id,
        raw_event_ids=list(candidate.raw_event_ids),
        assertion=candidate.assertion,
        verbatim_quote=candidate.verbatim_quote,
        quote_event_id=candidate.quote_event_id,
        search_terms=terms,
        occurred_at=occurred_at or candidate.created_at,
        confidence=candidate.confidence,
        importance=candidate.importance,
        created_at=when,
    )


__all__ = [
    "AtomLookup",
    "EntityResolver",
    "EvidenceLookup",
    "LLMEscalationHook",
    "PromotionOutcome",
    "PromotionOutcomeKind",
    "build_atom_from_candidate",
    "check_conflict",
    "check_duplicate",
    "check_entity",
    "check_evidence",
    "check_value",
]
