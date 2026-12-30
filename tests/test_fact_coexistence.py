"""Compare only claims about the same object. Never approve an inferred correction."""

import json
from collections.abc import Iterator
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from octop_memory import Memory
from octop_memory.pipeline.promotion import PromotionWorker
from octop_memory.pipeline.promotion.checks import check_conflict
from octop_memory.pipeline.promotion.llm_hook import ModelEscalationHook
from octop_memory.ports.llm import MockLLMClient
from octop_memory.types import Candidate


@pytest.fixture(params=["sqlite", "postgres"])
def db(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Memory]:
    config = (
        {"db_path": str(tmp_path / "claims.sqlite")}
        if request.param == "sqlite"
        else {"dsn": request.getfixturevalue("postgres_dsn")}
    )
    with closing(Memory("claims_" + uuid4().hex, request.param, config)) as memory:
        try:
            yield memory
        finally:
            if request.param == "postgres":
                from octop_memory.storage.backends.postgres import PostgresMemoryBackend

                assert isinstance(memory.backend, PostgresMemoryBackend)
                memory.backend.purge_namespace()


def _claim(db: Memory, text: str, *, quote: str = "", **payload: str) -> Candidate:
    raw = db.add_raw(quote or text, event_type="user_message", host="example", user="owner")
    candidate = Candidate(
        id=uuid4().hex,
        candidate_type="Fact",
        status="pending",
        title=text,
        assertion=text,
        verbatim_quote=raw.content,
        raw_event_ids=[raw.id],
        quote_event_id=raw.id,
        subject_name="User",
        subject_entity_type="Person",
        subject_is_owner=True,
        target_entity_id=None,
        confidence="high",
        importance="medium",
        recommended_action="promote",
        promotion_reason="",
        extractor_version="v3.0" if payload else "v2.8",
        created_at=raw.timestamp,
        session_id=raw.session_id,
        payload=payload,
    )
    db.add_candidate(candidate)
    return candidate


@pytest.mark.parametrize(
    ("one", "other"),
    [
        ("我的山谷项目每晚自动备份服务器日志。", "我的蓝湖项目每晚不自动备份服务器日志。"),
        ("Project Cedar requires signed releases.", "Project Maple requires signed releases."),
        ("I require signatures for the Amber project.", "I require signatures for the Azure project."),
        ("Ticket #815 has an open review.", "Ticket #8155 has an open review."),
        ("订单 A-612 默认使用工作地址。", "订单 A-613 默认使用工作地址。"),
    ],
)
def test_two_distinct_objects_in_both_sources_need_no_call(db: Memory, one: str, other: str) -> None:
    model = MockLLMClient(raise_on_call=True)
    result = db.promote_candidates([_claim(db, one), _claim(db, other)], llm_hook=ModelEscalationHook(model))
    assert result.promoted == 2
    assert result.llm_calls == len(model.calls) == 0
    assert {a.assertion for a in db.list_atoms()} == {one, other}


@pytest.mark.parametrize(
    ("before", "after", "quote"),
    [
        ("Project Cedar requires signed releases.", "Project Maple requires signed releases.", "Require signatures."),
        ("My only project is Cedar.", "My only project is Maple.", ""),
        ("My project requires signed releases.", "The project requires signed releases.", ""),
        ("Project Elm and Oak need review.", "Project Fir and Oak need review.", ""),
        ("Project Elm is my sole assignment.", "Project Fir is my sole assignment.", ""),
        ("Ticket #410 ships in 2027.", "Ticket #410 ships in 2028.", ""),
        ("Ticket #0410 has an open review.", "Ticket #410 has an open review.", ""),
        ("Ticket #410 and #821 are closed.", "Ticket #415 and #821 are closed.", ""),
        ("Ticket #410 is linked to Ticket #821.", "Ticket #410 is linked to Ticket #822.", ""),
        ("我的这个项目每周三自动更新依赖。", "我的那个项目每周三自动更新依赖。", ""),
        ("山谷和蓝湖项目每周自动更新依赖。", "海岸和蓝湖项目每周自动更新依赖。", ""),
    ],
)
def test_missing_ambiguous_or_changed_context_cannot_prove_independence(
    db: Memory, before: str, after: str, quote: str
) -> None:
    result = db.promote_candidates([_claim(db, before), _claim(db, after, quote=quote)])
    assert result.promoted == result.conflicts == 1
    assert [a.assertion for a in db.list_atoms()] == [before]


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("I play weekly.", "I never play."),
        ("I order soup but not rice.", "I order rice but not soup."),
        ("我不吃西瓜，只吃苹果。", "我不吃苹果，只吃西瓜。"),
    ],
)
def test_opposing_choices_need_review_even_when_similarity_is_low(db: Memory, before: str, after: str) -> None:
    model = MockLLMClient(raise_on_call=True)
    one, two = _claim(db, before), _claim(db, after)
    result = db.promote_candidates([one, two], llm_hook=ModelEscalationHook(model))
    assert result.promoted == result.conflicts == 1
    assert result.llm_calls == len(model.calls) == 0
    assert not result.decisions[1].outcome.confirmed_target
    assert db.list_journal(action="conflict", target_candidate_id=two.id)[0].target_atom_id is None
    assert [a.candidate_id for a in db.list_atoms()] == [one.id]


@pytest.mark.parametrize("verdict", ["new", "repeat"])
@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("I subscribe to the monthly report.", "I do not subscribe to the monthly report."),
        ("This ship carries freight on weekdays.", "This ship does not carry freight on weekdays."),
        ("I can edit all shared drafts.", "I cannot edit all shared drafts."),
        ("Release verification is enabled.", "Release verification is disabled."),
        ("我允许所有成员查看后续的账单。", "我禁止所有成员查看后续的账单。"),
    ],
)
def test_bad_model_verdict_cannot_clear_a_direct_negation(db: Memory, verdict: str, before: str, after: str) -> None:
    model = MockLLMClient(default_response=json.dumps({"relation": verdict}))
    one = _claim(db, before)
    two = _claim(db, after)
    result = db.promote_candidates([one, two], llm_hook=ModelEscalationHook(model))
    assert result.promoted == result.conflicts == 1 and result.merged == 0
    assert result.llm_calls == len(model.calls) == 1
    assert not result.decisions[1].outcome.confirmed_target
    assert [a.candidate_id for a in db.list_atoms()] == [one.id]


@pytest.mark.parametrize("aspect", ["格式", "输出格式"])
def test_repeat_cannot_hide_negation_even_with_label_drift(db: Memory, aspect: str) -> None:
    one = _claim(db, "月报采用 PDF。", scope="月报", aspect="格式", value="PDF")
    two = _claim(db, "月报不采用 PDF。", scope="月报", aspect=aspect, value="PDF", relation="repeat")
    result = db.promote_candidates([one, two])
    assert result.promoted == result.conflicts == 1 and result.merged == result.llm_calls == 0
    assert not result.decisions[1].outcome.confirmed_target
    assert [a.candidate_id for a in db.list_atoms()] == [one.id]


def test_distinct_properties_can_coexist_but_an_alias_cannot_mask_a_value_change(db: Memory) -> None:
    one = _claim(db, "Newsletter title color is blue.", scope="Newsletter", aspect="title color", value="blue")
    two = _claim(db, "Newsletter link color is blue.", scope="Newsletter", aspect="link color", value="blue")
    three = _claim(db, "Newsletter title color is red.", scope="Newsletter", aspect="heading color", value="red")
    result = db.promote_candidates([one, two, three])
    assert result.promoted == 2 and result.conflicts == 1
    assert result.decisions[2].outcome.matched_atom_id is None
    assert {a.candidate_id for a in db.list_atoms()} == {one.id, two.id}


def test_a_ticket_id_can_identify_an_object_instead_of_a_changed_value(db: Memory) -> None:
    first = _claim(db, "Ticket #280 is open.", scope="ticket 280", aspect="id", value="280")
    second = _claim(db, "Ticket #2801 is open.", scope="ticket 2801", aspect="id", value="2801")
    result = db.promote_candidates([first, second])
    assert result.promoted == 2 and result.llm_calls == 0


def test_paraphrases_cannot_hide_opposing_source_quotes(db: Memory) -> None:
    labels = dict(scope="signing", aspect="required", value="releases")
    first = _claim(db, "Releases must be signed.", quote="I sign all releases.", **labels)
    second = _claim(db, "Releases go out unsigned.", quote="I do not sign all releases.", relation="repeat", **labels)
    result = db.promote_candidates([first, second])
    assert result.promoted == result.conflicts == 1 and result.merged == result.llm_calls == 0


def test_bad_labels_cannot_retire_another_project_on_approval(db: Memory) -> None:
    common = dict(scope="default", aspect="timezone")
    one = _claim(db, "Project Maple publishes in UTC.", value="UTC", **common)
    two = _claim(db, "Project River publishes in GMT.", value="GMT", relation="change", **common)
    result = db.promote_candidates([one, two])
    assert result.conflicts == 1 and result.decisions[1].outcome.matched_atom_id is None
    draft = db.get_candidate(two.id)
    assert draft and PromotionWorker(db).approve(draft).atom
    assert {a.candidate_id for a in db.list_atoms()} == {one.id, two.id}


def test_legacy_exception_and_reversed_quote_cannot_age_into_a_default(db: Memory) -> None:
    one = _claim(db, "Only today use the guest profile.", relation="exception")
    two = _claim(db, "I approve monthly bills.", quote="I do not approve monthly bills.")
    worker = PromotionWorker(db)
    assert worker.promote([one, two]).needs_review == 2
    for candidate in (one, two):
        draft = db.get_candidate(candidate.id)
        assert draft and draft.status == "needs_review"
        assert not worker.promote_stale(draft, when=draft.created_at + timedelta(days=14))
        assert worker.promote([draft]).needs_review == 1
    assert not db.list_atoms()


@pytest.mark.parametrize("relation", ["change", "repeat", "conflict", "exception"])
def test_expiry_cannot_approve_a_lost_target_even_when_the_entity_is_absent(db: Memory, relation: str) -> None:
    claim = _claim(db, "Use French for all future invoices.", relation=relation)
    db.update_candidate_status(claim.id, status="needs_review")
    draft = db.get_candidate(claim.id)
    assert draft
    assert not PromotionWorker(db).promote_stale(draft, when=draft.created_at + timedelta(days=14))
    assert not db.list_atoms() and not db.list_entities()


def test_unrelated_neighbors_cannot_create_a_new_model_call_or_retirement_target(db: Memory) -> None:
    one = _claim(db, "Project Cedar requires signed releases.")
    two = _claim(db, "Project Maple requires signed releases.")
    worker = PromotionWorker(db)
    atom = worker.approve(one).atom
    assert atom and worker.approve(two).atom
    three = _claim(db, "Project Maple requires unsigned releases.")
    verdict = check_conflict(three, entity_id=atom.entity_id, atom_lookup=db)
    assert verdict and verdict.kind == "conflict" and not verdict.confirmed_target
    assert not db.list_journal(action="conflict", target_candidate_id=three.id)
    client = MockLLMClient(raise_on_call=True)
    result = db.promote_candidates([three], llm_hook=ModelEscalationHook(client))
    assert result.conflicts == 1 and result.llm_calls == len(client.calls) == 0


@pytest.mark.parametrize("verdict", ["new", "repeat", "change"])
def test_withdrawn_while_comparing_a_pending_draft(db: Memory, verdict: str) -> None:
    one = _claim(db, "I usually attend workshops on Tuesdays.")
    two = _claim(db, "I usually attend workshops on Sundays.")
    original = db.promote_candidates([one]).decisions[0].atom

    def withdraw(prompt: str) -> str:
        assert two.assertion in prompt
        db.add_raw("Forget " + two.assertion, event_type="user_message", host="example", user="owner")
        return "pair"

    model = MockLLMClient(key_fn=withdraw, default_response=json.dumps({"relation": verdict}))
    report = db.promote_candidates([two], llm_hook=ModelEscalationHook(model))
    assert report.needs_review == report.llm_calls == len(model.calls) == 1
    assert db.list_atoms() == [original]
    saved = db.get_candidate(two.id)
    assert saved and saved.status == "needs_review" and "unavailable_source" in saved.promotion_reason
    assert not db.list_journal(target_candidate_id=two.id)


@pytest.mark.parametrize("retire", ["withdraw", "deprecate"])
def test_retired_during_comparison_cannot_consume_the_fresh_draft(db: Memory, retire: str) -> None:
    one = _claim(db, "I usually attend workshops on Tuesdays.")
    two = _claim(db, "I usually attend workshops on Sundays.")
    original = db.promote_candidates([one]).decisions[0].atom
    assert original

    def interleave(prompt: str) -> str:
        assert one.assertion in prompt
        if retire == "withdraw":
            db.add_raw("Forget " + one.assertion, event_type="user_message", host="example", user="owner")
        else:
            db.deprecate_atom(original.id)
        return "pair"

    model = MockLLMClient(key_fn=interleave, default_response='{"relation":"repeat"}')
    report = db.promote_candidates([two], llm_hook=ModelEscalationHook(model))
    assert report.needs_review == report.llm_calls == len(model.calls) == 1
    assert report.merged == 0 and not db.list_journal(target_candidate_id=two.id)
    saved = db.get_candidate(two.id)
    assert saved and saved.status == "needs_review"


def test_withdrawn_opposition_before_promotion_cannot_block_a_fresh_statement(db: Memory) -> None:
    one = _claim(db, "I keep blue instead of purple.")
    two = _claim(db, "I keep purple instead of blue.")
    assert db.promote_candidates([one]).promoted == 1
    db.add_raw("Forget " + one.assertion, event_type="user_message", host="example", user="owner")
    report = db.promote_candidates([two])
    assert report.promoted == 1 and report.llm_calls == 0


def _preference(
    db: Memory,
    message: str,
    quote: str,
    value: str | None,
    *,
    field: str = "常用纸张",
    scope: str = "素描",
    user: str = "reader",
    session: str = "one",
    change: bool = False,
    action: str = "promote",
) -> Candidate:
    from octop_memory import MemoryService

    MemoryService(db, host="demo").capture_turn(user=message, session_id=session, user_id=user)
    raw = db.list_raw(session_id=session, limit=1)[0]
    claim = {
        "candidate_type": "Preference",
        "subject": {"name": "User", "entity_type": "Person", "role": "owner"},
        "assertion": quote.replace("我的", "用户的", 1),
        "verbatim_quote": quote,
        "source_refs": [raw.id],
        "quote_event_id": raw.id,
        "scope": scope,
        "aspect": field,
        "relation": "change" if change else "new",
        "confidence": "high",
        "importance": "medium",
        "recommended_action": action,
        **({"value": value} if value else {}),
    }
    model = MockLLMClient(default_response=json.dumps({"episodes": [], "candidates": [claim]}, ensure_ascii=False))
    result = MemoryService(db, host="demo", llm=model).extract(session, regen_pages=False)
    assert not result.get("failure_reason")
    return next(c for c in db.list_candidates() if c.quote_event_id == raw.id)


@pytest.mark.parametrize(
    ("field", "scope", "original", "old", "control", "corrected", "new"),
    [
        (
            "常用纸张",
            "素描",
            "我的常用纸张是宣纸。",
            "宣纸",
            "我刚才打错字了，",
            "我的常用纸张一直是牛皮纸。",
            "牛皮纸",
        ),
        (
            "日期",
            "排球训练",
            "我的排球训练固定在周六。",
            "周六",
            "之前说错了，",
            "我的排球训练一直固定在周日。",
            "周日",
        ),
        (
            "favorite fruit",
            "food",
            "My favorite fruit is kiwi.",
            "kiwi",
            "Typo. ",
            "My favorite fruit has always been mango.",
            "mango",
        ),
    ],
)
def test_only_an_explicit_literal_erratum_withdraws_a_false_history(
    db: Memory, field: str, scope: str, original: str, old: str, control: str, corrected: str, new: str
) -> None:
    from octop_memory.domain.retention import eligible_history, eligible_origins

    prior = _preference(db, original, original, old, field=field, scope=scope)
    current = _preference(db, control + corrected, corrected, new, field=field, scope=scope, change=True)
    assert prior.status == current.status == "promoted"
    assert current.decided_by == "rule"
    atoms = db.list_atoms()
    assert len(atoms) == 2 and not any(a.deprecated_at for a in atoms)
    assert [a.assertion for a in atoms if a.id in eligible_origins(db.backend, atoms)] == [current.assertion]
    assert [e.id for e in eligible_history(db.backend, db.list_raw())] == [current.quote_event_id]
    assert db.get_raw(prior.quote_event_id).content == original


@pytest.mark.parametrize(
    "variant",
    [
        "missing_prior",
        "missing_value",
        "session",
        "user",
        "scope",
        "ask",
        "third_party",
        "inference",
        "deferred",
        "later",
    ],
)
def test_a_preference_change_or_incomplete_erratum_cannot_retire_the_original(db: Memory, variant: str) -> None:
    from octop_memory.domain.retention import eligible_origins

    text = "我的常用纸张是宣纸。"
    prior = _preference(db, text, text, None if variant == "missing_prior" else "宣纸")
    quote = "我的常用纸张一直是牛皮纸。"
    control = {"ask": "是我写错了吗？", "third_party": "同事说我写错了，", "inference": "", "later": "以后改了，"}.get(
        variant, "笔误，"
    )
    current = _preference(
        db,
        control + quote,
        quote,
        None if variant == "missing_value" else "牛皮纸",
        user="someone" if variant == "user" else "reader",
        session="elsewhere" if variant == "session" else "one",
        scope="书法" if variant == "scope" else "素描",
        change=True,
        action="needs_review" if variant == "deferred" else "promote",
    )
    assert current.status in {"conflict", "needs_review"}
    atoms = db.list_atoms()
    assert [a.assertion for a in atoms if a.id in eligible_origins(db.backend, atoms)] == [prior.assertion]


def test_correction_is_local_to_one_event_and_new_value_can_be_withdrawn(db: Memory) -> None:
    from octop_memory.domain.retention import eligible_history, eligible_origins

    old = "我的常用纸张是宣纸。"
    elsewhere = db.add_raw(old, host="demo", user="reader", session_id="project", event_type="user_message")
    prior = _preference(db, old, old, "宣纸")
    quote = "我的常用纸张一直是牛皮纸。"
    new = _preference(db, "笔误，" + quote, quote, "牛皮纸", change=True)
    assert new.decided_by == "rule"
    visible = {e.id for e in eligible_history(db.backend, db.list_raw())}
    assert visible == {elsewhere.id, new.quote_event_id}
    assert prior.quote_event_id not in visible
    db.add_raw("请忘记我的常用纸张。", host="demo", user="reader", session_id="ctrl", event_type="user_message")
    assert not eligible_origins(db.backend, db.list_atoms())
    assert not eligible_history(db.backend, db.list_raw())


def test_endorsing_a_duplicate_prevents_automatic_correction(db: Memory) -> None:
    from octop_memory.domain.retention import eligible_origins

    old = "我的常用纸张是宣纸。"
    _preference(db, old, old, "宣纸")
    _preference(db, old, old, "宣纸", session="two")
    [atom] = db.list_atoms()
    assert len(db.list_journal(target_atom_id=atom.id)) == 2
    quote = "我的常用纸张一直是牛皮纸。"
    new = _preference(db, "笔误，" + quote, quote, "牛皮纸", change=True)
    assert new.status == "conflict"
    assert atom.id in eligible_origins(db.backend, db.list_atoms())


def test_erratum_cannot_bypass_an_ongoing_opt_out(db: Memory) -> None:
    from octop_memory import MemoryService

    service = MemoryService(db, host="demo")
    service.capture_turn(user="以后不要再记我的常用纸张。", user_id="reader", session_id="ctrl")
    service.capture_turn(user="笔误，我的常用纸张一直是牛皮纸。", user_id="reader", session_id="elsewhere")
    assert "牛皮纸" not in repr(db.list_raw())


@pytest.mark.parametrize("rejected", [True, False])
def test_erratum_reextraction_cannot_override_an_earlier_review(db: Memory, rejected: bool) -> None:
    from dataclasses import replace

    from octop_memory.domain.retention import eligible_origins

    old = "我的常用纸张是宣纸。"
    _preference(db, old, old, "宣纸")
    [before] = db.list_atoms()
    quote = "我的常用纸张一直是牛皮纸。"
    held = _preference(db, "笔误，" + quote, quote, "牛皮纸", change=True, action="needs_review")
    if rejected:
        db.update_candidate_status(held.id, status="rejected", decided_by="user")
    replayed = replace(
        held,
        id=uuid4().hex,
        status="pending",
        recommended_action="promote",
        payload={k: v for k, v in held.payload.items() if k != "model_deferred"},
        decided_by=None,
        decided_at=None,
        promotion_reason="",
    )
    db.add_candidate(replayed)
    assert db.promote_candidates([replayed]).conflicts == 1
    assert before.id in eligible_origins(db.backend, db.list_atoms())
