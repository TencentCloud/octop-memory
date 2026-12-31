"""Namespace, retention and upgrade parity of the Atom ↔ Topic projection."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from octop_memory.domain.topics import topic_id
from octop_memory.storage.backends.sqlite import SqliteMemoryBackend
from octop_memory.storage.backends.topics import TOPIC_MIGRATION
from octop_memory.types import AtomCard, Candidate, MemoryNode

_NOW = datetime(2026, 4, 6, tzinfo=UTC)
_WIDE_ATLAS = "ＡＴＬＡＳ"  # noqa: RUF001 - deliberate NFKC coverage


@pytest.fixture(params=["sqlite", "postgres"])
def open_store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Callable[..., Any]]:
    prefix = f"topics_{uuid.uuid4().hex[:12]}"
    backends: list[Any] = []

    def create(suffix: str = "") -> Any:
        backend: Any
        if request.param == "sqlite":
            backend = SqliteMemoryBackend(prefix + suffix, tmp_path / "topics.sqlite")
        else:
            dsn = request.getfixturevalue("postgres_dsn")
            from octop_memory.storage.backends.postgres import PostgresMemoryBackend

            backend = PostgresMemoryBackend(prefix + suffix, dsn)
        backends.append(backend)
        return backend

    try:
        yield create
    finally:
        for backend in backends:
            if not backend._closed and request.param == "postgres":
                backend.purge_namespace()
            backend.close()


def _atom(key: str, *, entity: str = "first") -> AtomCard:
    return AtomCard(
        id=key,
        entity_id=entity,
        candidate_id=f"cand-{key}",
        raw_event_ids=["source"],
        assertion="Release in April",
        verbatim_quote="Release in April",
        quote_event_id="source",
        search_terms=["Atlas"],
        occurred_at=_NOW,
        confidence="high",
        importance="medium",
        created_at=_NOW,
    )


def _candidate(atom: AtomCard, **payload: object) -> Candidate:
    return Candidate(
        id=atom.candidate_id,
        raw_event_ids=atom.raw_event_ids,
        candidate_type="Fact",
        status="promoted",
        title="Atlas",
        assertion=atom.assertion,
        verbatim_quote=atom.verbatim_quote,
        quote_event_id=atom.quote_event_id,
        subject_name="Atlas",
        subject_entity_type="Fact",
        target_entity_id=atom.entity_id,
        confidence="high",
        importance="medium",
        recommended_action="promote",
        promotion_reason="Manual Memory.store() write",
        extractor_version="manual/v1",
        created_at=_NOW,
        payload=payload,
    )


def _leaf(atom: AtomCard, label: str | None) -> MemoryNode:
    return MemoryNode(
        id=f"leaf-{atom.id}",
        parent_id=None,
        level="leaf",
        atom_id=atom.id,
        content="",
        topic=label,
        conversation_id=None,
        created_at=_NOW,
        updated_at=_NOW,
    )


def test_projection_has_independent_membership_across_entities_and_namespaces(open_store: Callable[..., Any]) -> None:
    backend = open_store()
    other = open_store("_other")
    a, b, c = _atom("a"), _atom("b", entity="second"), _atom("c")
    candidate = _candidate(a, topics=["  Research ", _WIDE_ATLAS, "", "atlas", 7])
    backend.save_candidate(candidate)
    for atom in (a, b, c):
        backend.save_atom(atom)
    backend.set_atom_topics(b.id, ["Atlas"])
    other.save_atom(a)
    other.set_atom_topics(a.id, ["private"])
    assert backend.get_candidate(candidate.id) == candidate
    assert backend.atom_topic_names() == {"a": ["Research", _WIDE_ATLAS], "b": ["Atlas"]}
    assert backend.atom_topic_names(atom_ids=[]) == {}
    assert backend.atom_topic_names(atom_ids=["a", "a", "absent"]) == {"a": ["Research", _WIDE_ATLAS]}
    assert other.atom_topic_names() == {"a": ["private"]}
    assert [topic.atom_count for topic in backend.topics_for_atom("a")] == [1, 2]
    assert [topic.name for topic in backend.list_topics(limit=1)] == ["Atlas"]
    assert [atom.id for atom in backend.atoms_for_topic(" ATLAS ")] == ["b", "a"]
    assert backend.atoms_for_topic("private") == []
    assert other.atoms_for_topic("Atlas") == []
    assert backend.match_topic_ids([topic_id("private"), topic_id("research")]) == {topic_id("research"): "Research"}
    assert backend.match_topic_ids([]) == {}
    assert backend.search_atom_terms(
        ["Release"], topic_ids=[topic_id("research"), topic_id("Atlas")], entity_ids=["first"]
    ) == [a]
    assert backend.search_atom_terms([], topic_ids=[topic_id("atlas")], entity_ids=["second"], limit=1) == [b]
    with pytest.raises(ValueError, match="atom_id"):
        backend.set_atom_topics("missing", ["bad"])
    with pytest.raises(RuntimeError), backend.transaction():
        backend.set_atom_topics("a", ["temporary"])
        raise RuntimeError("abort edit")
    assert backend.atom_topic_names(atom_ids=["a"]) == {"a": ["Research", _WIDE_ATLAS]}
    backend.deprecate_atom("a", deprecated_at=_NOW)
    assert backend.match_topic_ids([topic_id("research")]) == {}
    assert [topic.atom_count for topic in backend.topics_for_atom("a")] == [0, 1]
    assert backend.atoms_for_topic("Atlas") == [b]
    assert backend.delete_deprecated_atoms(before=_NOW + timedelta(days=1), limit=1) == 1
    assert backend.atom_topic_names() == {"b": ["Atlas"]}
    assert other.atom_topic_names() == {"a": ["private"]}


def test_old_package_fallback_requires_complete_manual_signature(open_store: Callable[..., Any]) -> None:
    backend = open_store()
    for key in ("legacy", "inferred", "untagged", "malformed"):
        atom = _atom(key)
        if key != "untagged":
            atom.search_terms.append("Atlas")
        candidate = _candidate(atom)
        if key == "inferred":
            candidate = replace(candidate, extractor_version="v2.6")
        if key == "malformed":
            candidate = replace(candidate, payload={"topics": "Atlas"})
        backend.save_candidate(candidate)
        backend.save_atom(atom)
    assert backend.atom_topic_names() == {"legacy": ["Atlas"]}


def test_backfill_only_explicit_leaf_labels_once_on_open(open_store: Callable[..., Any]) -> None:
    old = open_store()
    label = "".join(str(uuid.uuid4()) for _ in range(120))
    a, b = _atom("a"), _atom("b")
    for atom, topic in ((a, label), (b, None)):
        old.save_candidate(_candidate(atom))
        old.save_atom(atom)
        old.save_node(_leaf(atom, topic))
    old.save_node(replace(_leaf(b, "branch"), level="branch", id="branch", atom_id=None))
    # Reproduce the v3 store shape without deleting a shared PostgreSQL table.
    if isinstance(old, SqliteMemoryBackend):
        with old.transaction():
            old._conn.execute(f"DROP TABLE {old._ns}_atom_topics")
            old._conn.execute(f"DELETE FROM {old._ns}_meta WHERE key = ?", (TOPIC_MIGRATION,))
    else:
        with old._cursor() as cur:
            cur.execute("DELETE FROM meta WHERE key = %s", (old._meta_key(TOPIC_MIGRATION),))
    old.close()
    upgraded = open_store()
    assert upgraded.atom_topic_names() == {"a": [label]}
    assert upgraded.get_atom("a") == a
    assert upgraded.atoms_for_topic(label) == [a]
    # Leave the old tree row untouched. A second open must not resurrect an unbound link.
    upgraded.set_atom_topics("a", [])
    upgraded.close()
    assert open_store().atom_topic_names() == {}


def test_duplicate_reparenting_carries_topics_to_keeper_and_preserves_old_evidence(
    open_store: Callable[..., Any],
) -> None:
    backend = open_store()
    source, keeper = _atom("a"), _atom("b", entity="second")
    for atom in (source, keeper):
        backend.save_atom(atom)
        backend.save_node(_leaf(atom, None))
    backend.set_atom_topics("a", ["Launch", "Review"])
    assert backend.migrate_atoms_to_entity("first", "second") == 0
    assert backend.atom_topic_names() == {"a": ["Launch", "Review"], "b": ["Launch", "Review"]}
    assert backend.get_node_by_atom_id("b").topic == "Launch"
    assert backend.atoms_for_topic("Launch") == [keeper]


def test_postgres_explicit_legacy_merge_projects_only_new_leaves(postgres_dsn: str) -> None:
    """A 0.9.x merge may occur long after the destination's v4 upgrade."""
    import psycopg
    from psycopg.conninfo import make_conninfo

    from octop_memory.storage.backends.postgres import PostgresMemoryBackend

    name = f"octop_memory_topics_{uuid.uuid4().hex[:12]}"
    with psycopg.connect(postgres_dsn, autocommit=True) as conn:
        conn.execute(f'CREATE DATABASE "{name}"')
    dsn = make_conninfo(postgres_dsn, dbname=name)
    try:
        a, b = _atom("a"), _atom("b")
        old = PostgresMemoryBackend("merge_test", dsn)
        try:
            for atom in (a, b):
                old.save_atom(atom)
                old.save_node(_leaf(atom, "Legacy"))
        finally:
            old.close()
        with psycopg.connect(dsn) as conn:
            conn.execute("ALTER SCHEMA octop_memory RENAME TO harness_memory")
            conn.execute("DROP TABLE harness_memory.atom_topics")
        # Start another namespace, then seed a conflicting leaf as in a partial upgrade.
        PostgresMemoryBackend("other", dsn).close()
        with psycopg.connect(dsn) as conn:
            conn.execute(
                """INSERT INTO octop_memory.memory_nodes (namespace, id, level, atom_id, content, topic)
                   SELECT namespace, id, level, atom_id, content, topic FROM harness_memory.memory_nodes
                   WHERE atom_id = 'b'"""
            )
        current = PostgresMemoryBackend("merge_test", dsn)
        try:
            assert current.merge_legacy_schema(dry_run=True)["status"] == "dry_run"
            assert current.atom_topic_names() == {}
            assert current.merge_legacy_schema(dry_run=False)["status"] == "merged"
            assert current.atom_topic_names() == {"a": ["Legacy"]}
        finally:
            current.close()
    finally:
        with psycopg.connect(postgres_dsn, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
