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

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, Protocol

from octop_memory.domain.alias import normalize_alias
from octop_memory.domain.evidence import EVIDENCE_REVIEW_PREFIX, evidence_risk
from octop_memory.domain.evidence_values import value_risk
from octop_memory.domain.identity import (
    GENERIC_USER_NAMES,
    UNASSIGNED_ENTITY_ID,
    AccountDirectory,
    AmbiguousAccount,
    account_owner,
    transcript_speaker,
)
from octop_memory.domain.retention import is_runtime_error_candidate
from octop_memory.domain.search_terms import search_phrases
from octop_memory.types import AtomCard, Candidate, RawEvent

# ---------------------------------------------------------------------------
# Negation-token dictionary used by check 5
# ---------------------------------------------------------------------------

# These are only cues for comparing two claims. ASCII boundaries avoid
# matching "not" in "notes" and still work in mixed Chinese/English text.
_NEGATION_CUE = re.compile(
    r"\b(?:not|nothing|no|avoid|never|cannot|wont|dont|isnt|arent|[a-z]+n['\u2019]t)\b"
    r"|不(?!同的)|没|(?<![特区类识])别|勿",
    re.IGNORECASE | re.ASCII,
)


def _has_negation(text: str) -> bool:
    return _NEGATION_CUE.search(text) is not None


# ---------------------------------------------------------------------------
# Public types
# ---------------------------------------------------------------------------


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

        Used by check 4 grey zone (FTS overlap high but signatures
        differ). Worker only invokes this once per candidate.
        """
        ...

    def is_contradiction(
        self,
        *,
        candidate_assertion: str,
        existing_assertion: str,
    ) -> bool | None:
        """Do these two assertions contradict each other?

        Used by check 5 for a single possible conflict. Only an explicit False clears the suspected conflict.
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
    """Verify every cited raw event and the primary quote before automatic writes.

    Failure modes:
    - ``raw_event_ids`` is empty                     → drop
    - any cited event id is missing from L0          → needs_review
      (the candidate is suspicious — the LLM may have hallucinated
      an event id; we do NOT silently drop because the user might
      still want to manually re-attach evidence)

    We do NOT check ``timestamp <= now`` here — the L0 backend already
    rejects future-dated rows on insert, and the candidate row itself
    is bounded by ``created_at`` which the worker assigned. Keeping this
    check lightweight saves one DB hit per cited event.
    """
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
    # A host can park an otherwise valid proposal because it did not
    # support the *target* of an append. Retrying just the proposal would
    # lose that context. Only explicit approval can release the hold.
    if candidate.status == "needs_review" and candidate.promotion_reason.startswith(EVIDENCE_REVIEW_PREFIX):
        return PromotionOutcome(kind="needs_review", reason=candidate.promotion_reason)
    event = events.get(candidate.quote_event_id)
    risk = evidence_risk(candidate, event) if event else "quote_event_mismatch"
    if risk:
        return PromotionOutcome(kind="needs_review", reason=EVIDENCE_REVIEW_PREFIX + risk)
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


class AtomLookup(Protocol):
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


def _assertion_signature(text: str) -> str:
    """Coarse signature for "same-fact" exact match.

    Strips whitespace differences + applies the same normalization as
    aliases (NFKC fold, casefold, whitespace collapse). Punctuation is
    intentionally NOT stripped — "I will NOT use it" and "I will use it"
    must NOT collapse to the same signature.
    """
    return normalize_alias(text)


def check_duplicate(
    candidate: Candidate,
    *,
    entity_id: str,
    atom_lookup: AtomLookup,
    llm_hook: LLMEscalationHook | None = None,
) -> PromotionOutcome | None:
    """Detect an exact duplicate of this candidate.

    Compare normalized signatures only within the resolved owner. Even
    identical first-person assertions can belong to different accounts.

    ``llm_hook`` is reserved by the shared promotion contract, but this
    check currently flags exact matches only. Semantic duplicate
    consolidation uses ``llm_hook.same_assertion`` in
    :mod:`octop_memory.pipeline.lifecycle.consolidate`.

    Returns None when no duplicate is found (caller continues to check 5).
    """
    del llm_hook  # Semantic duplicate escalation is not used in this check.
    sig = _assertion_signature(candidate.assertion)
    if not sig:
        return None

    # Cap at 200 — entities with more atoms are pathological and we'd
    # rather skip dedup than scan unbounded.
    existing = atom_lookup.list_atoms(
        entity_id=entity_id,
        include_deprecated=False,
        limit=200,
    )
    for atom in existing:
        if _assertion_signature(atom.assertion) == sig:
            return PromotionOutcome(
                kind="merge",
                reason="exact-match assertion already in atom store",
                entity_id=entity_id,
                matched_atom_id=atom.id,
            )

    return None


# ---------------------------------------------------------------------------
# Check 5 — conflict detection
# ---------------------------------------------------------------------------


def _without_cue(text: str) -> str:
    # A short statement can be identical apart from a negation, even
    # when neither side has three content words. Only screen exact pairs.
    return normalize_alias(_NEGATION_CUE.sub("", re.sub(r"\bdo +not\b", "not", text, flags=re.I)))


def _numeric_pattern(text: str) -> str | None:
    """Only compare typed values when the entire surrounding claim matches."""
    if not any(ch.isdecimal() for ch in text):
        return None
    return re.sub(r"\d+", "#", normalize_alias(text))


def check_conflict(
    candidate: Candidate,
    *,
    entity_id: str,
    atom_lookup: AtomLookup,
    llm_hook: LLMEscalationHook | None = None,
    can_compare: Callable[[Candidate, AtomCard], bool] | None = None,
) -> PromotionOutcome | None:
    """Screen for a possible conflict, consulting the model on a single pair.

    No match returns None. A cleared match returns a promote outcome so
    the worker records the call. A conflict queues review, never replacement.
    """
    new_neg = _has_negation(candidate.assertion)
    tokens = _content_tokens(candidate.assertion)
    pattern = _numeric_pattern(candidate.assertion)
    bare = _without_cue(candidate.assertion)
    match: AtomCard | None = None
    existing = atom_lookup.list_atoms(
        entity_id=entity_id,
        include_deprecated=False,
        limit=200,
    )
    for atom in existing:
        if new_neg == _has_negation(atom.assertion):
            if not (
                pattern
                and pattern == _numeric_pattern(atom.assertion)
                and value_risk(atom.assertion, candidate.assertion)
            ):
                continue
        elif not bare or bare != _without_cue(atom.assertion):
            previous = _content_tokens(atom.assertion)
            overlap = len(tokens & previous)
            # A few common words (or isolated Han characters) in long,
            # unrelated statements are insufficient to send a pair to the model.
            if overlap < 3 or 2 * overlap < min(len(tokens), len(previous)):
                continue
        if match is not None:
            # One pairwise verdict cannot clear every match. Never guess a
            # replacement target based on the order of the database rows.
            return PromotionOutcome(
                kind="conflict",
                reason="multiple possible conflicts require review",
                entity_id=entity_id,
            )
        match = atom
    if match is None:
        return None

    reason = "possible conflict requires review"
    if llm_hook is not None and (can_compare is None or not can_compare(candidate, match)):
        llm_hook = None
    if llm_hook is not None:
        verdict = llm_hook.is_contradiction(candidate_assertion=candidate.assertion, existing_assertion=match.assertion)
        if verdict is False:
            return PromotionOutcome(
                kind="promote",
                reason=f"model found no contradiction with atom {match.id}",
                entity_id=entity_id,
                llm_calls=1,
            )
        if verdict is True:
            reason = "model flagged a contradiction"
    return PromotionOutcome(
        kind="conflict",
        reason=f"{reason} vs atom {match.id}",
        entity_id=entity_id,
        matched_atom_id=match.id,
        llm_calls=int(llm_hook is not None),
    )


# Stop-words that must NOT count toward "meaningful overlap" — they're
# function words shared by virtually every Chinese / English sentence
# and would otherwise let totally-unrelated atoms be flagged as conflict.
_STOP_WORDS_CN = frozenset(
    [
        "的",
        "了",
        "是",
        "在",
        "我",
        "你",
        "他",
        "她",
        "我们",
        "他们",
        "和",
        "与",
        "或",
        "也",
        "都",
        "就",
        "要",
        "把",
        "对",
        "用",
        "被",
        "让",
        "给",
    ]
)
_STOP_WORDS_EN = frozenset(
    [
        "the",
        "a",
        "an",
        "is",
        "are",
        "was",
        "were",
        "be",
        "to",
        "of",
        "for",
        "and",
        "or",
        "but",
        "in",
        "on",
        "at",
        "by",
        "with",
        "i",
        "you",
        "he",
        "she",
        "we",
        "they",
        "it",
        "this",
        "that",
        "these",
        "those",
    ]
)


def _content_tokens(text: str) -> set[str]:
    """Tokenize into lowercase content words.

    Cheap heuristic: split on whitespace + take individual CJK characters
    as their own tokens (Chinese has no spaces). Drop ASCII stop-words +
    Chinese stop-words. NOT a real tokenizer — only used for overlap
    coarse-filtering inside check 5.
    """
    norm = normalize_alias(text)
    tokens: set[str] = set()
    # ASCII words on whitespace
    for w in norm.split():
        if not w:
            continue
        # Strip trailing/leading punctuation but keep in-word ones
        cleaned = w.strip(".,;:!?\"'()[]{}<>")
        if cleaned and cleaned not in _STOP_WORDS_EN:
            tokens.add(cleaned)
    # Each CJK ideograph as a token (rough but workable for this purpose)
    for ch in norm:
        if "\u4e00" <= ch <= "\u9fff" and ch not in _STOP_WORDS_CN:
            tokens.add(ch)
    return tokens


# ---------------------------------------------------------------------------
# Atom construction (called by the worker after all 5 checks pass)
# ---------------------------------------------------------------------------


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
