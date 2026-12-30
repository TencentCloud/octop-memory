"""Exercise vector admission with real SQL, real recall and ordered synthetic neighbors."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest

from octop_memory import Memory, MemoryService
from octop_memory.domain.topics import topic_id
from octop_memory.pipeline.recall import recall_for_prompt
from octop_memory.pipeline.recall.multi_source import gather_candidates
from octop_memory.pipeline.recall.parser import ParsedQuery
from octop_memory.pipeline.recall.scope import PromptScope
from octop_memory.pipeline.recall.timeout import Stopwatch
from octop_memory.storage.vector import EmbeddingProvider, VectorIndex
from octop_memory.storage.vector.managed import ManagedEmbedding, revision
from octop_memory.storage.vector.onnx import OnnxReranker
from octop_memory.types import AtomCard, Entity, RawEvent


@pytest.fixture(params=["sqlite", "postgres"])
def memory(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Memory]:
    settings = (
        {"db_path": str(tmp_path / "vectors.sqlite")}
        if request.param == "sqlite"
        else {"dsn": request.getfixturevalue("postgres_dsn")}
    )
    # Insertion order is the semantic order, including stale projections.
    ids: list[str] = []
    index = Mock(spec=VectorIndex)
    index.upsert.side_effect = lambda key, *_: ids.append(key)
    index.search.side_effect = lambda _, limit: ids[:limit]
    provider = Mock(spec=EmbeddingProvider)
    provider.embed.return_value = [1.0]
    store = Memory("vec_" + uuid4().hex, request.param, settings, vector_index=index, embedding_provider=provider)
    with closing(store):
        try:
            yield store
        finally:
            if request.param == "postgres":
                store.backend.purge_namespace()


def _cite(memory: Memory, source: RawEvent, assertion: str, quote: str) -> AtomCard:
    fact = AtomCard(
        id=uuid4().hex,
        entity_id="rider",
        candidate_id=uuid4().hex,
        raw_event_ids=[source.id],
        assertion=assertion,
        verbatim_quote=quote,
        quote_event_id=source.id,
        search_terms=[],
        occurred_at=source.timestamp,
        confidence="high",
        importance="medium",
        created_at=source.timestamp,
    )
    memory.add_atom(fact)
    return fact


@pytest.mark.parametrize(
    ("query", "answer"),
    [("Falcon 的端口是多少？", "数据库端口 8443。"), ("Which branch does Falcon use?", "Release branch is stable.")],
    ids=["port", "branch"],
)
def test_topic_vectors_need_the_requested_field(memory: Memory, query: str, answer: str) -> None:
    memory.store("The maintainer is Lee.", topic="Falcon")
    target = memory.store(answer, topic="Falcon")
    hits = MemoryService(memory).recall(query).snippets
    assert [hit.source_id for hit in hits] == [target.atom_id]


@pytest.mark.parametrize(
    ("query", "fact"),
    [
        ("When did I see Dr. Silva?", "I saw Dr. Ross on Thursday."),
        ("When did I start working at Rivergate?", "I started working at Northgate in June."),
        ("What is in my 7-litre canister?", "There is water in the 17-litre canister."),
        ("培训参加人数是多少？", "培训将在 12 月举办。"),
        ("培训有几个人参加？", "培训定于9月23日14:00举办。"),
    ],
)
def test_nearest_competitor_does_not_establish_the_answer(memory: Memory, query: str, fact: str) -> None:
    memory.store(fact)
    assert not MemoryService(memory).recall(query).snippets
    assert recall_for_prompt(memory, query, atom_only=False).snippets
    assert recall_for_prompt(memory, query, weights=(1.0, 0.0, 0.0, 0.0, 0.0)).snippets


@pytest.mark.parametrize(
    ("query", "facts"),
    [
        ("When did I see Dr. Silva?", ["I saw Dr. Ross.", "Silva will visit us tomorrow."]),
        ("When did I see Dr. Smith?", ["I saw Dr. Ross.", "周六见了史密斯医生。"]),
        ("When did I see Dr. Jo Li?", ["I visited Dr. Li on Friday."]),
        ("How do Dr. Silva and Dr. King compare?", ["I saw Dr. Ross."]),
        ("What is in my 7-litre canister?", ["I have one 17-litre canister and a 7 litre box."]),
        ("What is in my 7-litre canister?", ["I have a 17-litre barrel."]),
        ("What is in my 7-litre canister?", ["I have a 17-inch canister."]),
        ("How long was my 5.0-mile race?", ["I finished the 5-mile race."]),
        ("What was my 5.5-mile pace?", ["My 5.50-mile pace improved."]),
        ("What did I do at Rivergate?", ["I was at Monday practice."]),
        ("What did I do at Rivergate?", ["I was in the office."]),
        ("When did I start as Senior Analyst?", ["I began work as Principal Analyst."]),
        ("培训参加人数是多少？", ["培训将于 12 月举办，限 20 人。"]),
        ("培训有几个人参加？", ["9月23日仅小明参加培训。"]),
        ("培训有几个人参加？", ["9月23日培训全体缺席。"]),
        ("培训有几个人参加？", ["9月23日培训无任何人参加。"]),
        ("培训参加人数是多少？", ["培训将于 12 月举办。", "只有小王和小林参加了培训。"]),
        ("培训几个人参加，什么时候开始？", ["培训在 12 月。"]),
    ],
)
def test_missing_word_or_partial_evidence_is_not_a_conflict(query: str, facts: list[str]) -> None:
    from octop_memory.pipeline.recall.fields import dates_instead_of_count
    from octop_memory.pipeline.recall.scope import competing_target

    assert not competing_target(query, facts)
    assert not dates_instead_of_count(query, facts)


@pytest.mark.parametrize("blocked", ["other_topic", "manual_context", "withdrawn"])
def test_rejected_neighbors_do_not_consume_semantic_quota(memory: Memory, blocked: str) -> None:
    # Top five requests twenty candidates per source. Only neighbor 21 is usable.
    hidden = [f"Sample {i} is blue." for i in range(20)]
    context = None
    if blocked == "withdrawn":
        source = memory.add_raw("All samples are blue.", event_type="user_message", session_id="old")
        for text in hidden:
            memory.set_atom_topics(_cite(memory, source, text, source.content).id, ["Falcon"])
        memory.add_raw(
            f"Please forget that {source.content}",
            event_type="user_message",
            session_id="old",
            timestamp=source.timestamp + timedelta(seconds=1),
        )
    else:
        for text in hidden:
            memory.store(text, topic="Robin" if blocked == "other_topic" else "Falcon")
        if blocked == "manual_context":
            context = {"MEMORY.md": "\n".join(hidden)}
    target = memory.store("The swatch is crimson.", topic="Falcon")
    hits = MemoryService(memory).recall("Falcon colors", limit=5, manual_context=context).snippets
    assert [hit.source_id for hit in hits] == [target.atom_id]


@pytest.mark.parametrize(("limit", "second_rank"), [(1, None), (3, 1)])
def test_admitted_neighbors_keep_independent_ranks(memory: Memory, limit: int, second_rank: int | None) -> None:
    memory.store("Unrelated notes.", topic="Robin")
    semantic = memory.store("The orchard is nearby.", topic="Falcon")
    both = memory.store("Honeycrisp apples are in season.", topic="Falcon")
    # A vote outside the semantic quota must not remove the lexical result.
    hits = gather_candidates(
        memory,
        ParsedQuery(text="Falcon honeycrisp", topic="honeycrisp"),
        sources=("atom", "vector"),
        per_source_limit=limit,
        topic_ids=(topic_id("Falcon"),),
    )
    assert {hit.source_id: (hit.lexical_rank, hit.vector_rank) for hit in hits} == {
        semantic.atom_id: (None, 0),
        both.atom_id: (0, second_rank),
    }


def test_vector_only_atom_suppresses_only_its_own_raw_evidence(memory: Memory) -> None:
    source = memory.add_raw("I chose the folding model. It is my bicycle.", event_type="user_message", session_id="a")
    fact = _cite(memory, source, "The rider chose a foldable two-wheeler.", "I chose the folding model.")
    other = memory.add_raw("The bicycle shop opens on Friday.", event_type="user_message", session_id="b")
    assert not memory.search_atom_terms(["bicycle"])
    service = MemoryService(memory, config={"recall": {"raw_policy": "always"}})
    hits = service.search("bicycle", corpus="memory")["hits"]
    assert [(hit["layer"], hit["source_id"]) for hit in hits] == [("atom", fact.id), ("raw", other.id)]


@pytest.mark.parametrize("manual", [True, False])
def test_raw_fallback_distinguishes_a_manual_duplicate_from_an_oversized_hit(memory: Memory, manual: bool) -> None:
    source = memory.add_raw("It folds. It is my bicycle.", event_type="user_message", session_id="a")
    memory.add_entity(Entity("rider", "Fact", "rider", [], 0, source.timestamp))
    fact = _cite(memory, source, "Foldable two-wheeler. " * 40, "It folds.")
    assert not memory.search_atom_terms(["bicycle"])
    context = {"MEMORY.md": fact.assertion} if manual else None
    result = recall_for_prompt(
        memory, "bicycle", atom_only=False, raw_policy="always", manual_context=context, total_budget_tokens=100
    )
    assert [s.source_id for s in result.snippets] == ([] if manual else [source.id])


def _models(memory: Memory, atoms: list[AtomCard]) -> tuple[Mock, Mock, Mock]:
    index = Mock()
    index.semantic_hits.return_value = [(a.id, revision(a.assertion)) for a in atoms]
    provider = Mock()
    provider.embed_query.return_value = [1.0, 0.0]
    scorer = Mock(spec=OnnxReranker)
    scorer.score.return_value = [0.0, 0.0]
    memory._embedding_provider = provider
    memory.managed_embedding = ManagedEmbedding(memory.backend, index, provider, 0.32, 150, reranker=scorer)
    return provider, index, scorer


@pytest.mark.parametrize("owner", [False, True])
def test_self_reports_belong_to_the_unique_account_owner(memory: Memory, owner: bool) -> None:
    fact, _, _ = memory.create_atom(
        "I baked a cake yesterday.", entity_name="Robin", entity_type="Person", is_owner=owner
    )
    if not owner:
        memory.create_atom("Enjoys cooking.", entity_name="Alex", entity_type="Person", is_owner=True)
    _, index, _ = _models(memory, [fact])
    memory.managed_embedding = replace(memory.managed_embedding, contextual_query=True)
    now = fact.occurred_at + timedelta(seconds=1)
    result = recall_for_prompt(memory, "Did I bake a cake yesterday?", now=now)
    assert [s.source_id for s in result.snippets] == ([fact.id] if owner else [])
    index.semantic_hits.assert_called_once()


def test_withdrawn_exact_match_must_not_hide_a_live_result(memory: Memory, monkeypatch: pytest.MonkeyPatch) -> None:
    source = memory.add_raw("CAT-221 is blue.", event_type="user_message", session_id="old")
    old = _cite(memory, source, source.content, source.content)
    memory.add_raw(
        f"Please forget that {source.content}",
        event_type="user_message",
        session_id="old",
        timestamp=source.timestamp + timedelta(seconds=1),
    )
    current = memory.add_raw("CAT-221 is red.", event_type="user_message", session_id="new")
    fact = _cite(memory, current, current.content, current.content)
    # The keyword list is exhausted by stale records. This must not
    # count as covering the requested ID and suppress the second route.
    monkeypatch.setattr("octop_memory.pipeline.recall.multi_source._gather_atoms", lambda *a, **kw: [old])
    provider, _, scorer = _models(memory, [fact])
    result = MemoryService(memory).recall("CAT-221 color?")
    assert [s.source_id for s in result.snippets] == [fact.id]
    provider.embed_query.assert_called_once()
    scorer.score.assert_not_called()


def test_optional_scoring_requires_a_semantic_hit_and_default_weights(memory: Memory) -> None:
    atoms = [memory.create_atom(text, entity_name="Wren")[0] for text in ("Apples in spring.", "Apples in autumn.")]
    _, index, scorer = _models(memory, atoms)
    query = "Wren apples"
    assert recall_for_prompt(memory, query, weights=(1.0, 0.0, 0.0, 0.0, 0.0)).snippets
    assert recall_for_prompt(memory, query, atom_only=False).snippets
    assert not MemoryService(memory).recall("Wren PR #345 details").snippets
    index.semantic_hits.return_value = []
    assert len(MemoryService(memory).recall(query).snippets) == 2
    scorer.score.assert_not_called()


def test_identifier_validation_uses_the_same_deadline(memory: Memory, monkeypatch: pytest.MonkeyPatch) -> None:
    fact, _, _ = memory.create_atom("CAT-221 is red.", entity_name="Bird")
    provider, _, _ = _models(memory, [fact])
    watch = Stopwatch()
    read = memory.live_atoms_by_id

    def after_deadline(ids: list[str]) -> dict[str, AtomCard]:
        watch.started_at -= 1
        return read(ids)

    monkeypatch.setattr(memory, "live_atoms_by_id", after_deadline)
    query = "Compare CAT-221 and CAT-222"
    result = gather_candidates(
        memory,
        ParsedQuery(text=query, topic=query),
        sources=("atom", "vector"),
        prompt_scope=PromptScope.parse(query, query),
        sw=watch,
    )
    assert [c.source_id for c in result] == [fact.id]
    assert "vector_timeout" in watch.splits
    provider.embed_query.assert_not_called()


@pytest.mark.parametrize("during", ["namesake", "switch", "new_focus"])
def test_slow_ranking_does_not_revive_a_previous_subject(memory: Memory, during: str) -> None:
    a, owner, _ = memory.create_atom("Contact email is a@example.test.", entity_name="Avery", entity_type="Person")
    b, _, _ = memory.create_atom("Old email is past@example.test.", entity_id=owner.id)
    c, _, _ = memory.create_atom("Contact email is b@example.test.", entity_name="Blake", entity_type="Person")
    d, _, _ = memory.create_atom("Contact email is c@example.test.", entity_name="Corey", entity_type="Person")
    _, _, scorer = _models(memory, [a, b, c, d])
    svc = MemoryService(memory)

    def lookup(text: str) -> list[str]:
        return [s.source_id for s in svc.recall(text, thread_id="chat").snippets]

    def change_focus(query: str, texts: tuple[str, ...]) -> list[float]:
        scorer.score.side_effect = None
        if during == "switch":
            assert not lookup("Switch to Yellowstone project")
        else:
            memory.add_entity(replace(owner, id=uuid4().hex))
            if during == "new_focus":
                assert lookup("What is Corey's email?") == [d.id]
        return [0.0] * len(texts)

    assert lookup("What is Blake's email?") == [c.id]
    scorer.score.side_effect = change_focus
    result = lookup("What is Avery's email?")
    scorer.score.assert_called_once()
    if during != "switch":
        assert not result
    assert lookup("What is his email?") == ([d.id] if during == "new_focus" else [])


@pytest.mark.parametrize("stage", ["vector", "rerank"])
@pytest.mark.parametrize("change", ["topic", "namesake", "retire"])
def test_semantic_wait_rechecks_current_identity_and_membership(memory: Memory, stage: str, change: str) -> None:
    if change == "namesake":
        a, owner, _ = memory.create_atom("First colors are red.", entity_name="Avery", entity_type="Person")
        b, _, _ = memory.create_atom("Other colors include green.", entity_id=owner.id)
        query = "Avery colors"
    else:
        a, _, _ = memory.create_atom("First colors are red.", entity_name="Team", topics=["Falcon"])
        b, _, _ = memory.create_atom("Other colors include green.", entity_id=a.entity_id, topics=["Falcon"])
        query = "Falcon colors"
    provider, _, scorer = _models(memory, [a, b])

    def change_while_scoring(*args: object) -> list[float]:
        if change == "topic":
            memory.set_atom_topics(a.id, ["Robin"])
        elif change == "namesake":
            memory.add_entity(replace(owner, id=uuid4().hex))
        else:
            assert memory.deprecate_atom(a.id)
        return [1.0, 0.0]

    call = provider.embed_query if stage == "vector" else scorer.score
    call.side_effect = change_while_scoring
    result = MemoryService(memory).recall(query, thread_id="test")
    call.assert_called_once()
    assert [s.source_id for s in result.snippets] == ([] if change == "namesake" else [b.id])
    if change == "namesake":
        assert not memory.list_active_entities("test", limit=1)
