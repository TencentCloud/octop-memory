"""Owner identity and explicit topic links survive portable operations."""

from __future__ import annotations

import json
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from octop_memory import Memory, MemoryService
from octop_memory.operations.migration.export import export_namespace
from octop_memory.operations.migration.import_ import import_namespace
from octop_memory.operations.migration.portable import SourceInfo, adopt, pack, pack_memory, read_manifest
from octop_memory.operations.migration.rename import apply_rename, plan_rename


def _sqlite(path: Path, namespace: str) -> Memory:
    return Memory(namespace=namespace, backend_config={"db_path": str(path)})


@pytest.fixture(params=["sqlite", "postgres"])
def destination(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Memory]:
    if request.param == "sqlite":
        with closing(_sqlite(tmp_path / "destination.sqlite", "target")) as memory:
            yield memory
        return
    dsn = request.getfixturevalue("postgres_dsn")
    with closing(
        Memory(namespace=f"roles_{uuid.uuid4().hex[:12]}", backend="postgres", backend_config={"dsn": dsn})
    ) as memory:
        try:
            yield memory
        finally:
            memory.backend.purge_namespace()


@pytest.mark.parametrize("wire", ["legacy", "current", "explicit_role"])
def test_import_owner_and_namesake_by_id(destination: Memory, tmp_path: Path, wire: str) -> None:
    path = tmp_path / "dump.jsonl"
    with closing(_sqlite(tmp_path / "origin.sqlite", "origin")) as memory:
        owner_atom, owner, _ = memory.create_atom("I like tea.", entity_name="Alex", entity_type="User", topics=["old"])
        other_atom, other, _ = memory.create_atom(
            "I like tea.", entity_name="Alex", entity_type="Person", topics=["old"]
        )
        memory.set_atom_topics(owner_atom.id, ["Tea", "Drinks"])
        memory.set_atom_topics(other_atom.id, [])
        memory.deprecate_atom(owner_atom.id)
        export_namespace(memory, path)
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    for row in rows:
        data = row["data"]
        if row["table"] in {"entities", "candidates", "aliases"}:
            prefix = "subject_" if row["table"] == "candidates" else ""
            kind, role = f"{prefix}entity_type", f"{prefix}is_owner"
            assert data[kind] == ("User" if data[role] else "Person")
            if wire == "legacy":
                del data[role]
                if prefix:
                    data["payload"].pop("topics", None)
            elif wire == "explicit_role":
                data[kind] = "Person"
        if row["table"] == "atoms" and wire == "legacy":
            del data["topics"]
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    summary = import_namespace(destination, path)
    assert not summary.errors
    assert {p.id: p.is_owner for p in destination.list_entities(entity_type="Person")} == {
        owner.id: True,
        other.id: False,
    }
    assert [p.id for p in destination.list_entities(entity_type="User")] == [owner.id]
    assert {a.entity_id: a.is_owner for a in destination.list_aliases()} == {owner.id: True, other.id: False}
    for atom, account in [(owner_atom, True), (other_atom, False)]:
        candidate = destination.get_candidate(atom.candidate_id)
        assert candidate.subject_entity_type == "Person" and candidate.subject_is_owner is account
        assert destination.get_atom(atom.id).entity_id == atom.entity_id
    expected = [] if wire == "legacy" else ["Tea", "Drinks"]
    assert [t.name for t in destination.topics_for_atom(owner_atom.id)] == expected
    assert not destination.topics_for_atom(other_atom.id)
    assert not destination.list_topics()  # the tagged atom is historical
    round_trip = tmp_path / "round-trip.jsonl"
    export_namespace(destination, round_trip)
    restored = [json.loads(line) for line in round_trip.read_text().splitlines()]
    assert {r["data"]["id"]: r["data"]["topics"] for r in restored if r["table"] == "atoms"} == {
        owner_atom.id: expected,
        other_atom.id: [],
    }


def test_legacy_manual_topics_require_evidence(destination: Memory, tmp_path: Path) -> None:
    path = tmp_path / "legacy.jsonl"
    with closing(_sqlite(tmp_path / "origin.sqlite", "origin")) as memory:
        atom, _, _ = memory.create_atom("Use blue.", entity_name="Design", entity_type="Fact")
        other, _, _ = memory.create_atom("Use black.", entity_name="Other", entity_type="Fact")
        export_namespace(memory, path)
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    for row in rows:
        data = row["data"]
        if row["table"] == "atoms":
            del data["topics"]
            data["search_terms"] = ["Design", "Design"]
        if row["table"] == "candidates":
            data["payload"] = {}
            data["title"] = "Design"
            data["extractor_version"] = "manual/v1"
            if data["id"] == atom.candidate_id:
                data["promotion_reason"] = "Manual Memory.store() write"
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    assert not import_namespace(destination, path).errors
    assert [a.id for a in destination.atoms_for_topic("design")] == [atom.id]
    assert not destination.topics_for_atom(other.id)


def test_pack_upgrades_only_snapshot_and_adopts_namesakes(tmp_path: Path) -> None:
    db = tmp_path / "origin.sqlite"
    out = tmp_path / "export.hmpkg"
    with closing(_sqlite(db, "origin")) as memory:
        atom, owner, _ = memory.create_atom("I prefer tea.", entity_name="Alex", entity_type="User")
        memory.set_atom_topics(atom.id, ["Drinks"])
        _, other, _ = memory.create_atom("I prefer milk.", entity_name="Alex", entity_type="Person")
    # Simulate a pre-upgrade store whose only authoritative label is on the leaf.
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("DROP TABLE origin_atom_topics")
        conn.execute("DELETE FROM origin_meta WHERE key = 'atom_topics.v1'")
        conn.commit()
        pack(SourceInfo(host_kind="agent", db_path=str(db), namespace="origin"), out=out)
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'origin_atom_topics'").fetchone()
    target = tmp_path / "target.sqlite"
    report = adopt(out, "openclaw:target", target_db_path=target)
    assert not report.errors
    with closing(_sqlite(target, "target")) as restored:
        assert restored.get_entity(owner.id).is_owner
        assert not restored.get_entity(other.id).is_owner
        assert [a.id for a in restored.atoms_for_topic("drinks")] == [atom.id]


def test_namespace_copy_keeps_local_topic_constraints(tmp_path: Path) -> None:
    db = tmp_path / "copy.sqlite"
    with closing(_sqlite(db, "origin")) as memory:
        atom, _, _ = memory.create_atom(
            "I prefer tea.", entity_name="Alex", entity_type="User", topics=["Tea", "Drinks"]
        )
    apply_rename(plan_rename(db, src_namespace="origin", dst_namespace="target", mode="copy"))
    with closing(_sqlite(db, "target")) as copied:
        assert [t.name for t in copied.topics_for_atom(atom.id)] == ["Tea", "Drinks"]
        assert copied.upgrade_search_index()
        copied.deprecate_atom(atom.id)
        assert copied.delete_deprecated_atoms(before=datetime.now(UTC) + timedelta(days=1), limit=10) == 1
        assert copied.backend.atom_topic_names() == {}
    with closing(_sqlite(db, "origin")) as source:
        assert [t.name for t in source.topics_for_atom(atom.id)] == ["Tea", "Drinks"]


def test_dry_run_and_backup_preserve_pre_upgrade_target_with_wal(tmp_path: Path) -> None:
    source, target, out = tmp_path / "source.sqlite", tmp_path / "target.sqlite", tmp_path / "export.hmpkg"
    with closing(_sqlite(source, "origin")) as memory:
        memory.store("Bring tea.", topic="Drinks")
    pack(SourceInfo(host_kind="agent", db_path=str(source), namespace="origin"), out=out)
    with closing(_sqlite(target, "target")) as existing:
        existing.create_atom("Prefer coffee.", entity_name="Alex", entity_type="User")
    with closing(sqlite3.connect(target)) as conn:
        conn.execute("DROP TABLE target_atom_topics")
        conn.execute("DELETE FROM target_meta WHERE key = 'atom_topics.v1'")
        conn.execute("INSERT INTO target_meta(key, value) VALUES ('wal-test', 'committed')")
        conn.commit()
        assert adopt(out, "openclaw:target", target_db_path=target, dry_run=True).dry_run
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'target_atom_topics'").fetchone()
        assert not adopt(out, "openclaw:target", target_db_path=target).errors
        assert adopt(out, "openclaw:target", target_db_path=target).already_adopted
    with closing(sqlite3.connect(target.with_suffix(".pre-migrate.bak"))) as backup:
        assert backup.execute("SELECT value FROM target_meta WHERE key = 'wal-test'").fetchone() == ("committed",)
        assert not backup.execute("SELECT 1 FROM sqlite_master WHERE name = 'target_atom_topics'").fetchone()
    with closing(_sqlite(target, "target")) as restored:
        assert [a.assertion for a in restored.atoms_for_topic("Drinks")] == ["Bring tea."]
        assert restored.list_entities(entity_type="User")[0].canonical_name == "Alex"


@pytest.mark.parametrize("named", [True, False])
def test_manual_review_does_not_retire_a_namesake(destination: Memory, named: bool) -> None:
    owner, account, _ = destination.create_atom(
        "I like tea.", entity_name="Alex", entity_type="User", topics=["Drinks"]
    )
    other, _, _ = destination.create_atom("I like tea.", entity_name="Alex", entity_type="Person")
    quote = "Alex prefers water." if named else "I prefer water."

    class OverconfidentModel:
        def call_llm(self, prompt: str, **kwargs: Any) -> str:
            facts = json.loads(prompt)["atoms"]
            assert {f["id"]: f["is_owner"] for f in facts} == {owner.id: True, other.id: False}
            return json.dumps(
                {
                    "matches": [
                        {
                            "atom_id": fact["id"],
                            "relation": "conflict",
                            "document": "USER.md",
                            "quote": quote,
                            "confidence": "high",
                            "same_subject": True,
                            "same_scope": True,
                        }
                        for fact in facts
                    ],
                }
            )

    report = MemoryService(destination, llm=OverconfidentModel()).reconcile_manual_documents({"USER.md": quote})
    assert report["status"] == "uncertain"
    assert destination.get_atom(other.id).deprecated_at is None
    if named:
        assert report["conflicts"] == 0
        assert destination.get_atom(owner.id).deprecated_at is None
    else:
        assert report["conflicts"] == 1
        candidate = destination.get_candidate(report["candidate_ids"][0])
        assert candidate.subject_is_owner and candidate.subject_entity_type == "Person"
        assert candidate.target_entity_id == account.id
        assert candidate.payload["topics"] == ["Drinks"]


def test_pack_memory_exports_without_credentials_and_round_trips(destination: Memory, tmp_path: Path) -> None:
    destination.store("Remember green tea.", topic="Drinks")
    out = tmp_path / "open-memory.hmpkg"
    phases: list[str] = []

    summary = pack_memory(
        destination,
        out=out,
        host_kind="agent",
        agent_name="main",
        progress=lambda _done, _total, phase: phases.append(phase),
    )

    assert summary.source_namespace == destination.namespace
    assert summary.total_rows > 0
    assert phases[0] == "exporting"
    assert phases[-1] == "done"

    manifest = read_manifest(out)
    assert manifest["source_namespace"] == destination.namespace
    assert manifest["source_db_path"] == ""
    assert manifest["agent_name"] == "main"
    assert "postgres://" not in json.dumps(manifest)
    assert "postgresql://" not in json.dumps(manifest)

    target = tmp_path / "adopted.sqlite"
    report = adopt(out, "openclaw:adopted", target_db_path=target)
    assert not report.errors
    with closing(_sqlite(target, "adopted")) as restored:
        assert [a.assertion for a in restored.atoms_for_topic("Drinks")] == ["Remember green tea."]


def test_pack_memory_rejects_empty_namespace(tmp_path: Path) -> None:
    with closing(_sqlite(tmp_path / "empty.sqlite", "empty_ns")) as memory:
        out = tmp_path / "empty.hmpkg"
        with pytest.raises(ValueError, match="nothing to migrate"):
            pack_memory(memory, out=out)
        assert not out.exists()
