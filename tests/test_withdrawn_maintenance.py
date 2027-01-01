"""Withdrawals apply to maintenance inputs, in-flight results and projected pages."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from click.testing import CliRunner

from octop_memory import Memory, MemoryService
from octop_memory.adapters.cli import consolidate_cmd
from octop_memory.application.runtime import _NotFoundError
from octop_memory.pipeline.episode.digest import generate_digest
from octop_memory.pipeline.lifecycle import run_consolidation, run_gc
from octop_memory.pipeline.lifecycle.consolidate import DuplicateCluster
from octop_memory.pipeline.lifecycle.dreaming import run_entity_dreaming
from octop_memory.pipeline.page import regenerate_page
from octop_memory.pipeline.promotion.llm_hook import ModelEscalationHook
from octop_memory.pipeline.recall.multi_source import gather_candidates
from octop_memory.pipeline.recall.parser import ParsedQuery
from octop_memory.ports.llm import MockLLMClient
from octop_memory.storage.backends.sqlite import SqliteMemoryBackend
from octop_memory.types import AtomCard, Candidate, DigestPeriod, Entity, EntityPage, Episode, ImportanceLevel, RawEvent

_ENTITY = "orchid"
_DAY = datetime(2026, 6, 24, 12, tzinfo=UTC)


@pytest.fixture(params=["sqlite", "postgres"])
def memory(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Memory]:
    config = (
        {"db_path": str(tmp_path / "maintenance.sqlite")}
        if request.param == "sqlite"
        else {"dsn": request.getfixturevalue("postgres_dsn")}
    )
    with closing(Memory("maintenance_" + uuid4().hex, request.param, config)) as store:
        try:
            store.add_entity(Entity(_ENTITY, "Project", "Orchid", [], 0, _DAY))
            yield store
        finally:
            if request.param == "postgres":
                store.backend.purge_namespace()


@pytest.fixture
def peer(memory: Memory, request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Memory]:
    """Use a second connection to commit withdrawals during model calls."""
    if isinstance(memory.backend, SqliteMemoryBackend):
        store = Memory(memory.namespace, "sqlite", {"db_path": str(tmp_path / "maintenance.sqlite")})
    else:
        store = Memory(memory.namespace, "postgres", {"dsn": request.getfixturevalue("postgres_dsn")})
    with closing(store):
        yield store


def _raw(memory: Memory, content: str, *, user: str = "author") -> RawEvent:
    return memory.add_raw(content, host="chat", user=user, session_id="s", event_type="user_message")


def _atom(
    memory: Memory,
    key: str,
    event: RawEvent,
    *,
    assertion: str | None = None,
    secondary: RawEvent | None = None,
    importance: ImportanceLevel = "medium",
    fields: dict[str, str] | None = None,
) -> AtomCard:
    refs = [event.id] if secondary is None else [event.id, secondary.id]
    claim = assertion or event.content
    memory.add_candidate(
        Candidate(
            id="c-" + key,
            raw_event_ids=refs,
            candidate_type="Fact",
            status="promoted",
            title=claim,
            assertion=claim,
            verbatim_quote=event.content,
            quote_event_id=event.id,
            subject_name="Orchid",
            subject_entity_type="Project",
            target_entity_id=_ENTITY,
            confidence="high",
            importance=importance,
            recommended_action="promote",
            promotion_reason="",
            extractor_version="test",
            created_at=event.timestamp,
            payload=fields or {},
        )
    )
    atom = AtomCard(
        id=key,
        entity_id=_ENTITY,
        candidate_id="c-" + key,
        raw_event_ids=refs,
        assertion=claim,
        verbatim_quote=event.content,
        quote_event_id=event.id,
        search_terms=[],
        occurred_at=event.timestamp,
        created_at=event.timestamp,
        confidence="high",
        importance=importance,
    )
    memory.add_atom(atom)
    memory.bump_entity_atom_count(_ENTITY, delta=1)
    memory.mark_entity_page_dirty(_ENTITY)
    return atom


def _headline(memory: Memory) -> list[str]:
    hits = gather_candidates(
        memory,
        ParsedQuery(text="Orchid", raw_tokens=["Orchid"]),
        sources=("page_headline",),
        entity_anchor_ids=(_ENTITY,),
    )
    return [c.text for c in hits]


def _page(text: str) -> str:
    return json.dumps({"headline": text, "summary_markdown": text, "topics": []})


def test_dreaming_advances_past_a_withdrawn_alias(memory: Memory) -> None:
    hidden = _atom(memory, "a", _raw(memory, "Orchid is also known as Juniper"))
    kept = _atom(memory, "b", _raw(memory, "Orchid is also known as Marigold"))
    _raw(memory, "Forget " + hidden.verbatim_quote)
    assert run_entity_dreaming(memory, limit=1) == 1
    assert not memory.list_journal(action="entity_review")
    assert run_entity_dreaming(memory, limit=1) == 1
    [row] = memory.list_journal(action="entity_review")
    assert row.target_atom_id == kept.id and row.after["alias"] == "marigold"


@pytest.mark.parametrize("action", ["withdraw", "retire"])
def test_dreaming_rechecks_a_finding_before_recording_it(
    memory: Memory, action: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    hidden = _atom(memory, "alias", _raw(memory, "Orchid is also known as Juniper"))
    lookup = memory.get_raw

    def withdraw_during_lookup(event_id: str) -> RawEvent | None:
        raw = lookup(event_id)
        if action == "withdraw":
            _raw(memory, "Forget " + hidden.verbatim_quote)
        else:
            assert memory.deprecate_atom(hidden.id)
        return raw

    monkeypatch.setattr(memory, "get_raw", withdraw_during_lookup)
    assert run_entity_dreaming(memory) == 1
    assert not memory.list_journal(action="entity_review")


def test_consolidation_cannot_merge_a_restatement_into_a_withdrawn_keeper(memory: Memory) -> None:
    first = _atom(memory, "first", _raw(memory, "Orchid uses Azure"), importance="high")
    _raw(memory, "Forget " + first.verbatim_quote)
    fresh = _atom(memory, "fresh", _raw(memory, first.verbatim_quote))
    assert not run_consolidation(memory, dry_run=True).duplicate_clusters_found
    assert not run_consolidation(memory).atoms_deprecated
    assert memory.get_atom(fresh.id) == fresh
    assert not memory.list_journal(action="consolidate")


def test_consolidation_revalidates_after_callback(memory: Memory, peer: Memory) -> None:
    old = _atom(memory, "old", _raw(memory, "Orchid uses Azure"), importance="high")
    fresh = _atom(memory, "fresh", _raw(memory, old.verbatim_quote))

    def withdraw(cluster: DuplicateCluster) -> None:
        assert cluster.keeper_id == old.id
        _raw(peer, "Forget " + old.verbatim_quote)

    stats = run_consolidation(memory, on_cluster=withdraw)
    assert peer.list_raw(limit=1)[0].content == "Forget " + old.verbatim_quote
    assert stats.atoms_deprecated == stats.journal_rows_added == 0
    assert memory.get_atom(fresh.id) == fresh and not memory.list_journal(action="consolidate")


def test_model_cannot_merge_a_newly_withdrawn_claim(memory: Memory, peer: Memory) -> None:
    first = _atom(memory, "first", _raw(memory, "用户在工作中喜欢用 Python"))
    _atom(memory, "other", _raw(memory, "用户在工作中偏好用 Python"))

    def withdraw(prompt: str) -> str:
        assert first.assertion in prompt
        _raw(peer, "Forget " + first.verbatim_quote)
        return "pair"

    llm = MockLLMClient(key_fn=withdraw, default_response='{"same":true}')
    stats = run_consolidation(memory, llm_hook=ModelEscalationHook(llm))
    assert stats.llm_calls == 1 and not stats.atoms_deprecated
    assert len(memory.list_atoms()) == 2


def test_later_comparisons_skip_atoms_retired_during_a_model_call(memory: Memory, peer: Memory) -> None:
    claims = [
        _atom(memory, word, _raw(memory, f"Orchid {word} written reports each week"))
        for word in ("uses", "likes", "prefers")
    ]
    retired: list[AtomCard] = []

    def retire(prompt: str) -> str:
        if not retired:
            retired.append(next(a for a in claims if a.assertion in prompt))
            assert peer.deprecate_atom(retired[0].id)
        else:
            assert retired[0].assertion not in prompt
        return "pair"

    llm = MockLLMClient(key_fn=retire, default_response='{"same":false}')
    stats = run_consolidation(memory, llm_hook=ModelEscalationHook(llm))
    assert stats.llm_calls == 2 and len(memory.list_atoms()) == 2


@pytest.mark.parametrize("change", ["10", "not 12"])
def test_consolidation_keeps_changes_in_number_or_polarity(memory: Memory, change: str) -> None:
    for key, value in [("before", "12"), ("after", change)]:
        _atom(
            memory,
            key,
            _raw(
                memory, f"The daily production deployment window for the Orchid project is {value} hours long in winter"
            ),
        )
    assert not run_consolidation(memory).atoms_deprecated


@pytest.mark.parametrize("difference", ["author", "scope", "exception", "quote"])
def test_identical_claim_cannot_erase_a_different_context(memory: Memory, difference: str) -> None:
    claim = "Use the guest profile"
    _atom(memory, "one", _raw(memory, claim))
    second = _raw(
        memory,
        "Only today " + claim if difference == "quote" else claim,
        user="peer" if difference == "author" else "author",
    )
    labels = {"scope": {"scope": "work"}, "exception": {"relation": "exception"}}
    _atom(memory, "two", second, assertion=claim, fields=labels.get(difference))
    llm = MockLLMClient(default_response='{"same":true}')
    stats = run_consolidation(memory, llm_hook=ModelEscalationHook(llm))
    assert stats.atoms_deprecated == stats.llm_calls == len(llm.calls) == 0


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("I order soup but not rice.", "I order rice but not soup."),
        ("Project Elm requires signed weekly releases.", "Project Fir requires signed weekly releases."),
        ("Orchid builds every 12 days.", "Orchid builds every 12 hours."),
    ],
)
def test_a_bad_model_cannot_erase_distinct_facts(memory: Memory, left: str, right: str) -> None:
    _atom(memory, "a", _raw(memory, left))
    _atom(memory, "b", _raw(memory, right))
    llm = MockLLMClient(default_response='{"same":true}')
    stats = run_consolidation(memory, llm_hook=ModelEscalationHook(llm))
    assert stats.atoms_deprecated == stats.llm_calls == len(llm.calls) == 0


def test_a_vague_bridge_does_not_merge_opposing_choices(memory: Memory) -> None:
    _atom(memory, "a", _raw(memory, "I order soup but not rice."))
    _atom(memory, "b", _raw(memory, "I order rice but not soup."))
    _atom(memory, "c", _raw(memory, "I order soup but not bread."), importance="high")
    llm = MockLLMClient(default_response='{"same":true}')
    stats = run_consolidation(memory, llm_hook=ModelEscalationHook(llm))
    assert stats.llm_calls == 2 and stats.atoms_deprecated == 0
    assert len(memory.list_atoms()) == 3


def test_high_similarity_needs_explicit_budget_and_confirmation(
    memory: Memory, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in ("likes", "prefers"):
        _atom(
            memory,
            name,
            _raw(memory, f"The user {name} to read the full weekly production report in French every Friday morning."),
        )
    monkeypatch.setattr(consolidate_cmd, "get_memory", lambda ctx: memory)
    runner = CliRunner()
    dry_run = runner.invoke(consolidate_cmd.consolidate_group, ["run", "--dry-run"], obj={"output_json": True})
    assert dry_run.exit_code == 0 and json.loads(dry_run.output)["atoms_deprecated"] == 0
    help_output = runner.invoke(consolidate_cmd.consolidate_group, ["run", "--help"])
    assert help_output.exit_code == 0 and "normalized exact matches" in " ".join(help_output.output.split())
    llm = MockLLMClient(default_response='{"same":true}')
    hook = ModelEscalationHook(llm)
    assert run_consolidation(memory, llm_hook=hook, max_llm_calls=0).atoms_deprecated == 0
    assert not llm.calls
    stats = run_consolidation(memory, llm_hook=hook, max_llm_calls=1)
    assert stats.atoms_deprecated == stats.llm_calls == len(llm.calls) == 1


@pytest.mark.parametrize("legacy", [True, False])
def test_page_reads_recheck_secondary_citations_and_allow_clean_regeneration(memory: Memory, legacy: bool) -> None:
    evidence = _raw(memory, "The private designation")
    _atom(memory, "hidden", _raw(memory, "Orchid uses Juniper"), secondary=evidence)
    kept = _atom(memory, "public", _raw(memory, "Orchid uses Marigold", user="other"))
    memory.apply_entity_page_user_edit(_ENTITY, summary_markdown="## My Notes\nHandwritten.")
    if legacy:
        assert memory.apply_entity_page_regen(
            _ENTITY, summary_markdown="Juniper\n\n## My Notes\nHandwritten.", headline="Juniper", topics=[]
        )
    else:
        assert regenerate_page(memory, _ENTITY, llm=MockLLMClient(default_response=_page("Juniper"))).success
    service = MemoryService(memory)
    path = f"page/{_ENTITY}.md"
    assert _headline(memory) == ["Juniper"]
    assert "Juniper" in service.get(path)["excerpt"]
    _raw(memory, "Forget " + evidence.content)
    _raw(memory, "Forget " + kept.verbatim_quote)  # Different author, still allowed.
    assert not _headline(memory)
    with pytest.raises(_NotFoundError):
        service.get(path)
    llm = MockLLMClient(default_response=_page("Marigold"))
    result = regenerate_page(memory, _ENTITY, llm=llm)
    assert result.success and "Handwritten." in result.summary_markdown
    assert "Juniper" not in llm.calls[0].prompt and "Marigold" in llm.calls[0].prompt
    assert _headline(memory) == ["Marigold"]
    assert "Marigold" in service.get(path)["excerpt"]
    assert memory.apply_entity_page_user_edit(_ENTITY, summary_markdown="Marigold\n\n## My Notes\nNew note.")
    assert "New note." in service.get(path)["excerpt"]


def test_generated_notes_cannot_outlive_their_source(memory: Memory) -> None:
    hidden = _atom(memory, "one", _raw(memory, "Orchid uses Juniper"))
    llm = MockLLMClient(default_response=_page("Body\n\n## My Notes\nJuniper"))
    result = regenerate_page(memory, _ENTITY, llm=llm)
    assert result.success and result.summary_markdown == "Body"
    _raw(memory, "Forget " + hidden.verbatim_quote)
    retry = regenerate_page(memory, _ENTITY, llm=llm)
    assert retry.success and not retry.summary_markdown


@pytest.mark.parametrize("legacy", [True, False])
def test_dirty_page_cannot_quote_retired_evidence(memory: Memory, legacy: bool) -> None:
    atom = _atom(memory, "old", _raw(memory, "Orchid uses Juniper"))
    _atom(memory, "other", _raw(memory, "Orchid uses Marigold"))
    if legacy:
        assert memory.apply_entity_page_regen(_ENTITY, summary_markdown="Juniper", headline="Juniper", topics=[])
    else:
        assert regenerate_page(memory, _ENTITY, llm=MockLLMClient(default_response=_page("Juniper"))).success
    assert memory.deprecate_atom(atom.id)
    with pytest.raises(_NotFoundError):
        MemoryService(memory).get(f"page/{_ENTITY}.md")
    control = _raw(memory, "Forget " + atom.verbatim_quote)
    stats = run_gc(memory, now=datetime.now(UTC) + timedelta(days=365), orphan_raw_days=0)
    assert stats.deprecated_atoms_deleted == 1 and memory.get_raw(control.id) is None
    assert not _headline(memory)
    with pytest.raises(_NotFoundError):
        MemoryService(memory).get(f"page/{_ENTITY}.md")
    llm = MockLLMClient(default_response=_page("Marigold"))
    assert regenerate_page(memory, _ENTITY, llm=llm).success
    assert "Juniper" not in llm.calls[0].prompt and _headline(memory) == ["Marigold"]


def test_concurrent_regeneration_cannot_authorize_the_previous_page(
    memory: Memory, peer: Memory, monkeypatch: pytest.MonkeyPatch
) -> None:
    hidden = _atom(memory, "old", _raw(memory, "Orchid uses Juniper"))
    _atom(memory, "other", _raw(memory, "Orchid uses Marigold"))
    assert regenerate_page(memory, _ENTITY, llm=MockLLMClient(default_response=_page("Juniper")), now=_DAY).success
    read = memory.get_entity_page

    def regenerate_after_read(entity_id: str) -> EntityPage | None:
        previous = read(entity_id)
        monkeypatch.setattr(memory, "get_entity_page", read)
        _raw(peer, "Forget " + hidden.verbatim_quote)
        llm = MockLLMClient(default_response=_page("Marigold"))
        assert regenerate_page(peer, entity_id, llm=llm, now=_DAY).success
        return previous

    monkeypatch.setattr(memory, "get_entity_page", regenerate_after_read)
    assert _headline(memory) == []
    assert _headline(memory) == ["Marigold"]


def test_a_withdrawn_atom_does_not_consume_the_only_page_slot(memory: Memory) -> None:
    kept = _atom(memory, "older", _raw(memory, "Orchid uses Marigold"))
    hidden = _atom(memory, "newer", _raw(memory, "Orchid uses Juniper"))
    _raw(memory, "Forget " + hidden.verbatim_quote)
    llm = MockLLMClient(default_response=_page("Marigold"))
    result = regenerate_page(memory, _ENTITY, llm=llm, max_atoms=1)
    assert result.success and len(llm.calls) == 1
    assert kept.assertion in llm.calls[0].prompt and hidden.assertion not in llm.calls[0].prompt


def test_withdrawal_during_regeneration_rejects_snapshot_without_a_page_edit(memory: Memory, peer: Memory) -> None:
    atom = _atom(memory, "one", _raw(memory, "Orchid uses Juniper"))
    before = memory.get_entity_page(_ENTITY)

    def withdraw(prompt: str) -> str:
        assert atom.assertion in prompt
        _raw(peer, "Forget " + atom.verbatim_quote)
        return "page"

    llm = MockLLMClient(key_fn=withdraw, default_response=_page("Juniper"))
    result = regenerate_page(memory, _ENTITY, llm=llm)
    assert not result.success and result.reason == "stale_snapshot"
    assert memory.get_entity_page(_ENTITY) == before
    assert not memory.list_journal(action="page_regen")
    retry = regenerate_page(memory, _ENTITY, llm=llm)
    assert retry.success and not retry.summary_markdown and len(llm.calls) == 1


def _episode(event: RawEvent, *, secondary: RawEvent | None = None) -> Episode:
    return Episode(
        id="ep-" + event.id,
        raw_event_ids=[event.id] if secondary is None else [event.id, secondary.id],
        quote_event_id=event.id,
        verbatim_quote=event.content,
        summary=event.content,
        occurred_at=_DAY,
        emotion="neutral",
        intensity=1,
        topics=[],
        people=[],
        extractor_version="test",
        created_at=_DAY,
    )


@pytest.mark.parametrize("period", ["daily", "weekly", "monthly"])
def test_digest_discards_stale_day_but_keeps_its_other_episodes(memory: Memory, period: DigestPeriod) -> None:
    secondary = _raw(memory, "Private evidence")
    hidden = _episode(_raw(memory, "I saw Juniper"), secondary=secondary)
    kept = _episode(_raw(memory, "I saw Marigold"))
    memory.add_episodes([hidden, kept])
    old = generate_digest(memory, period_kind="daily", when=_DAY)
    assert "Juniper" in old.digest.markdown
    control = _raw(memory, "Forget " + secondary.content)
    memory.add_episodes([_episode(control)])
    llm = MockLLMClient(default_response="# Marigold")
    digest = generate_digest(memory, period_kind=period, when=_DAY, llm=llm)
    assert digest.digest.episode_ids == [kept.id]
    assert "Marigold" in llm.calls[0].prompt
    assert "Juniper" not in llm.calls[0].prompt and secondary.content not in llm.calls[0].prompt
    fallback = generate_digest(memory, period_kind=period, when=_DAY)
    assert "Marigold" in fallback.digest.markdown and "Juniper" not in fallback.digest.markdown


def test_digest_discards_model_output_after_midflight_withdrawal(memory: Memory, peer: Memory, tmp_path: Path) -> None:
    hidden = _episode(_raw(memory, "I saw Juniper"))
    kept = _episode(_raw(memory, "I saw Marigold"))
    memory.add_episodes([hidden, kept])

    def withdraw(prompt: str) -> str:
        assert hidden.summary in prompt
        _raw(peer, "Forget " + hidden.verbatim_quote)
        return "digest"

    llm = MockLLMClient(key_fn=withdraw, default_response="# Juniper")
    result = generate_digest(memory, period_kind="daily", when=_DAY, llm=llm, output_dir=tmp_path)
    assert not result.used_llm and result.digest.episode_ids == [kept.id]
    [saved] = memory.list_digests(period_kind="daily")
    assert result.file_path is not None
    assert result.file_path.read_text(encoding="utf-8") == saved.markdown == result.digest.markdown
    assert "Marigold" in saved.markdown and "Juniper" not in saved.markdown


def test_orphan_gc_cannot_restore_a_withdrawn_daily_digest(memory: Memory) -> None:
    hidden = _episode(_raw(memory, "I saw Juniper"))
    memory.add_episodes([hidden])
    prior = generate_digest(memory, period_kind="daily", when=_DAY)
    assert "Juniper" in prior.digest.markdown
    control = _raw(memory, "Forget " + hidden.verbatim_quote)
    run_gc(memory, now=datetime.now(UTC) + timedelta(days=365), orphan_raw_days=0)
    assert memory.get_raw(control.id) is None and memory.get_raw(hidden.quote_event_id) is not None
    llm = MockLLMClient(raise_on_call=True)
    weekly = generate_digest(memory, period_kind="weekly", when=_DAY, llm=llm)
    assert not llm.calls and not weekly.digest.episode_ids and "Juniper" not in weekly.digest.markdown


@pytest.mark.parametrize("legacy", [True, False])
def test_raw_purge_cannot_reactivate_a_withdrawn_page_or_digest(memory: Memory, legacy: bool) -> None:
    private = memory.add_raw(
        "Orchid uses Juniper",
        event_type="user_message",
        host="chat",
        user="author",
        session_id="s",
        timestamp=datetime.now(UTC) - timedelta(days=1),
    )
    visible = _raw(memory, "Orchid uses Marigold")
    _atom(memory, "old", private)
    _atom(memory, "other", visible)
    hidden, retained = _episode(private), _episode(visible)
    memory.add_episodes([hidden, retained])
    daily = generate_digest(memory, period_kind="daily", when=_DAY)
    assert "Juniper" in daily.digest.markdown
    if legacy:
        assert memory.apply_entity_page_regen(_ENTITY, summary_markdown="Juniper", headline="Juniper", topics=[])
    else:
        assert regenerate_page(memory, _ENTITY, llm=MockLLMClient(default_response=_page("Juniper"))).success
    _raw(memory, "Forget " + private.content)
    assert not _headline(memory)
    assert memory.backend.delete_raw_before(visible.timestamp) == 1
    assert memory.get_raw(private.id) is None and not _headline(memory)
    with pytest.raises(_NotFoundError):
        MemoryService(memory).get(f"page/{_ENTITY}.md")
    llm = MockLLMClient(default_response=_page("Marigold"))
    assert regenerate_page(memory, _ENTITY, llm=llm).success
    assert "Juniper" not in llm.calls[0].prompt and _headline(memory) == ["Marigold"]
    weekly = generate_digest(memory, period_kind="weekly", when=_DAY)
    assert weekly.digest.episode_ids == [retained.id]
    assert "Marigold" in weekly.digest.markdown and "Juniper" not in weekly.digest.markdown


def test_older_source_snapshot_cannot_authorize_an_untracked_rewrite(memory: Memory) -> None:
    _atom(memory, "original", _raw(memory, "Orchid uses Marigold"))
    assert regenerate_page(memory, _ENTITY, llm=MockLLMClient(default_response=_page("Marigold"))).success
    assert _headline(memory) == ["Marigold"]
    assert memory.apply_entity_page_regen(_ENTITY, summary_markdown="Other", headline="Other", topics=[])
    assert not _headline(memory)
    with pytest.raises(_NotFoundError):
        MemoryService(memory).get(f"page/{_ENTITY}.md")
    assert regenerate_page(memory, _ENTITY, llm=MockLLMClient(default_response=_page("Restored"))).success
    assert _headline(memory) == ["Restored"]
