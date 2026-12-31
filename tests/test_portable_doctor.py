"""Regression tests for portable doctor FTS5 index checks."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from octop_memory.core import Memory
from octop_memory.operations.migration.portable.doctor import doctor
from octop_memory.storage.backends.fts_text import register_fts_functions
from octop_memory.types import AtomCard, Entity


def _create_store(tmp_path: Path, namespace: str = "doc_test") -> Path:
    db_path = tmp_path / "memory.sqlite"
    memory = Memory(namespace=namespace, backend="sqlite", backend_config={"db_path": str(db_path)})
    raw = memory.add_raw("hello world", event_type="user_message")
    memory.add_raw("second message", event_type="user_message")
    now = datetime.now(UTC)
    memory.add_entity(
        Entity(
            id="ent-1",
            entity_type="Project",
            canonical_name="Project Alpha",
            aliases=[],
            atom_count=1,
            created_at=now,
        )
    )
    memory.add_atom(
        AtomCard(
            id="atom-1",
            entity_id="ent-1",
            candidate_id="cand-1",
            raw_event_ids=[raw.id],
            assertion="Project Alpha uses SQLite",
            verbatim_quote="hello world",
            quote_event_id=raw.id,
            search_terms=["Project Alpha"],
            occurred_at=now,
            confidence="high",
            importance="high",
            created_at=now,
        )
    )
    memory.backend.close()
    return db_path


def test_doctor_detects_wiped_raw_events_fts_index(tmp_path: Path) -> None:
    db_path = _create_store(tmp_path)
    conn = sqlite3.connect(db_path)
    conn.execute("INSERT INTO doc_test_raw_events_fts(doc_test_raw_events_fts) VALUES ('delete-all')")
    conn.commit()
    conn.close()

    report = doctor("agent:doc_test", db_path=str(db_path))
    check = next(c for c in report.checks if c.name == "fts_raw_events")
    assert not check.passed
    assert "fts=0" in check.detail
    assert not report.all_passed


def test_doctor_detects_wiped_atoms_fts_index(tmp_path: Path) -> None:
    db_path = _create_store(tmp_path)
    conn = sqlite3.connect(db_path)
    conn.execute("INSERT INTO doc_test_atoms_fts(doc_test_atoms_fts) VALUES ('delete-all')")
    conn.commit()
    conn.close()

    report = doctor("agent:doc_test", db_path=str(db_path))
    check = next(c for c in report.checks if c.name == "fts_atoms")
    assert not check.passed
    assert "fts=0" in check.detail
    assert not report.all_passed


def test_doctor_passes_with_omitted_image_and_empty_raw_events(tmp_path: Path) -> None:
    db_path = tmp_path / "media.sqlite"
    memory = Memory(namespace="doc_media", backend="sqlite", backend_config={"db_path": str(db_path)})
    memory.add_raw("keep me", event_type="user_message")
    memory.add_raw('{"type":"image_url","workspace_path":"inbound/photo.png"}', event_type="user_message")
    memory.add_raw("User sent an image.", event_type="user_message")
    memory.add_raw("   ", event_type="user_message")
    memory.backend.close()

    report = doctor("agent:doc_media", db_path=str(db_path))
    check = next(c for c in report.checks if c.name == "fts_raw_events")
    assert check.passed
    assert report.raw_event_count == 4
    assert "fts=1" in check.detail or "row count = 1" in check.detail
    assert report.all_passed


def test_doctor_detects_stale_unprojected_raw_fts_rows(tmp_path: Path) -> None:
    db_path = tmp_path / "stale.sqlite"
    memory = Memory(namespace="doc_stale", backend="sqlite", backend_config={"db_path": str(db_path)})
    memory.add_raw("keep me", event_type="user_message")
    memory.add_raw('{"type":"image_url","workspace_path":"inbound/photo.png"}', event_type="user_message")
    memory.backend.close()

    conn = sqlite3.connect(db_path)
    register_fts_functions(conn)
    conn.execute("INSERT INTO doc_stale_raw_events_fts(doc_stale_raw_events_fts) VALUES ('delete-all')")
    conn.execute(
        "INSERT INTO doc_stale_raw_events_fts(rowid, content) "
        "SELECT rowid, hm_cjk_seg(content) FROM doc_stale_raw_events"
    )
    conn.commit()
    conn.close()

    report = doctor("agent:doc_stale", db_path=str(db_path))
    check = next(c for c in report.checks if c.name == "fts_raw_events")
    assert not check.passed
    assert "fts=2" in check.detail


def test_doctor_accepts_legacy_unprojected_raw_fts_without_version_marker(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.sqlite"
    memory = Memory(namespace="doc_legacy", backend="sqlite", backend_config={"db_path": str(db_path)})
    memory.add_raw("keep me", event_type="user_message")
    memory.add_raw('{"type":"image_url","workspace_path":"inbound/photo.png"}', event_type="user_message")
    memory.backend.close()

    conn = sqlite3.connect(db_path)
    register_fts_functions(conn)
    conn.execute("DELETE FROM doc_legacy_meta WHERE key = 'raw_fts_text_version'")
    conn.execute("INSERT INTO doc_legacy_raw_events_fts(doc_legacy_raw_events_fts) VALUES ('delete-all')")
    conn.execute(
        "INSERT INTO doc_legacy_raw_events_fts(rowid, content) "
        "SELECT rowid, hm_cjk_seg(content) FROM doc_legacy_raw_events"
    )
    conn.commit()
    conn.close()

    report = doctor("agent:doc_legacy", db_path=str(db_path))
    check = next(c for c in report.checks if c.name == "fts_raw_events")
    assert check.passed
    assert "row count = 2" in check.detail
