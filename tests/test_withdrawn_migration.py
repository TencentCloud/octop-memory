"""Only a complete, scoped policy may accompany an archive of protected facts."""

from __future__ import annotations

import gzip
import json
import zipfile
from contextlib import closing
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from octop_memory import Memory, MemoryService
from octop_memory.domain.retention import eligible_history, prompt_exclusion_key, withdrawal_receipts
from octop_memory.domain.role_versions import cutoff_key, ended
from octop_memory.operations.migration import protection
from octop_memory.operations.migration.export import export_namespace
from octop_memory.operations.migration.import_ import import_namespace
from octop_memory.operations.migration.portable import SourceInfo, adopt, pack, read_manifest
from octop_memory.types import AtomCard, Entity, RawEvent

START = datetime(2025, 1, 1, tzinfo=UTC)


def _event(memory: Memory, text: str, *, offset: int = 0, reply: bool = False, user: str = "owner") -> RawEvent:
    return memory.add_raw(
        text,
        host="chat",
        session_id="s",
        user=user,
        timestamp=START + timedelta(minutes=offset),
        event_type="assistant_message" if reply else "user_message",
    )


def _seed(memory: Memory, *, reply: bool = False) -> AtomCard:
    event = _event(memory, "I prefer matte indigo banners.")
    evidence = _event(memory, "Confirmed matte indigo banners.", reply=True, offset=1) if reply else event
    memory.add_entity(Entity("rin", "Person", "Rin", [], 0, START))
    atom = AtomCard(
        id="a",
        entity_id="rin",
        candidate_id="proposal",
        raw_event_ids=[evidence.id],
        quote_event_id=evidence.id,
        assertion="Rin prefers matte indigo banners.",
        verbatim_quote=evidence.content,
        occurred_at=START,
        created_at=START,
        search_terms=[],
        importance="medium",
        confidence="high",
    )
    memory.add_atom(atom)
    _event(memory, "Forget " + event.content, offset=2)
    return atom


@pytest.mark.parametrize("reply", [False, True])
@pytest.mark.parametrize("purge", ["orphan", "all"])
def test_withdrawal_survives_gc_roundtrip_and_repeat(
    dual_memory: Memory, tmp_path: Path, reply: bool, purge: str
) -> None:
    src = dual_memory
    atom = _seed(src, reply=reply)
    deadline = START + timedelta(days=1)
    if purge == "orphan":
        assert src.delete_orphan_raw_events(before=deadline, limit=10) == 1 + int(reply)
    else:
        assert src.backend.delete_raw_before(deadline) == 2 + int(reply)
    path = tmp_path / "memory.jsonl.gz"
    export_namespace(src, path)
    with closing(Memory("recipient", backend_config={"db_path": str(tmp_path / "target.sqlite")})) as target:
        for _ in range(2):
            assert not import_namespace(target, path).errors
            assert target.get_atom(atom.id)
            assert not eligible_history(target.backend, target.list_raw())
            service = MemoryService(target)
            assert not service.replayable_atom_ids([atom.id])
            assert not service.recall("indigo banners").snippets
        # Replay in the other direction also exercises duplicate handling on PostgreSQL.
        export_namespace(target, path)
        assert not import_namespace(src, path).errors
        assert not MemoryService(src).replayable_atom_ids([atom.id])


def test_target_preserves_its_own_stop_and_pending_after_raw_replay(dual_memory: Memory, tmp_path: Path) -> None:
    target = dual_memory
    project = _event(target, "乙项目周报默认用英文。")
    _event(target, "那个语言要求忘掉。", offset=1)
    _event(target, "以后不要再记我的运动偏好。", offset=2)
    path = tmp_path / "controls.jsonl"
    with closing(Memory("source", backend_config={"db_path": ":memory:"})) as src:
        _event(src, "忘掉甲项目周报语言，以后改周二发。", offset=3)
        _event(src, "请重新记住我的运动偏好。", offset=4)
        export_namespace(src, path)
    assert not import_namespace(target, path).errors
    sport = _event(target, "我现在喜欢的运动是慢跑。", offset=5)
    other = _event(target, sport.content, offset=6, user="other")
    assert eligible_history(target.backend, [project, sport, other]) == [other]


def test_old_exact_key_stop_and_role_day_survive(dual_memory: Memory, tmp_path: Path) -> None:
    target = dual_memory
    path = tmp_path / "policy.jsonl"
    with closing(Memory("source", backend_config={"db_path": ":memory:"})) as src:
        event = _event(src, "I prefer matte indigo banners.")
        control = _event(src, "Forget " + event.content, offset=1)
        key, stamp = withdrawal_receipts([control])[0]
        legacy = key.replace("withdrawal/v2/", "withdrawal/v1/")
        src.set_meta(legacy, stamp)
        src.set_meta(cutoff_key("a"), "2025-01-12")
        src.set_meta(cutoff_key("b"), "2025-01-12")
        _event(src, "以后不要再记我的运动偏好。", offset=2)
        src.backend.delete_raw_before(START + timedelta(days=1))
        export_namespace(src, path)
    target.set_meta(cutoff_key("a"), "2025-01-10")
    target.set_meta(cutoff_key("b"), "2025-01-19")
    assert not import_namespace(target, path).errors
    assert target.get_meta(legacy) == stamp
    assert target.get_meta(cutoff_key("a")) == "2025-01-10"
    assert target.get_meta(cutoff_key("b")) == "2025-01-12"
    sport = _event(target, "我现在喜欢的运动是慢跑。", offset=4)
    assert not eligible_history(target.backend, [sport])
    atom = _seed(target)
    atom.assertion = "The position is engineer."
    assert not ended(target, atom, date(2025, 1, 9))
    assert ended(target, atom, date(2025, 1, 10))


def test_strict_policy_only_and_no_cross_namespace(dual_memory: Memory, tmp_path: Path) -> None:
    db = dual_memory
    db.set_meta("api_token", "DO_NOT_COPY")
    db.set_meta("manual_documents/v1", "PRIVATE_DOCUMENT")
    db.set_meta("withdrawal/wrong/other", "not-a-selector")
    for number in range(110):
        db.set_meta(prompt_exclusion_key(str(number)), "1")
    path = tmp_path / "bounded.jsonl"
    export_namespace(db, path, tables=("raw_events",))
    text = path.read_text()
    assert not any(s in text for s in ("DO_NOT_COPY", "PRIVATE_DOCUMENT", "not-a-selector", "api_token"))
    lines = text.splitlines()
    assert len(lines[0].encode()) <= protection.HEADER_LIMIT
    assert json.loads(lines[0])["v"] == 2
    assert len(lines) == 112
    with closing(Memory("recipient", backend_config={"db_path": ":memory:"})) as target:
        import_namespace(target, path)
        assert target.get_meta(prompt_exclusion_key("109")) == "1"


@pytest.mark.parametrize(
    "damage", ["key", "value", "drop", "truncate", "version", "late", "extra", "header", "timestamp", "digest"]
)
def test_malformed_policy_rolls_back_every_write(dual_memory: Memory, tmp_path: Path, damage: str) -> None:
    path = tmp_path / "broken.jsonl"
    with closing(Memory("source", backend_config={"db_path": ":memory:"})) as src:
        _seed(src)
        export_namespace(src, path)
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert rows[1]["table"] == "retention"
    original = rows[1]["data"]["key"]
    if damage == "key":
        rows[1]["data"]["key"] = "credential"
    elif damage == "value":
        rows[1]["data"]["value"] = "2025-02-31"
    elif damage == "drop":
        del rows[1]
    elif damage == "truncate":
        rows.pop()
    elif damage == "version":
        rows[-1]["v"] = 1
    elif damage == "late":
        rows.append(rows[1])
    elif damage == "extra":
        rows[1]["data"]["token"] = "unsafe"
    elif damage == "header":
        rows[0]["data"]["padding"] = "x" * protection.HEADER_LIMIT
    elif damage == "timestamp":
        next(row for row in rows if row["table"] == "raw_events")["data"]["timestamp"] = None
    else:
        rows[0]["data"]["retention_sha256"] = "0" * 64
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    dual_memory.set_meta("credential", "unchanged")
    with pytest.raises(ValueError):
        import_namespace(dual_memory, path)
    assert not dual_memory.list_raw() and not dual_memory.list_atoms()
    assert dual_memory.get_meta("credential") == "unchanged"
    assert dual_memory.get_meta(original) is None


def test_protected_portable_after_all_raw_purged(tmp_path: Path) -> None:
    db = tmp_path / "source.sqlite"
    path = tmp_path / "protected.hmpkg"
    target = tmp_path / "target.sqlite"
    with closing(Memory("source", backend_config={"db_path": str(db)})) as src:
        _seed(src)
        src.backend.delete_raw_before(START + timedelta(days=1))
    pack(SourceInfo("agent", str(db), "source"), out=path)
    manifest = read_manifest(path)
    assert manifest["export_version"] == 2 and "source_db_path" not in manifest
    with pytest.raises(ValueError, match="host_rewrite=keep"):
        adopt(path, "agent", "recipient", host_rewrite="target", target_db_path=target)
    assert not target.exists()
    adopt(path, "agent", "recipient", target_db_path=target)
    with closing(Memory("recipient", backend_config={"db_path": str(target)})) as dst:
        assert dst.get_atom("a")
        assert not MemoryService(dst).replayable_atom_ids(["a"])


def test_protected_portable_rejects_a_legacy_data_stream(tmp_path: Path) -> None:
    path = tmp_path / "partial.hmpkg"
    target = tmp_path / "target.sqlite"
    with zipfile.ZipFile(path, "w") as package:
        package.writestr("manifest.json", json.dumps({"export_version": 2}))
        package.writestr("data.jsonl.gz", gzip.compress(b'{"v":1,"table":"__header__","data":{}}\n'))
    with pytest.raises(ValueError, match="protected package header"):
        adopt(path, "agent", "recipient", target_db_path=target)
    assert not target.exists()


def test_field_link_is_immutable_and_conflicts_roll_back(dual_memory: Memory, tmp_path: Path) -> None:
    path = tmp_path / "links.jsonl"
    key = "withdrawal/link/v1/" + "b" * 64
    field = "withdrawal/field/v1/" + "a" * 64
    with closing(Memory("source", backend_config={"db_path": ":memory:"})) as src:
        src.set_meta(key, field)
        export_namespace(src, path)
        import_namespace(dual_memory, path)
        import_namespace(dual_memory, path)
        assert dual_memory.get_meta(key) == field
        src.set_meta(key, "withdrawal/field/v1/" + "f" * 64)
        src.set_meta(cutoff_key("a"), "2025-12-31")
        export_namespace(src, path)
        with pytest.raises(ValueError, match="conflicting migration retention link"):
            import_namespace(dual_memory, path)
        assert dual_memory.get_meta(key) == field
        assert dual_memory.get_meta(cutoff_key("a")) is None


def test_id_collision_cannot_attach_a_policy_to_a_different_source(dual_memory: Memory, tmp_path: Path) -> None:
    path = tmp_path / "duplicate.jsonl"
    with closing(Memory("source", backend_config={"db_path": ":memory:"})) as src:
        _seed(src)
        event = src.list_raw()[0]
        dual_memory.add_raw_batch([replace(event, content="Unrelated local record.")])
        export_namespace(src, path)
        with pytest.raises(ValueError, match="raw identity collision"):
            import_namespace(dual_memory, path)
        assert len(dual_memory.list_raw()) == 1
        assert dual_memory.list_raw()[0].content == "Unrelated local record."
        assert not protection.snapshot(dual_memory)


def test_gc_then_migration_then_withdrawal(dual_memory: Memory, tmp_path: Path) -> None:
    path = tmp_path / "pruned.jsonl"
    with closing(Memory("source", backend_config={"db_path": ":memory:"})) as src:
        event = _event(src, "I prefer matte indigo banners.")
        src.add_entity(Entity("rin", "Person", "Rin", [], 0, START))
        atom = AtomCard(
            id="origin",
            entity_id="rin",
            candidate_id="proposal",
            raw_event_ids=[event.id],
            quote_event_id=event.id,
            assertion=event.content,
            verbatim_quote=event.content,
            occurred_at=START,
            created_at=START,
            search_terms=[],
            importance="medium",
            confidence="high",
        )
        src.add_atom(atom)
        assert src.backend.delete_raw_before(START + timedelta(days=1)) == 1
        export_namespace(src, path)
    import_namespace(dual_memory, path)
    service = MemoryService(dual_memory)
    assert service.replayable_atom_ids(["origin"])
    _event(dual_memory, "Forget " + event.content, offset=5)
    assert not service.replayable_atom_ids(["origin"])


def test_protected_partial_exports_require_dependencies(dual_memory: Memory, tmp_path: Path) -> None:
    _seed(dual_memory)
    path = tmp_path / "partial.jsonl"
    for tables in [("atoms",), ("entities", "atoms"), ("candidates",), ("entities", "raw_events", "entity_pages")]:
        with pytest.raises(ValueError, match="source tables"):
            export_namespace(dual_memory, path, tables=tables)
    export_namespace(dual_memory, path)
    lines = path.read_text().splitlines()
    header = json.loads(lines[0])
    header["data"]["tables"].remove("raw_events")
    path.write_text("\n".join([json.dumps(header), *lines[1:]]))
    with pytest.raises(ValueError, match="source tables"):
        import_namespace(dual_memory, path)


def test_legacy_raw_release_cannot_override_a_target_hold(dual_memory: Memory, tmp_path: Path) -> None:
    target = dual_memory
    project = _event(target, "乙项目周报默认用英文。")
    _event(target, "那个语言要求忘掉。", offset=1)
    _event(target, "以后不要再记我的运动偏好。", offset=2)
    path = tmp_path / "legacy.jsonl"
    with closing(Memory("source", backend_config={"db_path": ":memory:"})) as src:
        _event(src, "忘掉甲项目周报语言，以后改周二发。", offset=3)
        _event(src, "请重新记住我的运动偏好。", offset=4)
        export_namespace(src, path)
    legacy = []
    for line in path.read_text().splitlines():
        record = json.loads(line)
        if record["table"] == "raw_events":
            legacy.append(json.dumps(dict(record, v=1)))
    path.write_text("\n".join(legacy))
    assert import_namespace(target, path).applied == {"raw_events": 2}
    sport = _event(target, "我现在喜欢的运动是慢跑。", offset=5)
    assert not eligible_history(target.backend, [project, sport])


@pytest.mark.parametrize("writer", ["owner", "participant"])
def test_legacy_exact_withdrawal_preserves_old_speaker_coverage(
    dual_memory: Memory, tmp_path: Path, writer: str
) -> None:
    """v1 had one account-scoped exact cutoff and no exported receipts."""
    text = "I prefer violet notices."
    path = tmp_path / "legacy.jsonl"
    other = "participant" if writer == "owner" else "owner"

    def put(memory: Memory, role: str, offset: int, message: str = text) -> RawEvent:
        speaker = {"entity_type": "Person", "role": role, "name": "Rin" if role == "owner" else "Alex"}
        return memory.add_raw(
            message,
            event_type="user_message",
            host="chat",
            session_id="one",
            user="shared",
            timestamp=START + timedelta(minutes=offset),
            payload={"speaker": speaker},
        )

    local = put(dual_memory, other, 0)
    with closing(Memory("source", backend_config={"db_path": ":memory:"})) as src:
        original = [put(src, role, i) for i, role in enumerate(("owner", "participant"))]
        put(src, writer, 3, "Forget " + text)
        fresh = put(src, other, 4)
        export_namespace(src, path)
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    events = [row for row in rows if row["table"] == "raw_events"]
    # A v1 dump had neither a policy section nor guaranteed chronological order.
    for reverse in (False, True):
        events.sort(key=lambda row: row["data"]["timestamp"], reverse=reverse)
        path.write_text("".join(json.dumps(dict(row, v=1)) + "\n" for row in events))
        assert not import_namespace(dual_memory, path).errors
        visible = eligible_history(dual_memory.backend, dual_memory.list_raw())
        assert {event.id for event in visible} == {local.id, fresh.id}
        assert all(dual_memory.get_meta(prompt_exclusion_key(e.id) + "/purged") == "withdrawn" for e in original)
        assert not any(key.startswith("withdrawal/v1/") for key in protection.snapshot(dual_memory))
