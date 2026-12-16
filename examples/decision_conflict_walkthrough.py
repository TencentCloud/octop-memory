"""Replace a decision and trace active recall back to its history and evidence.

Run from a development checkout:
    uv run python examples/decision_conflict_walkthrough.py

Uses synthetic data in a temporary SQLite database: no LLM, network or keys.
This demonstrates an explicit user correction, not automatic conflict detection.
"""

from pathlib import Path
from tempfile import TemporaryDirectory

from octop_memory import Memory, MemoryService
from octop_memory.storage.backends.sqlite import SqliteMemoryBackend

INITIAL = "Use PostgreSQL for service X"
UPDATED = "Switch service X back to SQLite for v1"


def main() -> None:
    with TemporaryDirectory(prefix="octop-memory-decision-") as directory:
        backend = SqliteMemoryBackend(namespace="decision-demo", db_path=Path(directory) / "memory.sqlite")
        try:
            memory = Memory(namespace="decision-demo", backend=backend)
            service = MemoryService(memory)

            # Explicit saves create a RawEvent, Candidate, AtomCard and tree leaf.
            node = service.save(INITIAL, topic="Service X database", kind="Decision")
            assert node.atom_id is not None
            original = memory.get_atom(node.atom_id)
            assert original is not None
            assert original.raw_event_ids
            raw_id = original.raw_event_ids[0]
            raw_before = memory.get_raw(raw_id)
            assert raw_before is not None
            print("=== 1. Initial decision ===")
            print(original.assertion)
            print(f"Atom {original.id} -> RawEvent {raw_id}: {raw_before.content}")

            # An explicit correction creates a successor, not a second capture.
            # Its Journal user_edit row records the new assertion; inherited raw
            # lineage is historical context, not evidence that SQLite was said
            # in the original PostgreSQL event.
            successor = memory.replace_atom(
                original.id,
                assertion=UPDATED,
                actor="user",
                note="Explicit user decision: SQLite for service X v1.",
            )
            assert successor is not None
            print("\n=== 2. Later decision (explicit replacement) ===")
            print(successor.assertion)

            recalled = memory.recall("SQLite")
            assert any(item.atom_id == successor.id for item in recalled)
            assert all(item.atom_id != original.id for item in recalled)
            prompt = service.recall("SQLite")
            assert UPDATED in prompt.rendered
            assert INITIAL not in prompt.rendered
            print("\n=== 3. Active recall for SQLite ===")
            print(prompt.rendered)

            history = memory.list_atoms(entity_id=original.entity_id, include_deprecated=True)
            superseded = memory.get_atom(original.id)
            assert superseded is not None
            assert superseded.deprecated_at is not None
            assert superseded.superseded_by == successor.id
            assert {atom.id for atom in history} == {original.id, successor.id}
            print("\n=== 4. Preserved Atom history ===")
            for atom in history:
                status = "superseded" if atom.deprecated_at is not None else "active"
                print(f"{status}: {atom.assertion} (Atom {atom.id}, superseded_by={atom.superseded_by})")

            edits = memory.list_journal(action="user_edit", target_entity_id=original.entity_id)
            assert len(edits) == 1
            edit = edits[0]
            assert edit.before == {"assertion": INITIAL, "atom_id": original.id}
            assert edit.after == {"assertion": UPDATED, "atom_id": successor.id}
            assert edit.actor == "user"
            print("\n=== 5. Journal: authoritative replacement record ===")
            print(f"{edit.action} by {edit.actor}: {edit.before} -> {edit.after}")
            print(edit.note)

            raw_after = memory.get_raw(raw_id)
            assert raw_after == raw_before
            assert successor.raw_event_ids == original.raw_event_ids
            print("\n=== 6. Original RawEvent remains unchanged ===")
            print(f"RawEvent {raw_id}: {raw_after.content}")
            print("The original evidence says PostgreSQL; the Journal records the later SQLite correction.")
        finally:
            backend.close()

    print("\nTemporary database removed; walkthrough checks passed.")


if __name__ == "__main__":
    main()
