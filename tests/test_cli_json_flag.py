"""Tests for the per-command ``--json`` flag on ``atom list`` and ``recall`` (#84)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from pathlib import Path

from click.testing import CliRunner, Result

from octop_memory.adapters.cli import main
from octop_memory.core import Memory
from octop_memory.storage.backends.sqlite import SqliteMemoryBackend
from octop_memory.types import Alias, AtomCard, Entity, RawEvent


def _now() -> datetime:
    return datetime.now(UTC)


def _seed(db_path: Path) -> str:
    backend = SqliteMemoryBackend(namespace="cli", db_path=db_path)
    mem = Memory(namespace="cli", backend=backend)
    eid = "ent-hermes"
    mem.add_entity(
        Entity(
            id=eid,
            entity_type="Project",
            canonical_name="Hermes",
            aliases=["hermes"],
            atom_count=1,
            created_at=_now(),
        )
    )
    mem.add_alias(Alias(alias="hermes", entity_id=eid, entity_type="Project", created_by="t", created_at=_now()))
    raw_id = str(uuid.uuid4())
    mem.add_raw_batch(
        [
            RawEvent(
                id=raw_id,
                host="t",
                session_id="s",
                thread_id=None,
                user=None,
                timestamp=_now(),
                event_type="user_message",
                content="Hermes uses Postgres 16",
                payload={},
            )
        ]
    )
    atom_id = str(uuid.uuid4())
    mem.add_atom(
        AtomCard(
            id=atom_id,
            entity_id=eid,
            candidate_id=str(uuid.uuid4()),
            raw_event_ids=[raw_id],
            assertion="Hermes uses Postgres 16",
            verbatim_quote="Hermes uses Postgres 16",
            quote_event_id=raw_id,
            search_terms=["Hermes"],
            occurred_at=_now(),
            confidence="high",
            importance="high",
            created_at=_now(),
        )
    )
    return atom_id


def _invoke(args: list[str], db_path: Path) -> Result:
    runner = CliRunner()
    return runner.invoke(
        main,
        ["--backend", "sqlite", "--db", str(db_path), "--namespace", "cli", *args],
    )


class TestAtomListJson:
    def test_local_json_flag_outputs_valid_json(self, tmp_path: Path) -> None:
        db = tmp_path / "m.db"
        atom_id = _seed(db)
        result = _invoke(["atom", "list", "--json"], db)
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert isinstance(data, list)
        assert [a["id"] for a in data] == [atom_id]
        assert data[0]["assertion"] == "Hermes uses Postgres 16"

    def test_global_json_flag_still_works(self, tmp_path: Path) -> None:
        db = tmp_path / "m.db"
        atom_id = _seed(db)
        result = _invoke(["--json", "atom", "list"], db)
        assert result.exit_code == 0, result.output
        assert [a["id"] for a in json.loads(result.output)] == [atom_id]

    def test_both_flags_together(self, tmp_path: Path) -> None:
        db = tmp_path / "m.db"
        atom_id = _seed(db)
        result = _invoke(["--json", "atom", "list", "--json"], db)
        assert result.exit_code == 0, result.output
        assert [a["id"] for a in json.loads(result.output)] == [atom_id]

    def test_local_flag_matches_global_flag(self, tmp_path: Path) -> None:
        db = tmp_path / "m.db"
        _seed(db)
        local = _invoke(["atom", "list", "--json"], db)
        global_ = _invoke(["--json", "atom", "list"], db)
        assert local.exit_code == 0 and global_.exit_code == 0
        assert json.loads(local.output) == json.loads(global_.output)

    def test_empty_store_outputs_empty_json_list(self, tmp_path: Path) -> None:
        db = tmp_path / "m.db"
        _seed(db)
        result = _invoke(["atom", "list", "--importance", "low", "--json"], db)
        assert result.exit_code == 0, result.output
        assert json.loads(result.output) == []

    def test_default_text_output_unchanged(self, tmp_path: Path) -> None:
        db = tmp_path / "m.db"
        atom_id = _seed(db)
        result = _invoke(["atom", "list"], db)
        assert result.exit_code == 0, result.output
        assert atom_id[:8] in result.output
        assert "Hermes uses Postgres 16" in result.output
        assert not result.output.lstrip().startswith("[")


class TestRecallJson:
    def test_local_json_flag_outputs_valid_json(self, tmp_path: Path) -> None:
        db = tmp_path / "m.db"
        _seed(db)
        result = _invoke(["recall", "Hermes", "--json"], db)
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["query"] == "Hermes"
        assert set(data) == {"query", "thread_id", "snippets", "rendered"}
        assert isinstance(data["snippets"], list)

    def test_global_json_flag_still_works(self, tmp_path: Path) -> None:
        db = tmp_path / "m.db"
        _seed(db)
        result = _invoke(["--json", "recall", "Hermes"], db)
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["query"] == "Hermes"
        assert isinstance(data["snippets"], list)

    def test_local_flag_matches_global_flag(self, tmp_path: Path) -> None:
        db = tmp_path / "m.db"
        _seed(db)
        local = _invoke(["recall", "Hermes", "--json"], db)
        global_ = _invoke(["--json", "recall", "Hermes"], db)
        assert local.exit_code == 0 and global_.exit_code == 0
        assert json.loads(local.output) == json.loads(global_.output)

    def test_no_match_still_outputs_valid_json(self, tmp_path: Path) -> None:
        db = tmp_path / "m.db"
        _seed(db)
        result = _invoke(["recall", "zzzunmatchedqueryzzz", "--json"], db)
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["snippets"] == []

    def test_default_text_output_unchanged(self, tmp_path: Path) -> None:
        db = tmp_path / "m.db"
        _seed(db)
        result = _invoke(["recall", "zzzunmatchedqueryzzz"], db)
        assert result.exit_code == 0, result.output
        assert result.output.strip() == "(no snippets matched)"

    def test_default_text_output_with_match_is_not_json(self, tmp_path: Path) -> None:
        db = tmp_path / "m.db"
        _seed(db)
        result = _invoke(["recall", "Hermes"], db)
        assert result.exit_code == 0, result.output
        assert not result.output.lstrip().startswith("{")
