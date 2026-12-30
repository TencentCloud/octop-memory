"""PromotionWorker — turns L1 Candidates into L2 AtomCards (design §8.3).

Synchronous by design (D29): CLI and host bridge callers block until
the whole batch is decided.
The worst-case path is ~20 candidates x 1 LLM escalation each, which
fits comfortably inside the user-blocking budget.

Public surface:
- :class:`PromotionWorker` — orchestrator; wraps a :class:`Memory`
- :class:`PromotionResult` — aggregate counts + per-candidate outcomes

The worker is **demotion-only**: every candidate becomes an atom unless
one of the explicit downgrade conditions fires (low+low / dup / conflict
/ evidence problem). See ``checks.py`` for the per-check logic.

LLM escalation (alias disambiguation, semantic dup, semantic conflict)
is represented by :class:`LLMEscalationHook` from ``checks.py``.
Current host adapters inject :class:`ModelEscalationHook` for entity
disambiguation or to classify a single pair of assertions.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterable, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

from octop_memory.domain.alias import normalize_alias
from octop_memory.domain.evidence import EVIDENCE_REVIEW_PREFIX
from octop_memory.domain.identity import GENERIC_USER_NAMES, UNASSIGNED_ENTITY_ID
from octop_memory.domain.proposals import property_key
from octop_memory.domain.retention import (
    MANUAL_DOCUMENTS_RECALL_KEY,
    OriginReader,
    citation_controls,
    eligible_history,
    eligible_origins,
    permitted_citation,
    preference_erratum,
    withdrawal_target,
)
from octop_memory.domain.role_versions import cutoff_key, dated_role_change, effective_day, transition_day
from octop_memory.pipeline.promotion.checks import (
    LLMEscalationHook,
    PromotionOutcome,
    build_atom_from_candidate,
    check_conflict,
    check_duplicate,
    check_entity,
    check_evidence,
    check_value,
)
from octop_memory.types import (
    Alias,
    AtomCard,
    Candidate,
    Entity,
    JournalEntry,
)

if TYPE_CHECKING:
    from octop_memory.core import Memory


# ---------------------------------------------------------------------------
# Public result shape
# ---------------------------------------------------------------------------


@dataclass
class CandidateDecision:
    """Per-candidate outcome record (kept on the result for telemetry / CLI).

    ``atom`` is set only on ``promote`` (the new atom row); on ``merge``
    the candidate was attached to ``matched_atom_id`` of an existing atom.
    """

    candidate_id: str
    outcome: PromotionOutcome
    atom: AtomCard | None = None


@dataclass
class PromotionResult:
    """Aggregate of one ``promote()`` call.

    Counts are derived from ``decisions`` but pre-computed for
    convenience in tests / CLI summaries. ``llm_calls`` is the **total**
    number of hook calls attempted by this batch, including abstentions
    and handled errors (at most one per candidate).
    """

    decisions: list[CandidateDecision] = field(default_factory=list)
    promoted: int = 0
    merged: int = 0
    conflicts: int = 0
    needs_review: int = 0
    dropped: int = 0
    llm_calls: int = 0

    def __post_init__(self) -> None:
        # Allow callers to construct an empty result and then ``.decisions``
        # populated step by step; we recompute counts here only when
        # explicit values are still zero AND decisions has content.
        if self.decisions and (self.promoted == self.merged == 0):
            for d in self.decisions:
                if d.outcome.kind == "promote":
                    self.promoted += 1
                elif d.outcome.kind == "merge":
                    self.merged += 1
                elif d.outcome.kind == "conflict":
                    self.conflicts += 1
                elif d.outcome.kind == "needs_review":
                    self.needs_review += 1
                elif d.outcome.kind == "drop":
                    self.dropped += 1
                self.llm_calls += d.outcome.llm_calls


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------


# Maps candidate.candidate_type → JournalEntry actor / actions reuse
# the same vocabulary regardless of the originating candidate kind.
class PromotionWorker:
    """Run the 5-check promotion pipeline against a list of candidates.

    Construction is cheap; reuse one worker per ``Memory`` instance.

    The worker is the *only* place that mutates atom / entity / alias /
    journal tables when promoting from candidates. Other callers (CLI
    one-off ``add_atom`` etc.) bypass the worker by design.
    """

    def __init__(
        self,
        memory: Memory,
        *,
        llm_hook: LLMEscalationHook | None = None,
        clock: type[datetime] | None = None,
    ) -> None:
        self._memory = memory
        self._llm_hook = llm_hook
        self._clock = clock or datetime

    # ------------------------------------------------------------------
    # Public entry points
    # ------------------------------------------------------------------

    def promote(self, candidates: Sequence[Candidate]) -> PromotionResult:
        """Promote a batch of candidates synchronously.

        Candidates already in a terminal status (``promoted`` /
        ``rejected``) are skipped — the worker is idempotent w.r.t.
        status. Only a reviewer can release a recorded conflict.
        """
        decisions: list[CandidateDecision] = []
        for cand in candidates:
            if cand.status in ("promoted", "rejected"):
                continue
            decision = self._promote_one(cand)
            decisions.append(decision)
        return PromotionResult(decisions=decisions)

    def promote_pending(self, *, limit: int = 50) -> PromotionResult:
        """Convenience: pick up all current ``pending`` candidates and run them.

        ``limit`` caps a single batch — busy systems should call this in
        a loop until ``promoted + merged + conflicts + needs_review +
        dropped == 0``.
        """
        cands = self._memory.list_candidates(status="pending", limit=limit)
        return self.promote(cands)

    def _review_caller(self, candidate: Candidate) -> str | None:
        # Only the immutable source identifies the writer. The draft may have
        # changed while waiting for the lock, so check it again inside.
        event = self._memory.get_raw(candidate.quote_event_id)
        return event.user if event and event.host == "codex" else None

    def _current_review(self, candidate: Candidate) -> Candidate | None:
        """Rescheduling alone is harmless. Use the persisted timestamp for legacy decisions."""
        current = self._memory.get_candidate(candidate.id)
        if current is None or replace(candidate, decided_at=current.decided_at) != current:
            return None
        return current

    def promote_stale(self, candidate: Candidate, *, when: datetime) -> bool:
        """Expiry may admit an ordinary draft, never authorize an update or a merge."""
        if candidate.status != "needs_review" or candidate.target_entity_id == UNASSIGNED_ENTITY_ID:
            return False
        # A missing entity leaves no live target to check. Its disappearance
        # cannot turn a held correction, repeat or exception into a new fact.
        if candidate.payload.get("relation") not in (None, "new"):
            return False
        if candidate.promotion_reason.startswith(
            ("ambiguous entity name:", "possible entity alias ", "ambiguous account:")
        ):
            return False
        caller = self._review_caller(candidate)
        with self._memory._review_writer(caller):
            # A proposal may now reference this draft even if its own row is unchanged.
            if caller and candidate.id in getattr(self._memory.backend, "pending_codex_targets", set)():
                return False
            if self._memory.get_candidate(candidate.id) != candidate or check_evidence(
                candidate, evidence_store=self._memory
            ):
                return False
            owner = check_entity(candidate, resolver=self._memory)
            if owner.kind != "promote":
                return False
            if owner.entity_id and check_conflict(candidate, entity_id=owner.entity_id, atom_lookup=self._memory):
                return False
            entity_id = owner.entity_id or self._create_entity(
                canonical_name=owner.new_entity_canonical_name or candidate.subject_name,
                entity_type=owner.new_entity_type or candidate.subject_entity_type,
                is_owner=candidate.subject_is_owner,
            )
            self._apply_promote(
                replace(candidate, confidence="low"),
                entity_id=entity_id,
                actor="rule",
                when=when,
                entity_outcome=replace(owner, reason="stale draft, verified before fallback"),
            )
            return True

    def approve(self, candidate: Candidate, *, entity_id: str | None = None) -> CandidateDecision:
        """User override: write the atom without re-running demotion checks.

        Dashboard / CLI "采纳" for ``needs_review`` and ``conflict`` rows.
        The automatic 5-check path would just park a conflict candidate
        back in ``conflict``. A reviewer can supersede the recorded
        target when it is still the unique matching live atom.

        Exact-match duplicates still merge (no second identical row).
        Terminal rows (``promoted`` / ``rejected``) raise ``ValueError``.
        """
        if candidate.status in ("promoted", "rejected"):
            raise ValueError(f"candidate {candidate.id!r} is already {candidate.status}")
        with self._memory._review_writer(self._review_caller(candidate)):
            current = self._current_review(candidate)
            if current is None:
                raise ValueError("the candidate has since changed; review the current version before approving")
            candidate = current
            refs = [*candidate.raw_event_ids, candidate.quote_event_id]
            origins, withdrawn = citation_controls(self._memory.backend, refs)
            if not permitted_citation(
                candidate.quote_event_id, candidate.verbatim_quote, candidate.assertion, refs, origins, withdrawn
            ):
                raise ValueError("cannot approve withdrawn evidence")
            if candidate.payload.get("manual_revision"):
                from octop_memory.domain.retention import MANUAL_DOCUMENTS_META_KEY

                record = json.loads(self._memory.get_meta(MANUAL_DOCUMENTS_META_KEY) or "{}")
                if record.get("revision") != candidate.payload["manual_revision"]:
                    raise ValueError("The manual document changed; review the current version before approving")
            return self._approve_one(candidate, selected_id=entity_id)

    # ------------------------------------------------------------------
    # Internal: per-candidate decision
    # ------------------------------------------------------------------

    def _promote_one(self, candidate: Candidate) -> CandidateDecision:
        if candidate.status == "conflict":
            return CandidateDecision(
                candidate.id, PromotionOutcome("conflict", candidate.promotion_reason, candidate.target_entity_id)
            )
        if candidate.status == "needs_review" and self._current_review(candidate) is None:
            # Never pass a stale assertion to a model or overwrite a newer decision.
            return CandidateDecision(candidate.id, PromotionOutcome("needs_review", "the candidate has since changed"))
        # ---- check 1: long-term value -------------------------------
        outcome = check_value(candidate)
        if outcome is not None:
            return self._apply_drop(candidate, outcome)

        # ---- check 2: evidence --------------------------------------
        outcome = check_evidence(candidate, evidence_store=self._memory)
        if outcome is not None:
            if outcome.kind == "drop":
                return self._apply_drop(candidate, outcome)
            return self._apply_needs_review(candidate, outcome)

        if candidate.target_entity_id == UNASSIGNED_ENTITY_ID:
            return self._unassigned_write(candidate, approved=False)

        # ---- check 3: entity resolution -----------------------------
        entity_outcome = check_entity(
            candidate,
            resolver=self._memory,
            llm_hook=self._llm_hook,
        )
        # check_entity returns either a "promote" carrier (with entity_id
        # OR new_entity_canonical_name set) or a "needs_review" if subject
        # was empty — handle the latter first.
        if entity_outcome.kind == "needs_review":
            return self._apply_needs_review(candidate, entity_outcome)

        entity_id = entity_outcome.entity_id
        if entity_id is None:
            # A new entity needs to be created before atom write. We
            # do this BEFORE check 4/5 so those checks can scan an
            # empty atom set (no false-positive dups against pre-existing
            # entities of a different name).
            entity_id = self._create_entity(
                canonical_name=entity_outcome.new_entity_canonical_name or candidate.subject_name,
                entity_type=entity_outcome.new_entity_type or candidate.subject_entity_type,
                is_owner=candidate.subject_is_owner,
            )
        # One read supplies exact duplicates and likely comparison pairs.
        outcome = check_conflict(
            candidate,
            entity_id=entity_id,
            atom_lookup=self._memory,
            llm_hook=None if entity_outcome.llm_calls else self._llm_hook,
            can_compare=self._can_compare,
        )
        if outcome is not None:
            outcome = replace(outcome, llm_calls=outcome.llm_calls + entity_outcome.llm_calls)
        else:
            outcome = entity_outcome

        # Keep model calls outside the writer lock. A repeat or a withdrawal
        # during inference invalidates every possible decision on the old draft.
        erratum = (
            candidate.status == "pending"
            and candidate.candidate_type == "Preference"
            and candidate.payload.get("relation") == "change"
            and outcome.kind == "conflict"
            and outcome.confirmed_target
            and not outcome.llm_calls
        )
        recheck = candidate.status == "needs_review" or outcome.llm_calls > 0 or erratum
        caller = self._review_caller(candidate) if recheck else None
        with self._memory._review_writer(caller) if recheck else nullcontext():
            if recheck and (
                self._current_review(candidate) is None
                or (caller and candidate.id in getattr(self._memory.backend, "pending_codex_targets", set)())
            ):
                return CandidateDecision(
                    candidate.id,
                    PromotionOutcome("needs_review", "review evidence has changed", llm_calls=outcome.llm_calls),
                )
            if recheck and (hold := check_evidence(candidate, evidence_store=self._memory)):
                return self._apply_needs_review(
                    candidate, replace(hold, kind="needs_review", llm_calls=outcome.llm_calls)
                )
            if outcome.llm_calls and outcome.matched_atom_id:
                target = self._memory.get_atom(outcome.matched_atom_id)
                if not target or not self._can_compare(candidate, target):
                    return self._apply_needs_review(
                        candidate,
                        PromotionOutcome(
                            "needs_review",
                            EVIDENCE_REVIEW_PREFIX + "comparison target unavailable",
                            llm_calls=outcome.llm_calls,
                        ),
                    )
            if outcome.kind == "merge":
                return self._apply_merge(candidate, outcome)
            if erratum and not caller and outcome.matched_atom_id:
                old = self._memory.get_atom(outcome.matched_atom_id)
                if old and (receipts := self._preference_erratum(candidate, old, entity_id)):
                    self._memory._advance_restrictions(receipts)
                    return self._apply_promote(
                        candidate,
                        entity_id=entity_id,
                        entity_outcome=PromotionOutcome("promote", f"user corrected a typo in {old.id}", entity_id),
                        actor="rule",
                    )
            if outcome.kind == "conflict":
                return self._apply_conflict(candidate, outcome)
            if outcome.kind == "needs_review":
                return self._apply_needs_review(candidate, outcome)
            return self._apply_promote(candidate, entity_id=entity_id, entity_outcome=outcome)

    def _preference_erratum(self, candidate: Candidate, old: AtomCard, entity_id: str) -> list[tuple[str, str]] | None:
        if old.entity_id != entity_id or old.deprecated_at or not property_key(candidate.payload):
            return None
        previous = self._memory.get_candidate(old.candidate_id)
        before = self._memory.get_raw(old.quote_event_id)
        after = self._memory.get_raw(candidate.quote_event_id)
        if not previous or not before or not after:
            return None
        receipt = preference_erratum(candidate, previous, old, before, after)
        if receipt and self._can_compare(candidate, old):
            uncontested = getattr(self._memory.backend, "uncontested_sources", None)
            if not uncontested or not uncontested([before.id, after.id], [previous.id, candidate.id]):
                return None
            # An approval of a later duplicate can endorse the original
            # Atom without changing its first Candidate's decided_by.
            history = self._memory.list_journal(target_atom_id=old.id, limit=2)
            if (
                len(history) != 1
                or history[0].action != "promote"
                or history[0].actor != "auto"
                or history[0].target_candidate_id != previous.id
            ):
                return None
            checked = check_conflict(candidate, entity_id=entity_id, atom_lookup=self._memory)
            if checked and checked.confirmed_target and checked.matched_atom_id == old.id:
                return receipt
        return None

    def _can_compare(self, candidate: Candidate, atom: AtomCard) -> bool:
        """Check both assertions before disclosing a pair to a model."""
        source = self._memory.backend
        if not isinstance(source, OriginReader) or atom.id not in eligible_origins(source, [atom]):
            return False
        if withdrawal_target(candidate.assertion) or withdrawal_target(candidate.verbatim_quote):
            return False
        refs = set(candidate.raw_event_ids) | set(atom.raw_event_ids) | {candidate.quote_event_id, atom.quote_event_id}
        policy = json.loads(self._memory.get_meta(MANUAL_DOCUMENTS_RECALL_KEY) or "{}")
        if not refs.isdisjoint(policy.get("demoted_raw_ids", ())):
            return False
        events = self._memory.get_raw_events_by_ids(sorted(refs))
        return len(eligible_history(source, events)) == len(refs) and all(
            event.event_type in ("user_message", "assistant_message") and not event.payload.get("content_redacted")
            for event in events
        )

    def replace_from_evidence(
        self, candidate: Candidate, target: AtomCard, *, actor: Literal["auto", "user"]
    ) -> CandidateDecision:
        if actor != "user":
            return self._apply_needs_review(
                candidate, PromotionOutcome("needs_review", EVIDENCE_REVIEW_PREFIX + "replacement requires approval")
            )
        entity = self._memory.get_entity(target.entity_id)
        if entity is None or entity.is_owner != candidate.subject_is_owner:
            raise ValueError("the referenced memory has a different account role")
        outcome = PromotionOutcome(
            kind="promote",
            reason="Replace the previous value using new evidence",
            entity_id=target.entity_id,
            matched_atom_id=target.id,
        )
        return self._apply_promote(
            candidate, entity_id=target.entity_id, entity_outcome=outcome, actor=actor, supersede_atom_id=target.id
        )

    def _unassigned_write(self, candidate: Candidate, *, approved: bool) -> CandidateDecision:
        """Recognize a manual replay by provenance, never by the shared General label."""
        key = UNASSIGNED_ENTITY_ID
        raw = self._memory.get_raw(candidate.quote_event_id)
        if (
            candidate.target_entity_id == key
            and candidate.subject_entity_type == "Fact"
            and candidate.subject_name == "General"
            and raw is not None
            and raw.event_type == "manual"
            and raw.content == candidate.assertion
            and candidate.raw_event_ids == [raw.id]
        ):
            if raw.host == "manual" and candidate.extractor_version == "manual/v1":
                # Never merge independent saves just because their text matches.
                for atom in self._memory.list_atoms(entity_id=key, limit=200):
                    if atom.quote_event_id == raw.id and atom.assertion == raw.content:
                        outcome = PromotionOutcome(
                            kind="merge", reason="replayed manual evidence", entity_id=key, matched_atom_id=atom.id
                        )
                        return self._apply_merge(candidate, outcome, actor="user" if approved else "rule")
            elif (
                approved
                and raw.host == "manual_document"
                and candidate.extractor_version == "manual-documents/v2"
                and candidate.payload.get("manual_revision")
                and raw.payload.get("revision") == candidate.payload["manual_revision"]
                and isinstance(demoted := candidate.payload.get("demoted_atom_id"), str)
                and (previous := self._memory.get_atom(demoted))
                and previous.entity_id == key
                and previous.deprecated_at is not None
            ):
                outcome = PromotionOutcome(kind="promote", reason="approved manual replacement", entity_id=key)
                return self._apply_promote(candidate, entity_id=key, entity_outcome=outcome, actor="user")
        # If the original is no longer live or outside the bounded scan, keep
        # the draft for explicit resolution. Never revive retired evidence.
        return self._apply_needs_review(
            candidate, PromotionOutcome(kind="needs_review", reason="unverified unassigned evidence", entity_id=key)
        )

    def _approve_one(self, candidate: Candidate, *, selected_id: str | None) -> CandidateDecision:
        """Force-promote after resolving the entity (and maybe superseding)."""
        if (selected_id or candidate.target_entity_id) == UNASSIGNED_ENTITY_ID:
            if candidate.target_entity_id != UNASSIGNED_ENTITY_ID:
                raise ValueError("the unassigned anchor is not a selectable entity")
            return self._unassigned_write(candidate, approved=True)
        if dated_role_change(candidate):
            effective_day(candidate, self._memory.get_raw(candidate.quote_event_id), approving=True)
        # A reviewer's approval confirms the saved suggestion. Check its type
        # again and reject stale suggestions contradicted by a current exact name.
        if candidate.status == "conflict" and (target_id := candidate.payload.get("codex_target")):
            with self._memory.backend.transaction():
                event = self._memory.get_raw(candidate.quote_event_id)
                current = self._memory._codex_fact_targets(event.user) if event and event.user else []
                key = property_key(candidate.payload)
                targets = [r["target_id"] for r in current if key and property_key(r) == key]
                target_atom = self._memory.get_atom(target_id)
                if target_atom and target_atom.deprecated_at is not None:
                    raise ValueError("the referenced memory has since changed")
                if target_atom and selected_id and selected_id != target_atom.entity_id:
                    raise ValueError("selected entity does not own the referenced memory")
                previous = self._memory.get_candidate(target_atom.candidate_id if target_atom else target_id)
                if not targets and previous and previous.extractor_version == "host-quote/v1":
                    # Old quoted drafts had no labels. An explicit, unchanged target can still be approved.
                    targets = [
                        r["target_id"]
                        for r in current
                        if r["target_id"] == target_id and r["assertion"] == previous.assertion
                    ]
                if targets != [target_id]:
                    raise ValueError("the referenced memory has since changed")
                if previous and previous.subject_is_owner != candidate.subject_is_owner:
                    raise ValueError("the referenced fact has a different account role")
                if candidate.subject_is_owner:
                    resolution = check_entity(candidate, resolver=self._memory)
                    if not selected_id and resolution.kind == "needs_review":
                        # Retain the conflict and its link. A later explicit choice can resolve it.
                        return CandidateDecision(candidate_id=candidate.id, outcome=resolution)
                    if target_atom:
                        owner = self._memory.get_entity(target_atom.entity_id)
                        if not owner or not owner.is_owner or (selected_id or resolution.entity_id) != owner.id:
                            raise ValueError("the referenced memory has a different owner")
                        if selected_id and resolution.kind == "needs_review":
                            candidate = replace(candidate, subject_name=owner.canonical_name)
                if target_atom:
                    return self.replace_from_evidence(candidate, target_atom, actor="user")
                # Retire a draft only if the new fact actually took its place.
                payload = {key: value for key, value in candidate.payload.items() if key != "codex_target"}
                result = self._approve_one(replace(candidate, payload=payload), selected_id=selected_id)
                if result.outcome.kind in ("promote", "merge") and not self._memory.backend.retire_codex_draft(
                    target_id, candidate.id
                ):
                    raise ValueError("the referenced draft has since changed")
                return result
        entity_outcome = check_entity(candidate, resolver=self._memory)
        target_id = selected_id or candidate.target_entity_id
        target = self._memory.get_entity(target_id) if target_id else None
        if target is not None and (
            target.entity_type != candidate.subject_entity_type or target.is_owner != candidate.subject_is_owner
        ):
            target = None
        if selected_id and target is None:
            raise ValueError("selected entity must exist and match the candidate type and account role")
        if target is not None and (
            selected_id
            or (entity_outcome.kind == "needs_review" and not candidate.subject_name.strip())
            or (
                candidate.promotion_reason.startswith("possible entity alias ")
                and entity_outcome.kind == "promote"
                and entity_outcome.new_entity_canonical_name is not None
            )
        ):
            entity_id = target.id
            if selected_id and candidate.subject_is_owner and entity_outcome.kind == "needs_review":
                # Choosing an owner for a fact does not confirm a proposed account alias.
                candidate = replace(candidate, subject_name=target.canonical_name)
        elif entity_outcome.kind == "needs_review":
            return self._apply_needs_review(candidate, entity_outcome)
        elif entity_outcome.entity_id is not None:
            entity_id = entity_outcome.entity_id
        else:
            entity_id = self._create_entity(
                canonical_name=entity_outcome.new_entity_canonical_name or candidate.subject_name,
                entity_type=entity_outcome.new_entity_type or candidate.subject_entity_type,
                is_owner=candidate.subject_is_owner,
            )

        if (
            candidate.status == "conflict"
            and candidate.extractor_version == "host-facts/v2"
            and not candidate.payload.get("codex_target")
        ):
            # Approval can create this fact, but has no verified record to supersede.
            return self._apply_promote(candidate, entity_id=entity_id, entity_outcome=entity_outcome, actor="user")

        duplicate = check_duplicate(
            candidate,
            entity_id=entity_id,
            atom_lookup=self._memory,
            llm_hook=self._llm_hook,
        )
        if duplicate is not None:
            with self._memory.backend.transaction():
                self._save_alias_if_needed(
                    created_by="user",
                    subject_name=candidate.subject_name,
                    entity_id=entity_id,
                    entity_type=candidate.subject_entity_type,
                    is_owner=candidate.subject_is_owner,
                )
                return self._apply_merge(candidate, duplicate, actor="user")

        # Approval is a human decision. Do not re-query the model or
        # silently retarget an ambiguous/stale conflict to another atom.
        supersede_id = None
        if candidate.status == "conflict":
            history = self._memory.list_journal(action="conflict", target_candidate_id=candidate.id, limit=1)
            conflict = check_conflict(candidate, entity_id=entity_id, atom_lookup=self._memory)
            # Older hosts could mark a conflict directly without a worker
            # decision or journal. Preserve their explicit approval path.
            # A worker decision with a missing log cannot be retargeted.
            legacy = not history and candidate.decided_at is None
            if conflict and (legacy or (history and conflict.matched_atom_id == history[0].target_atom_id)):
                supersede_id = conflict.matched_atom_id
        reason = "user-approved via dashboard"
        version_target = supersede_id
        if (
            candidate.status == "needs_review"
            and candidate.payload.get("retention") == "dated"
            and dated_role_change(candidate)
        ):
            # Dated facts can be sent for review before the ordinary conflict
            # check. Only one currently corroborated predecessor may receive
            # an end date. Never authorize a destructive replacement here.
            checked = check_conflict(candidate, entity_id=entity_id, atom_lookup=self._memory)
            if checked and checked.kind == "conflict":
                version_target = checked.matched_atom_id
        if version_target and dated_role_change(candidate) and (old := self._memory.get_atom(version_target)):
            cutoff = transition_day(
                candidate,
                self._memory.get_raw(candidate.quote_event_id),
                old,
                self._memory.get_candidate(old.candidate_id),
                approving=True,
            )
            if cutoff:
                # This writer transaction also encloses the new Atom and
                # journal entry. An insertion failure rolls the cutoff back.
                role_key = cutoff_key(old.id)
                if self._memory.get_meta(role_key):
                    raise ValueError("an end date has already been approved for this role")
                self._memory.set_meta(role_key, cutoff.isoformat())
                reason = f"user-approved role starting {cutoff.isoformat()}, previous atom {old.id}"
                supersede_id = None
        approved = PromotionOutcome(
            kind="promote",
            reason=reason,
            entity_id=entity_id,
            matched_atom_id=supersede_id,
            llm_calls=entity_outcome.llm_calls,
        )
        return self._apply_promote(
            candidate,
            entity_id=entity_id,
            entity_outcome=approved,
            actor="user",
            supersede_atom_id=supersede_id,
        )

    # ------------------------------------------------------------------
    # Internal: state transitions (one per Outcome kind)
    # ------------------------------------------------------------------

    def _apply_drop(self, candidate: Candidate, outcome: PromotionOutcome) -> CandidateDecision:
        now = self._clock.now(UTC)
        self._memory.update_candidate_status(
            candidate.id,
            status="rejected",
            decided_by="rule",
            decided_at=now,
            promotion_reason=outcome.reason,
        )
        self._memory.append_journal(
            JournalEntry(
                id=str(uuid.uuid4()),
                timestamp=now,
                action="reject",
                actor="rule",
                target_candidate_id=candidate.id,
                note=outcome.reason,
            )
        )
        return CandidateDecision(candidate_id=candidate.id, outcome=outcome)

    def _apply_needs_review(self, candidate: Candidate, outcome: PromotionOutcome) -> CandidateDecision:
        now = self._clock.now(UTC)
        self._memory.update_candidate_status(
            candidate.id,
            status="needs_review",
            decided_by=None,
            decided_at=now,
            target_entity_id=outcome.entity_id,
            promotion_reason=outcome.reason,
        )
        # No journal append for needs_review — it's a queue state, not
        # a decision. Journal only captures terminal / decisive moves.
        return CandidateDecision(candidate_id=candidate.id, outcome=outcome)

    def _apply_merge(
        self,
        candidate: Candidate,
        outcome: PromotionOutcome,
        *,
        actor: Literal["user", "auto", "rule"] = "rule",
    ) -> CandidateDecision:
        now = self._clock.now(UTC)
        with self._memory.backend.transaction():
            labels = candidate.payload.get("topics")
            if (
                outcome.entity_id != UNASSIGNED_ENTITY_ID
                and outcome.matched_atom_id
                and labels
                and isinstance(labels, list)
            ):
                # Exact duplicates keep one atom. Preserve both sets of labels.
                existing = self._memory.topics_for_atom(outcome.matched_atom_id)
                self._memory.set_atom_topics(
                    outcome.matched_atom_id,
                    [t.name for t in existing] + [label for label in labels if isinstance(label, str)],
                )
            self._memory.update_candidate_status(
                candidate.id,
                status="promoted",
                decided_by=actor,
                decided_at=now,
                target_entity_id=outcome.entity_id,
                promotion_reason=outcome.reason,
            )
            self._memory.append_journal(
                JournalEntry(
                    id=str(uuid.uuid4()),
                    timestamp=now,
                    action="merge",
                    actor=actor,
                    target_entity_id=outcome.entity_id,
                    target_atom_id=outcome.matched_atom_id,
                    target_candidate_id=candidate.id,
                    note=outcome.reason,
                )
            )
        return CandidateDecision(candidate_id=candidate.id, outcome=outcome)

    def _apply_conflict(self, candidate: Candidate, outcome: PromotionOutcome) -> CandidateDecision:
        now = self._clock.now(UTC)
        self._memory.update_candidate_status(
            candidate.id,
            status="conflict",
            decided_by=None,
            decided_at=now,
            target_entity_id=outcome.entity_id,
            promotion_reason=outcome.reason,
        )
        self._memory.append_journal(
            JournalEntry(
                id=str(uuid.uuid4()),
                timestamp=now,
                action="conflict",
                actor="rule",
                target_entity_id=outcome.entity_id,
                target_atom_id=outcome.matched_atom_id if outcome.confirmed_target else None,
                target_candidate_id=candidate.id,
                note=outcome.reason,
            )
        )
        return CandidateDecision(candidate_id=candidate.id, outcome=outcome)

    def _apply_promote(
        self,
        candidate: Candidate,
        *,
        entity_id: str,
        entity_outcome: PromotionOutcome,
        actor: Literal["user", "auto", "rule"] = "auto",
        supersede_atom_id: str | None = None,
        when: datetime | None = None,
    ) -> CandidateDecision:
        now = when or self._clock.now(UTC)
        # Use the earliest timestamp among raw_event_ids as occurred_at, so
        # it reflects when the event actually happened rather than when the
        # candidate was extracted (fixes wrong timestamps on re-extraction).
        occurred_at: datetime | None = None
        if candidate.raw_event_ids:
            raw_events = self._memory.get_raw_events_by_ids(list(candidate.raw_event_ids))
            if raw_events:
                occurred_at = min(e.timestamp for e in raw_events)
        atom = build_atom_from_candidate(
            candidate,
            atom_id=str(uuid.uuid4()),
            entity_id=entity_id,
            now=now,
            occurred_at=occurred_at,
        )
        # Wrap all writes in a single transaction so that a mid-flight
        # exception leaves no partial rows (RISK-013). SQLite and Postgres
        # both no-op nested ``_commit()`` while ``_in_transaction`` is set.
        with self._memory.backend.transaction():
            # Ensure the entity has a branch node in the tree, then link the
            # new atom leaf under it so promoted facts are organized by entity.
            parent_id = (
                None if entity_id == UNASSIGNED_ENTITY_ID else self._memory.get_or_create_entity_branch(entity_id).id
            )
            self._memory.add_atom(atom, parent_id=parent_id)
            if supersede_atom_id:
                # Replacement: old row already counted on the entity.
                superseded = self._memory.supersede_atom(
                    supersede_atom_id,
                    new_atom_id=atom.id,
                    deprecated_at=now,
                )
                if not superseded:
                    raise ValueError(f"atom {supersede_atom_id!r} was replaced concurrently")
            else:
                self._memory.bump_entity_atom_count(
                    entity_id,
                    delta=1,
                    last_promoted_at=now,
                )
            # M3 D33-B: mark the entity's page dirty so the async cron worker
            # picks it up. Imported lazily to keep the promotion module
            # importable without the page subpackage on the path (and to
            # avoid pulling page deps into M2-only test setups).
            from octop_memory.pipeline.page.trigger import mark_entity_dirty_after_promote

            mark_entity_dirty_after_promote(self._memory, entity_id, when=now)

            # Always materialize the candidate's subject_name as an alias.
            # Idempotent at the DB layer (PRIMARY KEY (alias, entity_id) +
            # INSERT OR IGNORE), so re-running on the same candidate is safe.
            self._save_alias_if_needed(
                created_by="user" if actor == "user" else "rule",
                subject_name=candidate.subject_name,
                entity_id=entity_id,
                entity_type=candidate.subject_entity_type,
                is_owner=candidate.subject_is_owner,
            )
            # Account owner upgrade: if the existing canonical_name is a
            # generic placeholder (e.g. "User") and the candidate provides a
            # real name, promote the real name to canonical_name.
            if candidate.subject_is_owner:
                self._upgrade_user_canonical_name(
                    entity_id=entity_id,
                    new_subject_name=candidate.subject_name,
                )

            note = entity_outcome.reason
            if supersede_atom_id:
                note = f"{note}; superseded {supersede_atom_id}"
            self._memory.update_candidate_status(
                candidate.id,
                status="promoted",
                decided_by=actor,
                decided_at=now,
                target_entity_id=entity_id,
                promotion_reason=note,
            )
            self._memory.append_journal(
                JournalEntry(
                    id=str(uuid.uuid4()),
                    timestamp=now,
                    action="promote",
                    actor=actor,
                    target_entity_id=entity_id,
                    target_atom_id=atom.id,
                    target_candidate_id=candidate.id,
                    before={"atom_id": supersede_atom_id} if supersede_atom_id else None,
                    after={"atom_id": atom.id, "assertion": atom.assertion},
                    note=note,
                )
            )
        # Refresh the outcome with the resolved entity_id (it may have
        # been None when check_entity proposed a NEW entity).
        resolved_outcome = PromotionOutcome(
            kind="promote",
            reason=entity_outcome.reason,
            entity_id=entity_id,
            llm_calls=entity_outcome.llm_calls,
        )
        return CandidateDecision(
            candidate_id=candidate.id,
            outcome=resolved_outcome,
            atom=atom,
        )

    # ------------------------------------------------------------------
    # Internal: helpers
    # ------------------------------------------------------------------

    def _create_entity(self, *, canonical_name: str, entity_type: str, is_owner: bool) -> str:
        """Insert a new Entity row and return its id.

        Also eagerly creates the corresponding branch node in the memory
        tree so that the first promoted atom for this entity is immediately
        organized under the branch rather than floating as an orphan.
        """
        entity_id = str(uuid.uuid4())
        now = self._clock.now(UTC)
        entity = Entity(
            id=entity_id,
            entity_type=entity_type,  # type: ignore[arg-type]
            is_owner=is_owner,
            canonical_name=canonical_name,
            aliases=[],
            atom_count=0,
            created_at=now,
        )
        self._memory.add_entity(entity)
        # Eagerly create the branch node so the first atom link has a parent.
        self._memory.get_or_create_entity_branch(entity_id)
        return entity_id

    def _save_alias_if_needed(
        self,
        *,
        created_by: Literal["user", "rule"],
        subject_name: str,
        entity_id: str,
        entity_type: str,
        is_owner: bool,
    ) -> None:
        normalized = normalize_alias(subject_name)
        if not normalized or entity_id == UNASSIGNED_ENTITY_ID:
            return
        self._memory.add_alias(
            Alias(
                alias=normalized,
                entity_id=entity_id,
                entity_type=entity_type,  # type: ignore[arg-type]
                is_owner=is_owner,
                created_by=created_by,
                created_at=self._clock.now(UTC),
            )
        )

    def _upgrade_user_canonical_name(
        self,
        *,
        entity_id: str,
        new_subject_name: str,
    ) -> None:
        """Upgrade a generic owner canonical_name (e.g. 'User') to a real name.

        When the extractor first sees an owner candidate it may use a generic
        placeholder like 'User'. Once the user reveals their real name
        (e.g. 'Eileen'), we upgrade the canonical_name so the entity is
        human-readable. The old name is kept as an alias.
        """
        entity = self._memory.get_entity(entity_id)
        if entity is None:
            return
        current = (getattr(entity, "canonical_name", "") or "").strip()
        new_name = new_subject_name.strip()
        # Only upgrade if the current name is a known generic placeholder
        # and the new name looks like a real name (not also a placeholder).
        if (
            normalize_alias(current) in GENERIC_USER_NAMES
            and new_name
            and normalize_alias(new_name) not in GENERIC_USER_NAMES
            and current.lower() != new_name.lower()
        ):
            self._memory.update_entity_canonical_name(entity_id, new_name)


# ---------------------------------------------------------------------------
# Convenience: top-level function for callers that already have a Memory
# ---------------------------------------------------------------------------


def promote_candidates(
    memory: Memory,
    candidates: Iterable[Candidate],
    *,
    llm_hook: LLMEscalationHook | None = None,
) -> PromotionResult:
    """Stateless one-shot wrapper around :class:`PromotionWorker`.

    Useful for tests and one-off CLI invocations where constructing a
    long-lived worker is overkill.
    """
    worker = PromotionWorker(memory, llm_hook=llm_hook)
    return worker.promote(list(candidates))


__all__ = [
    "CandidateDecision",
    "PromotionResult",
    "PromotionWorker",
    "promote_candidates",
]
