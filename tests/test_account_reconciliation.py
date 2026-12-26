"""Account reconciliation must not bypass the ownership checks on ordinary promotion."""

from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import uuid4

import pytest

from octop_memory import Memory
from octop_memory.pipeline.promotion import PromotionWorker
from octop_memory.types import Candidate, CodexFact, Entity


@pytest.fixture(params=["sqlite", "postgres"])
def memory(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Memory]:
    config = (
        {"db_path": str(tmp_path / "reconciliation.sqlite")}
        if request.param == "sqlite"
        else {"dsn": request.getfixturevalue("postgres_dsn")}
    )
    with closing(Memory("account_" + uuid4().hex, request.param, config)) as store:
        try:
            yield store
        finally:
            if request.param == "postgres":
                store.backend.purge_namespace()


def _propose(
    memory: Memory,
    action: Literal["new", "repeat", "change", "uncertain"],
    target: str | None = None,
    *,
    other_speaker: bool = False,
) -> Candidate:
    text, assertion, value = {
        "new": ("我平时看中文周报。", "用户习惯阅读中文版周报。", "中文"),
        "repeat": ("周报我一直看中文的。", "用户习惯于阅读中文周报。", "中文"),
        "change": ("以后我的周报改用英文。", "用户今后的周报采用英语。", "英文"),
        "uncertain": ("我可能更喜欢英文周报。", "用户可能偏好阅读英文周报。", "英文"),
    }[action]
    payload: dict[str, object] = {"turn_id": action, "codex_review": True}
    if other_speaker:
        payload["speaker"] = {"name": "Riley", "entity_type": "Person"}
    event = memory.add_raw(
        text, event_type="user_message", host="codex", user="writer", session_id="codex:one", payload=payload
    )
    fact = CodexFact(
        event.id,
        "Preference",
        assertion,
        text,
        scope="user",
        aspect="report language",
        value=value,
        relation="change" if action == "uncertain" else action,
        target_id=target,
    )
    [candidate] = memory.propose_codex_facts([fact], caller="writer")
    return candidate


def _add_account(memory: Memory, name: str) -> None:
    memory.add_entity(Entity(name, "User", name, [], 0, datetime.now(UTC)))


@pytest.mark.parametrize("action", ["repeat", "change"])
@pytest.mark.parametrize("live", [True, False], ids=["atom", "draft"])
@pytest.mark.parametrize("other_speaker", [True, False], ids=["person", "multiple_accounts"])
def test_ambiguous_proposal_keeps_previous_evidence_intact(
    memory: Memory, action: Literal["repeat", "change"], live: bool, other_speaker: bool
) -> None:
    draft = _propose(memory, "new")
    atom = PromotionWorker(memory).approve(draft).atom if live else None
    assert (atom is not None) == live
    if not other_speaker:
        if not live:
            _add_account(memory, "Alice")
        _add_account(memory, "Bob")
    original = memory.get_candidate(draft.id)
    candidate = _propose(memory, action, atom.id if atom else draft.id, other_speaker=other_speaker)
    assert candidate.id != draft.id
    assert candidate.status == "needs_review"
    assert "codex_target" not in candidate.payload
    assert candidate.raw_event_ids == [candidate.quote_event_id]
    assert memory.get_candidate(draft.id) == original
    assert memory.list_atoms() == ([atom] if atom else [])


def test_approval_cannot_replace_another_accounts_atom(memory: Memory) -> None:
    worker = PromotionWorker(memory)
    atom = worker.approve(_propose(memory, "new")).atom
    assert atom is not None
    conflict = _propose(memory, "uncertain", atom.id)
    assert conflict.status == "conflict" and conflict.payload["codex_target"] == atom.id
    _add_account(memory, "Bob")
    with pytest.raises(ValueError):
        worker.approve(conflict, entity_id="Bob")
    assert memory.list_atoms() == [atom]
    assert memory.get_candidate(conflict.id) == conflict


def test_approval_rechecks_ownership_before_retiring_previous_draft(memory: Memory) -> None:
    draft = _propose(memory, "new")
    conflict = _propose(memory, "uncertain", draft.id)
    assert conflict.status == "conflict" and conflict.payload["codex_target"] == draft.id
    _add_account(memory, "Alice")
    _add_account(memory, "Bob")
    assert PromotionWorker(memory).approve(conflict).outcome.kind == "needs_review"
    assert memory.get_candidate(draft.id) == draft
    assert not memory.list_atoms()
