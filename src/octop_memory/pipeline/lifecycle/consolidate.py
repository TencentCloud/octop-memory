"""Periodic intra-entity semantic dedup (Entity Consolidation).

Promotion-time dedup (``pipeline/promotion/checks.py::check_duplicate``) only
catches **exact** signature matches (``normalize_alias`` whole-string
equality). That stops mechanical repeats (replay / re-ingest / case &
whitespace noise) but **not paraphrase duplicates** — e.g. the same
entity ending up with both ``user likes Python`` and ``user prefers Python``.

This task adds **standing-stock semantic dedup**, designed as a sibling
of :mod:`octop_memory.pipeline.lifecycle.gc`: a bounded, dry-run-able,
fully-journaled lifecycle pass that cron and CLI share through one
:func:`run_consolidation` entry point.

Pipeline per entity (``atom_count >= min_atoms`` only):

1. List live, source-eligible atoms (``include_deprecated=False``, capped at 200 like
   ``check_duplicate`` — wider entities are pathological, skip).
2. Compare normalized assertions within the same provenance and scope.
   Only an exact match can authorize an automatic merge.
3. If an ``llm_hook`` is supplied, use Jaccard to select possible
   paraphrases for confirmation within budget. Contradictions, changes
   and exceptions cannot be merged by a model verdict.
4. **Cluster** confirmed pairs via union-find.
5. **Pick keeper** per cluster: importance > confidence > newer
   ``occurred_at`` > newer ``created_at``.
6. **Deprecate** the losers via :meth:`Memory.supersede_atom` pointing
   at the keeper, journaling each (``consolidate``).
7. Any deprecation on an entity → :meth:`Memory.mark_entity_page_dirty`
   so the summary regenerates from the clean set.

The back half of cleanup (deprecate → delayed GC reclaim → page regen)
is already end-to-end; this module only does **detect + mark
deprecated**. The existing ``gc._gc_deprecated_atoms`` reclaims the
rows after the 90-day window.

Each pass is bounded by ``max_entities`` and ``max_llm_calls`` so a
single tick can't lock the database or blow the LLM budget.
"""

from __future__ import annotations

import logging
import uuid
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import cache
from typing import TYPE_CHECKING

from octop_memory.domain.alias import normalize_alias
from octop_memory.domain.evidence_values import value_risk
from octop_memory.domain.identity import UNASSIGNED_ENTITY_ID, transcript_speaker
from octop_memory.domain.retention import eligible_origins
from octop_memory.pipeline.promotion.comparison import different_objects, direct_opposition
from octop_memory.pipeline.recall.suppress import near_duplicate
from octop_memory.types import AtomCard, ConfidenceLevel, ImportanceLevel, JournalEntry

if TYPE_CHECKING:
    from octop_memory.core import Memory
    from octop_memory.pipeline.promotion.checks import LLMEscalationHook


_LOG = logging.getLogger(__name__)


DEFAULT_MIN_ATOMS = 2
"""Entities with fewer live atoms than this can't have intra-entity
duplicates, so we skip them outright."""

DEFAULT_JACCARD_PREFILTER = 0.6
"""Minimum token overlap before optional paraphrase confirmation."""

DEFAULT_MAX_ENTITIES = 200
"""Soft cap on entities processed per pass so a single tick can't lock
the database on a huge namespace. Caller can run multiple passes."""

DEFAULT_MAX_LLM_CALLS = 50
"""Budget cap on ``same_assertion`` calls per pass."""

DEFAULT_ATOM_SCAN_LIMIT = 200
"""Matches ``check_duplicate`` — entities wider than this are
pathological; we'd rather skip dedup than scan unbounded."""


# Rank maps for keeper selection (higher = preferred). Mirrors the
# ordering rerank.py uses but kept local: we only need the ordinal, not
# the calibrated factor weight.
_IMPORTANCE_RANK: dict[ImportanceLevel, int] = {"low": 0, "medium": 1, "high": 2}
_CONFIDENCE_RANK: dict[ConfidenceLevel, int] = {"low": 0, "medium": 1, "high": 2}


@dataclass
class ConsolidationStats:
    """Per-pass counters. ``dry_run`` reports what *would* happen."""

    entities_scanned: int = 0
    duplicate_clusters_found: int = 0
    atoms_deprecated: int = 0
    llm_calls: int = 0
    journal_rows_added: int = 0
    started_at: datetime | None = None
    finished_at: datetime | None = None
    dry_run: bool = False


@dataclass
class DuplicateCluster:
    """One resolved cluster of duplicate atoms within a single entity.

    Self-contained so callers (journal + CLI dry-run printer) need no
    second DB read: it carries the keeper's assertion and each loser's
    ``(atom_id, assertion)``.
    """

    entity_id: str
    keeper_id: str
    keeper_assertion: str
    confirmed_by: str  # "rule" (normalized equality) | "auto" (LLM-confirmed)
    losers: list[tuple[str, str]] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def run_consolidation(
    memory: Memory,
    *,
    llm_hook: LLMEscalationHook | None = None,
    entity_type: str | None = None,
    min_atoms: int = DEFAULT_MIN_ATOMS,
    jaccard_prefilter: float = DEFAULT_JACCARD_PREFILTER,
    max_entities: int = DEFAULT_MAX_ENTITIES,
    max_llm_calls: int = DEFAULT_MAX_LLM_CALLS,
    dry_run: bool = False,
    when: datetime | None = None,
    on_cluster: Callable[[DuplicateCluster], None] | None = None,
) -> ConsolidationStats:
    """Run one intra-entity semantic-dedup pass over the namespace.

    With ``llm_hook=None`` only normalized exact duplicates are merged.
    Supplying a hook allows paraphrase confirmation above the Jaccard
    prefilter, subject to ``max_llm_calls``.

    Set ``dry_run=True`` to compute the clusters and counters without
    calling ``supersede_atom`` / ``mark_entity_page_dirty`` / writing
    journal rows — same semantics as ``gc.run_gc(dry_run=True)``.

    ``on_cluster`` (if given) is invoked once per resolved cluster
    *before* any mutation, so a dry-run caller can print exactly what
    would be merged.
    """
    stats = ConsolidationStats(started_at=datetime.now(UTC), dry_run=dry_run)
    now = when or datetime.now(UTC)

    entities = memory.list_entities(entity_type=entity_type, limit=max_entities)  # type: ignore[arg-type]
    for entity in entities:
        # The neutral anchor satisfies an FK. It cannot establish that two
        # similar statements describe the same person or even the same topic.
        if entity.id == UNASSIGNED_ENTITY_ID or entity.atom_count < min_atoms:
            continue
        stats.entities_scanned += 1
        clusters = _consolidate_entity(
            memory,
            entity_id=entity.id,
            llm_hook=llm_hook,
            jaccard_prefilter=jaccard_prefilter,
            max_llm_calls=max_llm_calls,
            stats=stats,
        )
        if not clusters:
            continue

        for cluster in clusters:
            if on_cluster is not None:
                if not _cluster_is_current(memory, cluster):
                    continue
                on_cluster(cluster)
            # No transaction across model calls or a host callback. Either
            # can invalidate the proposed keeper while this pass is running.
            with memory.backend.transaction():
                if not _cluster_is_current(memory, cluster):
                    continue
                stats.duplicate_clusters_found += 1
                changed = False
                for loser_id, loser_assertion in cluster.losers:
                    if not dry_run and not memory.supersede_atom(
                        loser_id, new_atom_id=cluster.keeper_id, deprecated_at=now
                    ):
                        continue
                    _journal(
                        memory,
                        keeper_id=cluster.keeper_id,
                        loser_id=loser_id,
                        entity_id=cluster.entity_id,
                        loser_assertion=loser_assertion,
                        actor=cluster.confirmed_by,
                        when=now,
                        stats=stats,
                        dry_run=dry_run,
                    )
                    stats.atoms_deprecated += 1
                    changed = True
                if changed and not dry_run:
                    memory.mark_entity_page_dirty(entity.id, when=now)

    stats.finished_at = datetime.now(UTC)
    return stats


# ---------------------------------------------------------------------------
# Single-entity work
# ---------------------------------------------------------------------------


def _cluster_is_current(memory: Memory, cluster: DuplicateCluster) -> bool:
    expected = {cluster.keeper_id: cluster.keeper_assertion, **dict(cluster.losers)}
    current = memory.live_atoms_by_id(list(expected))
    return (
        len(current) == len(expected)
        and all(a.entity_id == cluster.entity_id and a.assertion == expected[a.id] for a in current.values())
        and len(eligible_origins(memory.backend, list(current.values()))) == len(expected)
    )


def _merge_context(memory: Memory, atom: AtomCard) -> tuple[object, ...] | None:
    """A shared entity alone cannot identify the author or a scoped exception."""
    raw = memory.get_raw(atom.quote_event_id)
    author = None
    if raw is not None:
        speaker = transcript_speaker(raw)
        author = (raw.host, raw.user or (raw.session_id, raw.thread_id), speaker)
    candidate = memory.get_candidate(atom.candidate_id)
    if candidate is None:
        return (author,)  # Legacy atoms without an extraction record.
    fields = candidate.payload
    if fields.get("relation", "new") not in ("new", "repeat") or fields.get("model_deferred"):
        return None
    return (
        author,
        candidate.candidate_type,
        candidate.subject_entity_type,
        candidate.subject_is_owner,
        normalize_alias(candidate.subject_name),
        fields.get("scope"),
        fields.get("aspect"),
        fields.get("value"),
    )


def _consolidate_entity(
    memory: Memory,
    *,
    entity_id: str,
    llm_hook: LLMEscalationHook | None,
    jaccard_prefilter: float,
    max_llm_calls: int,
    stats: ConsolidationStats,
) -> list[DuplicateCluster]:
    """Detect duplicate clusters within one entity.

    Detect duplicate clusters within one entity. No mutation here —
    the caller performs deprecation so dry-run stays trivial.
    """
    atoms = memory.list_atoms(
        entity_id=entity_id,
        include_deprecated=False,
        limit=DEFAULT_ATOM_SCAN_LIMIT,
    )
    allowed = eligible_origins(memory.backend, atoms)
    atoms = [a for a in atoms if a.id in allowed]
    if len(atoms) < DEFAULT_MIN_ATOMS:
        return []

    uf = _UnionFind(atom.id for atom in atoms)
    by_id = {atom.id: atom for atom in atoms}
    signatures = {a.id: normalize_alias(a.assertion) for a in atoms}

    @cache
    def context(atom_id: str) -> tuple[object, ...] | None:
        # Only inspect sources that have a plausible peer, at most once each.
        return _merge_context(memory, by_id[atom_id])

    confirmed: Counter[str] = Counter()

    for i in range(len(atoms)):
        for j in range(i + 1, len(atoms)):
            a, b = atoms[i], atoms[j]
            left, right = signatures[a.id], signatures[b.id]
            if not left or not right or (left != right and (llm_hook is None or stats.llm_calls >= max_llm_calls)):
                continue
            if not near_duplicate(left, right, jaccard_prefilter):
                continue
            if (origin := context(a.id)) is None or origin != context(b.id):
                continue
            quotes = normalize_alias(a.verbatim_quote), normalize_alias(b.verbatim_quote)
            if left == right:
                # An old extractor may have dropped a qualifier from one
                # assertion. Comparing identical claims cannot recover it.
                if quotes[0] != quotes[1]:
                    continue
            else:
                if (
                    llm_hook is None
                    or direct_opposition(left, right)
                    or direct_opposition(*quotes)
                    or different_objects(a, b)
                    or value_risk(left, right)
                    or memory.live_atoms_by_id([a.id, b.id]) != {a.id: a, b.id: b}
                    or len(eligible_origins(memory.backend, (a, b))) != 2
                ):
                    continue
                stats.llm_calls += 1
                if llm_hook.same_assertion(candidate_assertion=a.assertion, existing_assertion=b.assertion) is not True:
                    continue
            uf.union(a.id, b.id)
            confirmed.update((a.id, b.id))

    clusters: list[DuplicateCluster] = []
    for member_ids in uf.groups():
        if len(member_ids) < DEFAULT_MIN_ATOMS:
            continue
        # A vague paraphrase must not join two conflicting alternatives.
        # Each pair is visited once, so only accept fully confirmed groups.
        if any(confirmed[mid] != len(member_ids) - 1 for mid in member_ids):
            continue
        members = [by_id[mid] for mid in member_ids]
        keeper = max(members, key=_keeper_sort_key)
        paraphrases = len({signatures[mid] for mid in member_ids}) > 1
        clusters.append(
            DuplicateCluster(
                entity_id=entity_id,
                keeper_id=keeper.id,
                keeper_assertion=keeper.assertion,
                confirmed_by="auto" if paraphrases else "rule",
                losers=[(m.id, m.assertion) for m in members if m.id != keeper.id],
            )
        )
    return clusters


def _keeper_sort_key(atom: AtomCard) -> tuple[int, int, datetime, datetime]:
    """Higher tuple wins: importance > confidence > newer occurred_at > newer created_at."""
    return (
        _IMPORTANCE_RANK.get(atom.importance, 0),
        _CONFIDENCE_RANK.get(atom.confidence, 0),
        atom.occurred_at,
        atom.created_at,
    )


# ---------------------------------------------------------------------------
# Union-Find
# ---------------------------------------------------------------------------


class _UnionFind:
    """Minimal union-find over atom ids for clustering confirmed pairs."""

    def __init__(self, ids: Iterable[str]) -> None:
        self._parent: dict[str, str] = {i: i for i in ids}

    def find(self, x: str) -> str:
        root = x
        while self._parent[root] != root:
            root = self._parent[root]
        # Path compression.
        while self._parent[x] != root:
            self._parent[x], x = root, self._parent[x]
        return root

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self._parent[ra] = rb

    def groups(self) -> list[list[str]]:
        buckets: dict[str, list[str]] = {}
        for node in self._parent:
            buckets.setdefault(self.find(node), []).append(node)
        return list(buckets.values())


# ---------------------------------------------------------------------------
# Journaling
# ---------------------------------------------------------------------------


def _journal(
    memory: Memory,
    *,
    keeper_id: str,
    loser_id: str,
    entity_id: str,
    loser_assertion: str,
    actor: str,
    when: datetime,
    stats: ConsolidationStats,
    dry_run: bool,
) -> None:
    """Append a ``consolidate`` journal row for one deprecated atom.

    Dry-run counts the would-be write but persists nothing — keeps the
    journal clean from what-if passes (same as ``gc._journal``).
    """
    if dry_run:
        stats.journal_rows_added += 1
        return
    memory.append_journal(
        JournalEntry(
            id=str(uuid.uuid4()),
            timestamp=when,
            action="consolidate",
            actor=actor,  # type: ignore[arg-type]
            target_entity_id=entity_id,
            target_atom_id=loser_id,
            before={"assertion": loser_assertion},
            after={"superseded_by": keeper_id},
            note=f"semantic duplicate; superseded by {keeper_id}",
        )
    )
    stats.journal_rows_added += 1


__all__ = [
    "DEFAULT_ATOM_SCAN_LIMIT",
    "DEFAULT_JACCARD_PREFILTER",
    "DEFAULT_MAX_ENTITIES",
    "DEFAULT_MAX_LLM_CALLS",
    "DEFAULT_MIN_ATOMS",
    "ConsolidationStats",
    "DuplicateCluster",
    "run_consolidation",
]
