"""Relational topic projection shared by both storage engines."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

from octop_memory.domain.alias import normalize_alias
from octop_memory.domain.topics import normalize_topics, topic_id
from octop_memory.storage.backends import MemoryBackend
from octop_memory.types import AtomCard, Topic

TOPIC_MIGRATION = "atom_topics.v1"


def topic_rows(atom_id: str, names: Sequence[str]) -> list[tuple[str, str, str, int]]:
    return [(atom_id, topic_id(name), name, i) for i, name in enumerate(normalize_topics(names))]


def candidate_topics(atom: AtomCard, candidate: dict[str, Any] | None) -> list[str]:
    """The immutable candidate seeds a new Atom. Explicit retags only touch the projection."""
    if candidate is None:
        return []
    values = candidate["topics"]
    if values is not None:
        return (
            [name for name in values if isinstance(name, str) and "\x00" not in name]
            if isinstance(values, list)
            else []
        )
    # Old JSONL exports omit leaves. Only Memory.store(topic=...) wrote the
    # topic as both the title and the second search term. An entity name,
    # a candidate title or an arbitrary pair of search terms alone is unsafe.
    if (
        candidate["extractor_version"] == "manual/v1"
        and candidate["promotion_reason"] == "Manual Memory.store() write"
        and len(atom.search_terms) == 2
        and candidate["title"] == atom.search_terms[1]
    ):
        return [atom.search_terms[1]]
    return []


def legacy_anchors(rows: Iterable[Any]) -> set[str]:
    """Only suppress a name if every attached atom confirms the old topic convention."""
    confirmed: set[str] = set()
    excluded: set[str] = set()
    for row in rows:
        label = normalize_alias(row["label"] or "")
        if label and label == normalize_alias(row["canonical_name"]):
            confirmed.add(row["entity_id"])
        else:
            excluded.add(row["entity_id"])
    return confirmed - excluded


def merge_topics(backend: MemoryBackend, keeper: str, duplicate: str) -> None:
    """Union the links when deduplication retires a source atom, preserving its history."""
    names = backend.atom_topic_names(atom_ids=[duplicate, keeper])
    extra = names.get(duplicate)
    if not extra:
        return
    existing = names.get(keeper, [])
    backend.set_atom_topics(keeper, [*existing, *extra])
    if not existing and (leaf := backend.get_node_by_atom_id(keeper)):
        backend.update_node(leaf.id, topic=extra[0])


def read_topics(rows: Iterable[Any]) -> list[Topic]:
    return [Topic(id=row["topic_id"], name=row["name"], atom_count=row["atom_count"]) for row in rows]


def group_topic_names(rows: Iterable[Any]) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for row in rows:
        result.setdefault(row["atom_id"], []).append(row["name"])
    return result
