"""The conflict view is opt-in. Normal entity audits keep their own behavior."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import pytest
from click.testing import CliRunner, Result

from octop_memory import Memory
from octop_memory.adapters import cli
from octop_memory.adapters.cli import entity_cmd
from octop_memory.pipeline.lifecycle import dreaming
from octop_memory.storage.vector.managed import ManagedEmbedding
from octop_memory.types import Candidate


@pytest.fixture(autouse=True)
def isolated_config(monkeypatch: pytest.MonkeyPatch) -> None:
    # Never read local configuration. A diagnostic must not initialize embeddings.
    monkeypatch.setattr(cli, "load_config", lambda: {"embedding": {"enabled": True}})


@pytest.fixture(params=["sqlite", "postgres"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[tuple[Memory, list[str]]]:
    name = "triage_" + uuid4().hex
    args = ["--backend", request.param, "--namespace", name]
    if request.param == "sqlite":
        path = str(tmp_path / "case.sqlite")
        config = {"db_path": path}
        args.extend(["--db", path])
    else:
        dsn = request.getfixturevalue("postgres_dsn")
        config = {"dsn": dsn}
        args.extend(["--dsn", dsn])
    with closing(Memory(name, request.param, config)) as memory:
        try:
            yield memory, args
        finally:
            if request.param == "postgres":
                memory.backend.purge_namespace()


def _hold(memory: Memory, key: str) -> None:
    event = memory.add_raw("Confidential draft", event_type="user_message", host="chat", user="owner")
    memory.add_candidate(
        Candidate(
            id=key,
            status="conflict",
            candidate_type="Fact",
            title="Sensitive title",
            raw_event_ids=[event.id],
            quote_event_id=event.id,
            verbatim_quote=event.content,
            assertion=event.content,
            target_entity_id=None,
            subject_name="Sensitive owner",
            subject_entity_type="Person",
            confidence="medium",
            importance="medium",
            promotion_reason="Private conflict description",
            recommended_action="conflict",
            extractor_version="v2.8",
            created_at=event.timestamp,
        )
    )


def _forbidden(*args: object, **kwargs: object) -> None:
    pytest.fail("Conflict inspection must bypass the normal entity audit and configured embeddings")


def _invoke(args: list[str], *options: str, as_json: bool = True) -> Result:
    flags = ["--json"] if as_json else []
    return CliRunner().invoke(cli.main, [*args, *flags, "entity", "dream", *options])


def test_explicit_review_returns_only_fixed_codes_and_ids(
    store: tuple[Memory, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    memory, args = store
    _hold(memory, "first")
    _hold(memory, "second")
    memory.set_meta("entity_review/v1/cursor", "unchanged")
    before = memory.list_candidates(), memory.list_atoms(), memory.list_journal()
    monkeypatch.setattr(ManagedEmbedding, "open", _forbidden)
    monkeypatch.setattr(dreaming, "run_entity_dreaming", _forbidden)
    options = ["--review-conflicts", "--candidate-id", "first", "--candidate-id", "unknown"]
    result = _invoke(args, *options)
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == [
        {
            "candidate_id": "first",
            "verdict": "unresolved_entity",
            "reason": "candidate_owner",
            "entity_id": None,
            "matched_atom_id": None,
        },
    ]
    assert _invoke(args, *options).output == result.output
    assert json.loads(_invoke(args, "--review-conflicts", "--candidate-id", "missing").output) == []
    selected = _invoke(args, "--review-conflicts", "--limit", "1")
    assert len(json.loads(selected.output)) == 1
    all_rows = _invoke(args, "--review-conflicts", "--limit", "100")
    assert {row["candidate_id"] for row in json.loads(all_rows.output)} == {"first", "second"}
    plain = _invoke(args, *options, as_json=False)
    assert plain.exit_code == 0
    assert plain.output.split() == ["first", "unresolved_entity", "candidate_owner"]
    assert (memory.list_candidates(), memory.list_atoms(), memory.list_journal()) == before
    assert memory.get_meta("entity_review/v1/cursor") == "unchanged"


@pytest.mark.parametrize(
    "options",
    [
        ["--candidate-id", "a"],
        ["--review-conflicts", "--limit", "0"],
        ["--review-conflicts", "--limit", "101"],
        ["--review-conflicts", "--candidate-id", " "],
        ["--review-conflicts", "--candidate-id", "x", "--candidate-id", "y", "--limit", "1"],
    ],
)
def test_invalid_invocations_do_not_open_storage(
    options: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(entity_cmd, "get_memory", _forbidden)
    path = tmp_path / "must-not-exist.sqlite"
    result = _invoke(["--backend", "sqlite", "--db", str(path)], *options)
    assert result.exit_code == 2
    assert not path.exists()


def test_review_never_creates_a_missing_database(tmp_path: Path) -> None:
    path = tmp_path / "absent.sqlite"
    result = _invoke(["--backend", "sqlite", "--db", str(path)], "--review-conflicts")
    assert result.exit_code == 1
    assert not path.exists()


def test_default_dream_retains_its_existing_audit_and_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    marker = object()
    monkeypatch.setattr(entity_cmd, "get_memory", lambda ctx: marker)

    def audit(memory: object, *, limit: int) -> int:
        assert memory is marker
        return limit

    monkeypatch.setattr(dreaming, "run_entity_dreaming", audit)
    assert json.loads(_invoke([]).output) == {"atoms_scanned": 20}
    assert _invoke([], "--limit", "101", as_json=False).output == "Reviewed 101 atoms.\n"


def test_failure_does_not_print_private_driver_or_source_text(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(ctx: object) -> None:
        raise ValueError("private source text")

    monkeypatch.setattr(entity_cmd, "get_memory", fail)
    path = tmp_path / "empty.sqlite"
    path.touch()
    result = _invoke(["--backend", "sqlite", "--db", str(path)], "--review-conflicts")
    assert result.exit_code == 1
    assert "Conflict review failed" in result.output and "private source" not in result.output
