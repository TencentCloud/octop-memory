"""Scope persistent privacy controls and verify rewrites of surviving instructions."""

from dataclasses import replace
from uuid import uuid4

import pytest

from octop_memory import Memory, MemoryService
from octop_memory.domain import withdrawals
from octop_memory.domain.retention import eligible_history, eligible_origins, fact_history
from octop_memory.pipeline.promotion import PromotionWorker
from octop_memory.types import CodexFact, RawEvent


def _write(db: Memory, text: str, *, writer: str = "writer") -> RawEvent:
    return db.add_raw(
        text,
        event_type="user_message",
        host="codex",
        user=writer,
        session_id=uuid4().hex,
        payload={"turn_id": uuid4().hex, "codex_review": True},
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("我喜欢慢跑和喝咖啡。", {"exercise/preference", "coffee/preference"}),
        ("我不喜欢健身，但喜欢喝茶。", {"exercise/preference", "tea/preference"}),
        ("我平时喜欢瑜伽，因为朋友常约我。", {"exercise/preference"}),
        ("我喜欢游泳。以后周报周四发。", {"exercise/preference", "weekly report/schedule"}),
        ("我喜欢喝红茶，朋友喜欢游泳。", {"tea/preference"}),
        ("I enjoy swimming and coffee.", {"exercise/preference", "coffee/preference"}),
        ("I like swimming because my friend invited me.", {"exercise/preference"}),
        pytest.param("我喜欢游泳。" + "其他内容" * 150, {"exercise/preference"}, id="long-tail"),
        pytest.param("我喜欢游泳" + "哈" * 530, {"exercise/preference"}, id="long-clause"),
        pytest.param("其他内容" * 125 + "。我喜欢游泳。", {"exercise/preference"}, id="late-clause"),
        ("我同事喜欢游泳。", set()),
        ("我说的是朋友的爱好，喜欢跑步。", set()),
        ("我喜欢看小明游泳。", set()),
        ("例如，我喜欢游泳。", set()),
        ("同学说：“我喜欢游泳。”", set()),
        ("同事说“我喜欢喝咖啡。”。我喜欢跑步。", {"exercise/preference"}),
        ("My friend likes swimming and I like tea.", set()),
        ("I think Alex likes swimming.", set()),
    ],
)
def test_persistent_only_selects_direct_speaker_claims(text: str, expected: set[str]) -> None:
    keys = withdrawals.persistent_selectors(text)
    assert len(keys) == len(set(keys))
    assert set(keys) == expected


def test_stop_applies_to_direct_activity_inside_a_long_or_compound_turn(dual_memory: Memory) -> None:
    db = dual_memory
    _write(db, "以后不要再记我的运动偏好。")
    hidden = [
        _write(db, text)
        for text in (
            "我喜欢游泳和喝红茶。",
            "我喜欢游泳，因为朋友经常约我。",
            "我喜欢游泳。" + "字" * 520,
            "字" * 640 + "。我喜欢游泳。",
            "我平时喜欢喝咖啡，也会去健身。",
        )
    ]
    keep = [
        _write(db, "我同事喜欢游泳。"),
        _write(db, "我喜欢游泳和喝红茶。", writer="other"),
        _write(db, "我喜欢红茶和咖啡。"),
    ]
    assert eligible_history(db.backend, hidden + keep) == keep
    assert not fact_history(db.backend, hidden)
    _write(db, "请重新记住我的运动偏好。")
    fresh = _write(db, "我喜欢游泳和喝红茶。")
    assert eligible_history(db.backend, [*hidden, fresh]) == [fresh]


def test_a_one_time_field_withdrawal_does_not_forbid_new_sports_preferences(dual_memory: Memory) -> None:
    db = dual_memory
    old = _write(db, "我喜欢游泳和喝红茶。")
    separate = _write(db, "我喜欢喝红茶。")
    other = _write(db, "我喜欢喝红茶和看小唐游泳。")
    _write(db, "请忘记我的运动偏好。")
    fresh = _write(db, "我喜欢游泳和喝红茶。")
    assert eligible_history(db.backend, [old, separate, other, fresh]) == [separate, other, fresh]
    assert not fact_history(db.backend, [old])
    assert not withdrawals.standalone(old.content)


def test_the_reason_does_not_change_the_speaker_or_authorize_an_excerpt(dual_memory: Memory) -> None:
    db = dual_memory
    direct = _write(db, "我喜欢游泳，因为朋友经常约我。")
    reported = _write(db, "我喜欢喝茶，因为朋友喜欢游泳。")
    other = _write(db, "我同事喜欢游泳，因为我经常约他。")
    _write(db, "请忘记我的运动偏好。")
    assert eligible_history(db.backend, [direct, reported, other]) == [reported, other]
    assert not fact_history(db.backend, [direct])
    assert not withdrawals.standalone(direct.content)


def test_conversation_language_does_not_identify_report_language(dual_memory: Memory) -> None:
    db = dual_memory
    keep = [_write(db, "我经常用中文讨论周报模板。"), _write(db, "I discuss weekly reports in English.")]
    old = [_write(db, "我习惯用英文写周报。"), _write(db, "I prefer English weekly reports.")]
    _write(db, "请忘记我的周报语言偏好。")
    assert eligible_history(db.backend, [*keep, *old]) == keep


def test_exercise_control_covers_playing_a_sport_without_absorbing_others_or_equipment(dual_memory: Memory) -> None:
    db = dual_memory
    _write(db, "以后不要再记我的运动偏好。")
    hidden = [
        _write(db, text)
        for text in (
            "我平时喜欢打羽毛球。",
            "我习惯每周日打篮球。",
            "我最喜欢踢足球。",
            "我经常打乒乓球。",
            "I like playing tennis.",
            "I play badminton and drink tea.",
            "I enjoy hiking.",
        )
    ]
    keep = [
        _write(db, text)
        for text in (
            "我朋友喜欢打羽毛球。",
            "我想买羽毛球拍。",
            "我喜欢这座篮球馆。",
            "我喜欢看小唐游泳。",
            "I like tennis shoes.",
            "I am running a project.",
            "I think Alex likes swimming.",
        )
    ]
    assert eligible_history(db.backend, [*hidden, *keep]) == keep
    _write(db, "请重新记住我的运动偏好。")
    fresh = _write(db, "我平时喜欢打羽毛球。")
    assert eligible_history(db.backend, [*hidden, fresh]) == [fresh]


def test_delivery_time_needs_delivery_evidence_in_the_same_clause(dual_memory: Memory) -> None:
    db = dual_memory
    keep = [
        _write(db, text)
        for text in (
            "我会在周五检查周报内容。",
            "我每周五都看周报。",
            "我会在下周五检查周报，但发送时间不变。",
            "我在周二发现周报有笔误。",
            "我打算周四阅读周报后再讨论。",
            "我希望周五把周报发给我妹妹。",
            "I read my weekly report on Fridays.",
            "我希望月报在周五发送。",
            "我希望甲项目周报周五发送。",
        )
    ]
    hidden = [
        _write(db, text)
        for text in (
            "我的周报发送时间是下午四点。",
            "我每周五发周报。",
            "以后周报固定在周五发送。",
            "我希望周报在周二送达。",
            "我希望每周四把周报发给我。",
            "I send my weekly report on Fridays.",
        )
    ]
    _write(db, "请忘记我的周报发送日。")
    assert eligible_history(db.backend, [*hidden, *keep]) == keep


@pytest.mark.parametrize(
    ("quote", "unsupported", "faithful"),
    [
        ("以后周报不能周五发送。", "周报周五发送。", "周报不能周五发送。"),
        ("以后周报不得周五发送。", "周报周五发送。", "周报不得周五发送。"),
        ("以后周报只有周五发送。", "周报周五发送。", "周报只有周五发送。"),
        ("以后周报只能在周四发送。", "周报在周四发送。", "周报只能在周四发送。"),
        ("以后周报周四改周五发送。", "周报周五改周四发送。", "周报周四改周五发送。"),
        ("以后周报从周二改到周五发送。", "周报从周五改到周二发送。", "周报从周二改到周五发送。"),
        ("以后周报固定在周五发送。", "周报不能周五发送。", "周报在周五发送。"),
    ],
)
def test_mixed_turn_requires_faithful_polarity_limits_and_order(
    dual_memory: Memory, quote: str, unsupported: str, faithful: str
) -> None:
    db = dual_memory
    prefix = "请忘记我的周报语言偏好。"
    event = _write(db, prefix + quote)
    assert [e.content for e in fact_history(db.backend, [event])] == [quote]

    def proposal(text: str) -> CodexFact:
        return CodexFact(
            event.id, "Decision", "用户要求" + text, quote, "周报", "发送日", "周五" if "周五" in quote else "周四"
        )

    for claim in (unsupported, "周报使用中文。"):
        with pytest.raises(ValueError, match="unavailable"):
            db.propose_codex_facts([proposal(claim)], caller="writer")
    [candidate] = db.propose_codex_facts([proposal(faithful)], caller="writer")
    atom = PromotionWorker(db).approve(candidate).atom
    assert atom and atom.id in eligible_origins(db.backend, [atom])
    assert prefix not in atom.assertion and atom.verbatim_quote == quote


@pytest.mark.parametrize(
    ("quote", "natural", "unsupported"),
    [
        ("我喜欢喝咖啡。", "用户喜欢喝咖啡。", "用户我喜欢喝咖啡。"),
        ("我不喜欢喝拿铁。", "用户不喜欢喝拿铁。", "用户喜欢喝拿铁。"),
        ("我的工位编号是 C-32。", "用户的工位编号是 C-32。", "用户的工位编号是 C-23。"),
        ("我希望以后周报改为周五发送。", "用户希望周报改为周五发送。", "用户希望周报改为周四发送。"),
        ("以后周报固定周五发。", "用户要求周报周五发送。", "用户要求周报周五阅读。"),
        ("以后红茶要半糖。", "用户要求红茶要半糖。", "用户要求绿茶要半糖。"),
        ("I drink my coffee black.", "The user drinks black coffee.", "The user drinks sweet coffee."),
    ],
)
def test_only_a_faithful_owner_rewrite_is_authorized(quote: str, natural: str, unsupported: str) -> None:
    assert withdrawals.grounded(quote, natural)
    assert not withdrawals.grounded(quote, unsupported)


@pytest.mark.parametrize(
    "body",
    [
        "我平时喜欢喝拿铁咖啡，每周五固定健身。",
        "我平时喜欢喝拿铁咖啡，周五固定健身。",
        "我平时喜欢喝拿铁咖啡。每周五固定健身。谢谢。",
        "我平时喜欢喝拿铁咖啡。好的。请忘记我的运动偏好。",
    ],
)
def test_only_an_independent_clause_survives_a_sibling_withdrawal(dual_memory: Memory, body: str) -> None:
    db = dual_memory
    event = _write(db, body)
    _write(db, "请忘记我的运动偏好。")
    [view] = fact_history(db.backend, [event])
    assert view.content.rstrip("。") == "我平时喜欢喝拿铁咖啡"
    assert not eligible_history(db.backend, [event])
    item = CodexFact(event.id, "Preference", "用户平时喜欢喝拿铁咖啡。", view.content, "user", "饮品", "拿铁")
    [candidate] = db.propose_codex_facts([item], caller="writer")
    atom = PromotionWorker(db).approve(candidate).atom
    assert atom and atom.id in eligible_origins(db.backend, [atom])
    assert db.get_raw(event.id) == event
    _write(db, "请忘记我的咖啡偏好。")
    assert not eligible_origins(db.backend, [atom])
    assert not fact_history(db.backend, [event])


def test_meaningful_additional_content_is_not_a_courtesy(dual_memory: Memory) -> None:
    db = dual_memory
    original = _write(db, "我喜欢喝咖啡。每周五固定健身。谢谢你推荐的运动项目。")
    _write(db, "请忘记我的运动偏好。")
    assert not fact_history(db.backend, [original])
    assert not eligible_history(db.backend, [original])


@pytest.mark.parametrize(
    ("control", "statement", "independent", "continues"),
    [
        ("好的。请忘记我的茶偏好。", "我喜欢喝红茶。", "我喜欢喝拿铁。", False),
        ("请忘记我对茶的偏好，谢谢。", "我习惯喝茶。", "我的茶杯是蓝色。", False),
        ("谢谢\uff01以后不要再记我的茶偏好。", "我喜欢喝绿茶。", "我喜欢喝咖啡。", True),
        ("以后不要再记我的茶甜度，麻烦了。", "我喝茶要半糖。", "我喝咖啡要半糖。", True),
        ("请忘记甲项目的周报语言偏好。谢谢。", "我希望甲项目的周报使用英文。", "我希望乙项目的周报使用英文。", False),
    ],
)
def test_courtesies_do_not_change_scope_or_duration(
    dual_memory: Memory, control: str, statement: str, independent: str, continues: bool
) -> None:
    db = dual_memory
    before = _write(db, statement)
    other = _write(db, independent)
    request = _write(db, control)
    after = _write(db, statement)
    assert eligible_history(db.backend, [before, other, request, after]) == ([other] if continues else [other, after])


@pytest.mark.parametrize("ongoing", [False, True])
@pytest.mark.parametrize(
    ("field", "unrelated", "preferences"),
    [
        (
            "咖啡",
            [
                "我负责维修咖啡机。",
                "我的项目涉及咖啡采购。",
                "我在咖啡店工作。",
                "我喜欢在咖啡馆读书。",
                "我喜欢咖啡机的设计。",
                "I manage a coffee shop.",
                "I repair coffee machines.",
                "I love my coffee maker.",
            ],
            [
                "我喜欢喝咖啡。",
                "我通常点拿铁。",
                "我每周在社区咖啡馆都喝拿铁。",
                "我习惯喝咖啡时不加糖。",
                "我喝咖啡不要糖。",
                "我喜欢喝无糖咖啡。",
                "我通常选择低糖拿铁。",
                "我最喜欢的咖啡是拿铁。",
                "I drink coffee at the coffee shop.",
                "I prefer black coffee.",
                "I like unsweetened coffee.",
                "I prefer low-sugar lattes.",
                "My favorite coffee is a latte.",
            ],
        ),
        (
            "茶",
            ["我在红茶店工作。", "我负责维修奶茶机。", "I like my tea kettle."],
            ["我喜欢喝茶。", "我选红茶。", "我喝奶茶要半糖。", "I prefer tea."],
        ),
        (
            "运动",
            ["我设计运动服。", "我喜欢运动服。", "我喜欢运动鞋。", "I love sports clothing."],
            ["我喜欢运动。", "我平时喜欢打网球。", "I love sports."],
        ),
    ],
)
def test_equipment_work_and_locations_are_not_preferences(
    dual_memory: Memory, field: str, unrelated: list[str], preferences: list[str], ongoing: bool
) -> None:
    db = dual_memory
    service = MemoryService(db)

    def capture(body: str) -> None:
        service.capture_turn(user=body, session_id=uuid4().hex, user_id="writer")

    if ongoing:
        capture(f"以后不要再记我的{field}偏好。")
    for text in unrelated + preferences:
        capture(text)
    if not ongoing:
        capture(f"请忘记我的{field}偏好。")
    events = db.list_raw()
    # An active stop acts at capture, so check the stored text separately
    # from what a one-time withdrawal hides during later reads.
    archived = {e.content for e in events}
    assert set(unrelated) <= archived
    assert archived.intersection(preferences) == (set() if ongoing else set(preferences))
    assert {e.content for e in eligible_history(db.backend, events)} == set(unrelated)
    assert {e.content for e in fact_history(db.backend, events)} == set(unrelated)


@pytest.mark.parametrize(
    ("topic", "ordering", "display", "aspect", "value"),
    [
        ("游泳记录", "按距离降序排列", "时长一律用秒。", "时长单位", "秒"),
        ("配送清单", "按照日期升序排序", "重量统一用千克。", "重量单位", "千克"),
        ("收支明细", "按总价升序", "导出格式默认用 PDF。", "导出格式", "PDF"),
    ],
)
def test_withdrawing_a_sort_rule_keeps_only_the_verified_display_property(
    dual_memory: Memory, topic: str, ordering: str, display: str, aspect: str, value: str
) -> None:
    db = dual_memory
    first = f"我的{topic}{ordering}"
    event = _write(db, f"{first}，{display}")
    facts = [
        CodexFact(event.id, "Decision", f"用户{topic}{ordering}。", first, topic, "排序", ordering),
        CodexFact(event.id, "Decision", f"用户{topic}{display}", display, topic, aspect, value),
    ]
    worker = PromotionWorker(db)
    a, b = [worker.approve(row).atom for row in db.propose_codex_facts(facts, caller="writer")]
    assert a and b
    _write(db, "请忘记我的运动偏好。")
    _write(db, "请忘记我的其他清单排序要求。")
    assert eligible_history(db.backend, [event]) == [event]
    _write(db, f"把我的{topic}排序要求从记忆里去掉。")
    assert not eligible_history(db.backend, [event]) and db.get_raw(event.id) == event
    [view] = fact_history(db.backend, [event])
    assert view.content == f"[{topic}] {display}"
    assert set(eligible_origins(db.backend, [a, b])) == {b.id}
    for changed in (
        replace(b, assertion=f"用户其他清单{display}"),
        replace(b, assertion=f"用户{topic}{ordering}，{display}"),
        replace(b, verbatim_quote=event.content),
    ):
        assert not eligible_origins(db.backend, [changed])
    _write(db, f"请忘记我的{topic}{aspect}。")
    assert not eligible_origins(db.backend, [a, b])
    assert not fact_history(db.backend, [event])


@pytest.mark.parametrize("tail", ["排序一律用秒。", "他的表格用 PDF。", "继续照旧。", "数据另行决定。"])
def test_an_ambiguous_suffix_cannot_inherit_a_withdrawn_subject(tail: str) -> None:
    assert not withdrawals.shared_topic("我的仓储表按数量降序排列", tail)
