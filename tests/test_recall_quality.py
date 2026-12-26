"""Deterministic controls for the shared, bounded prompt recall path."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from threading import Event
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from octop_memory.domain.retention import withdrawal_target
from octop_memory.pipeline.recall.budget import make_budget_state
from octop_memory.pipeline.recall.diversify import select_for_prompt
from octop_memory.pipeline.recall.parser import focused_topic, mentioned_month, parse_query, topic_terms
from octop_memory.pipeline.recall.relevance import apply_relevance, expanded_terms
from octop_memory.pipeline.recall.rerank import RankedSnippet, RerankCandidate, refine_atoms, score_candidate
from octop_memory.pipeline.recall.scope import PromptScope, identifiers
from octop_memory.pipeline.recall.suppress import near_duplicate
from octop_memory.pipeline.recall.timeout import Stopwatch
from octop_memory.types import AtomCard

NOW = datetime(2025, 3, 10, 7, 15, tzinfo=timezone(timedelta(hours=8)))


@pytest.mark.parametrize(
    "text, start, end",
    [
        ("yesterday", "03-08T16:00", "03-09T16:00"),
        ("前天的会议", "03-07T16:00", "03-08T16:00"),
        ("上周末", "03-07T16:00", "03-09T16:00"),
        ("last weekend", "03-07T16:00", "03-09T16:00"),
        ("last week", "03-02T16:00", "03-09T16:00"),
        ("this week", "03-09T16:00", "03-10T16:00"),
        ("上个月", "01-31T16:00", "02-28T16:00"),
        ("this month", "02-28T16:00", "03-10T16:00"),
        ("在2025-02-10的发布", "02-09T16:00", "02-10T16:00"),
        ("在2025年2月10日的发布", "02-09T16:00", "02-10T16:00"),
    ],
)
def test_local_calendar(text: str, start: str, end: str) -> None:
    window = parse_query(text, now=NOW).time_window
    assert window is not None
    assert window.start == datetime.fromisoformat(f"2025-{start}+00:00")
    assert window.end == datetime.fromisoformat(f"2025-{end}+00:00")


def test_local_day_spans_dst_and_does_not_reinterpret_named_history() -> None:
    ny = ZoneInfo("America/New_York")
    window = parse_query("yesterday", now=datetime(2025, 3, 10, 12, tzinfo=ny)).time_window
    assert window and window.start and window.end
    assert window.end - window.start == timedelta(hours=23)
    assert parse_query("上次的发布计划", now=NOW).time_window is None
    assert parse_query("上次", now=NOW).time_window is not None
    assert parse_query("2025-02-29", now=NOW).time_window is None
    assert parse_query("9999-12-31", now=NOW).time_window is None
    before = parse_query("before today", now=NOW).time_window
    assert before and before.start is None and before.end == datetime(2025, 3, 9, 16, tzinfo=UTC)


@pytest.mark.parametrize("weekday", range(7))
def test_explicit_rolling_days_are_distinct_from_last_calendar_week(weekday: int) -> None:
    monday = datetime(2026, 1, 5, tzinfo=UTC)
    asked = monday + timedelta(days=weekday, hours=12)
    for phrase in ("last week", "上周"):
        calendar = parse_query(phrase, now=asked).time_window
        assert calendar and calendar.start == datetime(2025, 12, 29, tzinfo=UTC) and calendar.end == monday
    for phrase in ("past seven days", "the last 7 days", "过去7天", "最近七天"):
        rolling = parse_query(phrase, now=asked).time_window
        assert (
            rolling and rolling.start == asked - timedelta(days=7) and rolling.end == asked + timedelta(microseconds=1)
        )
        assert topic_terms(parse_query(phrase, now=asked)) == ()
    assert parse_query("过去0天", now=asked).time_window is None
    assert parse_query("during the past 7 days", now=asked).time_window is not None


def test_interface_context_is_not_the_search_subject() -> None:
    from octop_memory.domain.alias import normalize_alias

    for header, question in [
        ("I am using our discussion forum website. ", "How do I disable alerts?"),
        ("I am working in the support portal. ", "Which tools did we use?"),
        ("我正在使用企业工作平台。", "工单号是多少？"),
    ]:
        full = header + question
        assert focused_topic(full, normalize_alias(full)) == normalize_alias(question)
        assert focused_topic(header, normalize_alias(header)) == normalize_alias(header)
    q = "I was shopping yesterday. What did I buy?"
    assert focused_topic(q, normalize_alias(q)) == normalize_alias(q)


@pytest.mark.parametrize(
    "base",
    ["watch", "switch", "crash", "process", "focus", "prefix", "buzz"],
)
def test_sibilant_forms_match_in_both_directions(base: str) -> None:
    forms = expanded_terms((base,))
    assert base + "es" in forms
    assert base + "s" not in forms
    assert base in expanded_terms((base + "es",))


def test_terms_are_bounded_preserve_identifiers_and_exclude_glue() -> None:
    assert topic_terms(parse_query("What is the budget for it?")) == ("budget",)
    assert topic_terms(parse_query("What did they like?")) == ("like",)
    terms = expanded_terms(("buy", "books", "INV-302", "r2d2", "running"))
    assert {"bought", "buy books", "book", "INV-302", "r2d2", "run"} <= set(terms)
    assert not {"r2d2s", "INV-302s"} & set(terms)
    many = tuple(f"code{i}" for i in range(120))
    assert expanded_terms(many) == many[:96]
    assert identifiers("工单 INC-52") != identifiers("工单 INC-520")
    assert identifiers("PR #33") == identifiers("issue 33") != identifiers("port 33")
    assert identifiers("端口是 8088") == identifiers("port 8088") == {"port:8088"}
    assert identifiers("保留 30 天，日期 2025-03-12") == set()


def _hit(key: str, text: str, score: float, entity: str = "owner") -> RankedSnippet:
    return RankedSnippet(RerankCandidate(key, "atom", text, NOW, entity_id=entity), score)


def test_a_single_month_is_a_local_ranking_hint_only() -> None:
    window = mentioned_month("in March 2025", NOW)
    assert window and window.start == datetime(2025, 2, 28, 16, tzinfo=UTC)
    assert window.end == datetime(2025, 3, 31, 16, tzinfo=UTC)
    assert mentioned_month("在2025年3月的会议", NOW) == window
    for query in ["before March 2025", "after Mar. 2025", "2025年3月以来", "March 2025 or April 2025"]:
        assert mentioned_month(query, NOW) is None
    timely, late, old = [_hit(k, "project", 0).candidate for k in ("timely", "late", "old")]
    timely.occurred_at = window.start
    late.occurred_at = window.end
    old.occurred_at = window.start - timedelta(seconds=1)
    for candidate in (timely, late, old):
        candidate.lexical_rank = 0
    apply_relevance([timely, late, old], ("project",), "project in March 2025", now=NOW)
    assert timely.retrieval_score == pytest.approx(1)
    assert late.retrieval_score == pytest.approx(0.85)
    assert old.retrieval_score == pytest.approx(0.7)


def test_rank_agreement_is_not_a_second_candidate() -> None:
    both = _hit("both", "agreement", 0.1).candidate
    lex = _hit("lex", "lexical", 0.1).candidate
    vec = _hit("vec", "semantic", 0.1).candidate
    both.lexical_rank, both.vector_rank = 1, 1
    lex.lexical_rank = 0
    vec.rank_index = 40
    vec.vector_rank = 0
    apply_relevance([lex, vec, both], ("subject",), "subject")
    assert score_candidate(both, now=NOW).score > score_candidate(lex, now=NOW).score
    assert score_candidate(vec, now=NOW).factors["bm25"] == pytest.approx(0.45)
    apply_relevance([lex, both], ("subject",), "subject")
    assert all(0 <= score_candidate(hit, now=NOW).score <= 1 for hit in (lex, both))
    apply_relevance([lex], ("subject",), "subject")
    assert lex.retrieval_score == 1


def test_quota_only_charged_after_budget_and_duplicate_checks() -> None:
    series = [
        _hit("huge", "abc " * 300, 1),
        _hit("one", "project release schedule", 0.9),
        _hit("duplicate", "project release schedule", 0.8),
        _hit("two", "approval owner", 0.7),
        _hit("three", "release checklist", 0.6),
    ]
    selected = select_for_prompt(
        series, cap=2, limit=5, threshold=0.85, budget=make_budget_state(total_tokens=100), origins={}
    )
    assert [s.candidate.source_id for s in selected] == ["one", "two"]
    assert not near_duplicate("主服务版本号为1.2.30", "主服务版本号为1.2.03", 0.85)
    assert not near_duplicate("部门预算最终确认报销", "部门预算最终确认不报销", 0.85)


def test_complementary_sessions_cannot_outrank_strong_evidence_or_break_cap() -> None:
    series = [
        _hit("one", "first appointment", 1.0),
        _hit("two", "opening hours", 0.92),
        _hit("three", "second visit", 0.88),
        _hit("weak", "nearby pharmacy", 0.1),
    ]
    selected = select_for_prompt(
        series,
        cap=3,
        limit=5,
        threshold=0.85,
        budget=make_budget_state(total_tokens=1500),
        origins={"one": "a", "two": "a", "three": "b", "weak": "c"},
    )
    assert [s.candidate.source_id for s in selected] == ["one", "three", "two"]


def test_independent_messages_break_close_ties_after_budget_check() -> None:
    series = []
    for key, text, score, refs in [
        ("huge", "abc " * 300, 1.0, ["b"]),
        ("first", "Flight to Oslo", 0.9, ["a"]),
        ("related", "Took a direct flight", 0.8, ["a", "x"]),
        ("another", "Train to Bergen", 0.75, ["b"]),
        ("weak", "Rental vehicle", 0.2, ["c"]),
    ]:
        hit = _hit(key, text, score)
        hit.candidate.raw_payload = AtomCard(key, "owner", key, refs, text, text, refs[0], [], NOW, "high", "low", NOW)
        series.append(hit)
    for diversify, second in [(False, "related"), (True, "another")]:
        result = select_for_prompt(
            series,
            cap=3,
            limit=5,
            threshold=0.85,
            budget=make_budget_state(total_tokens=100),
            origins={},
            prefer_independent=diversify,
        )
        assert [s.candidate.source_id for s in result][:2] == ["first", second]
        assert {s.candidate.source_id for s in result} == {"first", "another", "related"}


@pytest.mark.parametrize("visible", [True, False])
def test_repeated_session_can_add_a_visible_part_of_the_question(visible: bool) -> None:
    ranked = [
        _hit("first", "Flight cost", 1.0),
        _hit("next", "Hotel bill" if visible else "Another flight", 0.9),
        _hit("other", "Taxi booking", 0.66),
    ]
    for i, hit in enumerate(ranked):
        c = hit.candidate
        c.vector_rank = i
        c.raw_payload = AtomCard(
            c.source_id,
            "owner",
            c.source_id,
            [c.source_id],
            c.text,
            "hotel",
            c.source_id,
            ["hotel"],
            NOW,
            "high",
            "low",
            NOW,
        )
    apply_relevance([s.candidate for s in ranked], ("flight", "hotel"), "Total for flight and hotel", now=NOW)
    assert ranked[0].candidate.visible_terms == {0}
    result = select_for_prompt(
        ranked,
        cap=3,
        limit=2,
        threshold=0.85,
        budget=make_budget_state(total_tokens=100),
        origins={"first": "a", "next": "a", "other": "b"},
        prefer_independent=True,
    )
    assert result[-1].candidate.source_id == ("next" if visible else "other")


@pytest.mark.parametrize(
    "case",
    ["first", "second", "third", "lexical", "vector", "unscored", "unresolved", "other", "shared", "aggregate"],
)
def test_only_top_reranked_agreement_can_link_an_independent_message(case: str) -> None:
    seed = _hit("trip", "A train journey", 0.85)
    seed.candidate.origin_session = "travel"
    seed.candidate.lexical_rank = None if case == "vector" else 0
    seed.candidate.vector_rank = None if case == "lexical" else 0
    if case != "unscored":
        seed.factors["rerank"] = 0.8
    companion = _hit("city", "Destination Oslo", 0.65, "guest" if case == "other" else "owner")
    companion.candidate.origin_session = "travel"
    for hit, ref in [(seed, "a"), (companion, "a" if case == "shared" else "b")]:
        c = hit.candidate
        c.raw_payload = AtomCard(
            c.source_id, c.entity_id or "", "trip", [ref], c.text, c.text, ref, [], NOW, "high", "low", NOW
        )
    before = [_hit("hotel", "Where to stay", 1), _hit("food", "Breakfast", 0.95)]
    front = before[: {"second": 1, "third": 2}.get(case, 0)]
    selected = select_for_prompt(
        [*front, seed, _hit("date", "Departure time", 0.7), companion],
        cap=5,
        limit=len(front) + 2,
        threshold=0.85,
        budget=make_budget_state(total_tokens=1000),
        origins={"trip": "travel", "city": "travel"} if case == "aggregate" else {},
        prefer_independent=True,
        named_owners=() if case == "unresolved" else ("owner",),
    )
    assert selected[-1].candidate.source_id == ("city" if case in {"first", "second"} else "date")


@pytest.mark.parametrize(
    ("hybrid", "owners", "last"),
    [(True, ("A", "B"), "b"), (False, ("A", "B"), "a5"), (True, ("A",), "a5"), (True, ("A", "C"), "a5")],
)
def test_a_wide_cap_can_preserve_a_second_explicit_owner(hybrid: bool, owners: tuple[str, ...], last: str) -> None:
    ranked = [
        _hit("a1", "driver assignment", 1.0, "A"),
        _hit("a2", "booking form", 0.96, "A"),
        _hit("a3", "passenger name", 0.88, "A"),
        _hit("a4", "final destination", 0.84, "A"),
        _hit("duplicate", "booking form", 0.83, "unasked"),
        _hit("a5", "arrival time", 0.81, "A"),
        _hit("other", "departure gate", 0.80, "unasked"),
        _hit("huge", "description " * 300, 0.79, "C"),
        _hit("b", "travel companion", 0.76, "B"),
    ]
    result = select_for_prompt(
        ranked,
        cap=5,
        limit=5,
        threshold=0.85,
        budget=make_budget_state(total_tokens=100),
        origins={},
        prefer_independent=hybrid,
        named_owners=owners,
    )
    assert [s.candidate.source_id for s in result] == ["a1", "a2", "a3", "a4", last]


def test_second_owner_does_not_displace_a_visible_third_party() -> None:
    ranked = [
        _hit("a1", "driver assignment", 1.0, "A"),
        _hit("other", "departure gate", 0.90, "unasked"),
        _hit("a2", "arrival time", 0.81, "A"),
        _hit("b", "travel companion", 0.76, "B"),
    ]
    result = select_for_prompt(
        ranked,
        cap=2,
        limit=2,
        threshold=0.85,
        budget=make_budget_state(total_tokens=100),
        origins={},
        prefer_independent=True,
        named_owners=("A", "B"),
    )
    assert [s.candidate.source_id for s in result] == ["a1", "other"]


def test_mixed_search_charges_atom_and_raw_to_one_allowance() -> None:
    atom = _hit("one", "a" * 40, 1.0)
    raw = RankedSnippet(RerankCandidate("two", "raw", "b" * 60, NOW), 0.9)
    small = RankedSnippet(RerankCandidate("three", "raw", "c" * 12, NOW), 0.8)
    budget = make_budget_state(total_tokens=24)
    selected = select_for_prompt([atom, raw, small], cap=3, limit=3, threshold=0.85, budget=budget, origins={})
    assert [s.candidate.source_id for s in selected] == ["one", "three"]
    assert budget.total_used == 13


def test_optional_local_ranking_is_bounded_and_shift_invariant() -> None:
    items = [_hit(str(i), f"assertion {i}", 1 - i / 50) for i in range(15)]
    model = Mock()
    model.score.return_value = [0.0] * 9 + [10.0]
    result = refine_atoms(items, "query", model, Stopwatch())
    model.score.assert_called_once_with("query", tuple(hit.candidate.text for hit in items[:10]))
    assert result[0].candidate.source_id == "9"
    assert all("rerank" not in s.factors for s in result[10:])
    model.score.return_value = [-50.0] * 9 + [-40.0]
    assert refine_atoms(items, "query", model, Stopwatch()) == result
    assert items[0].score == 1 and items[0].factors == {}


@pytest.mark.parametrize("scores", [None, [], [1.0], [1.0, float("nan")], ["bad", 0], RuntimeError("bad graph")])
def test_optional_local_ranking_fails_as_one_batch(scores: object) -> None:
    items = [_hit("a", "one", 1), _hit("b", "two", 0.9)]
    model = Mock()
    if isinstance(scores, RuntimeError):
        model.score.side_effect = scores
    else:
        model.score.return_value = scores
    watch = Stopwatch()
    assert refine_atoms(items, "query", model, watch) is items
    assert "rerank_failed" in watch.splits


def test_late_ranking_cannot_mutate_fallback_results() -> None:
    release, completed = Event(), Event()
    items = [_hit("a", "one", 1), _hit("b", "two", 0.9)]

    def blocked(query: str, texts: tuple[str, ...]) -> list[float]:
        assert query == "query" and texts == ("one", "two")
        release.wait(timeout=3)
        completed.set()
        return [-10.0, 10.0]

    model = Mock()
    model.score.side_effect = blocked
    try:
        watch = Stopwatch(total_budget_ms=50)
        assert refine_atoms(items, "query", model, watch) is items
        assert watch.incomplete and "rerank_timeout" in watch.splits and not completed.is_set()
    finally:
        release.set()
    assert completed.wait(timeout=2)
    assert items[0].candidate.source_id == "a" and not items[0].factors


@pytest.mark.parametrize(
    "text",
    [
        "Don't forget to buy milk",
        "Please forget to email her",
        "I forgot my glasses.",
        'She said "please forget my number".',
        "Explain the phrase forget that",
        "别忘了周一提交周报",
        "我忘记密码了",
        "忘记密码了怎么找回？",
        "忘记密码怎么办",
        "Forget-me-not is a flower.",
        "请提醒我别忘记交材料",
    ],
)
def test_ordinary_speech_is_not_a_withdrawal(text: str) -> None:
    assert withdrawal_target(text) is None


@pytest.mark.parametrize(
    "text",
    [
        "Please forget that I wear glasses.",
        "Could you please forget about the old address?",
        "Remove my old number from your memory.",
        "请忘掉我的旧电话号码",
        "不要再记住我的旧地址",
    ],
)
def test_user_controls_are_not_ordinary_facts(text: str) -> None:
    assert withdrawal_target(text)


@pytest.mark.parametrize(
    "query,evidence,permitted",
    [
        ("Who handles alerts for project BlueSky?", "The RedOak on-call group handles alerts.", False),
        ("Who handles alerts for project BlueSky?", "The BlueSkyEast on-call group handles alerts.", False),
        ("Who handles alerts for project BlueSky?", "BlueSky uses an on-call group for alerts.", True),
        ("这个项目何时上线？", "下周一上线", True),
        ("上次说的那个项目，发版了么？", "下周一上线", True),
        ("白鹭项目的发版节奏？", "黄鹂项目每周发版", False),
        ("production deployment plan", "A staggered pre-production deployment.", False),
        ("staging deployment plan", "A staggered pre-production deployment.", True),
        ("测试环境的备份", "生产环境每日备份", False),
        ("生产环境和测试环境比较", "每天对测试环境做一次备份", True),
        ("How does Archway handle support requests?", "Pinnacle has a support desk.", False),
        ("How does Archway handle support requests?", "Archway has a support desk.", True),
        ("Do we ship orders in March?", "We will resume shipping orders this spring.", True),
        ("WindRoad checklist", "Cypress checklist ready.", True),
        ("SkyLine 的验收安排？", "另一个项目三月验收。", False),
        ("月桂的日志保留时间？", "老榆的日志保留十天。", False),
        ("线上环境的日志保留多久？", "日志保留两周。", True),
        ("项目的预算是多少？", "这个项目上线时间是明年。", False),
        ("项目的预算是多少？", "核准经费 30 万元。", True),
        ("How long does Dart retain logs?", "Web server logs are archived for 10 days.", False),
        ("How long are logs retained in October?", "Logs are kept for two weeks.", True),
        ("How high is the loading dock at Canyon?", "The dock entrance is 3m high.", False),
        ("How high is the loading dock at Canyon?", "The Canyon entrance is 3m high.", True),
        ("What is the address for shipments?", "We ship every two weeks.", False),
        ("What is the address for shipments?", "Send to 50 North River Rd.", True),
        ("How do we address overdue invoices?", "Overdue invoices require review.", True),
        ("What is the address of the API?", "Use https://example.org/v2", True),
        ("What is the address of the backup site?", "The backup drive is encrypted.", False),
        ("发票寄送地址是什么？", "填写发票时注明抬头。", False),
        ("发票寄送地址是什么？", "请寄到惠和街 15 号。", True),
        ("邮箱地址是多少？", "team@example.info", True),
        ("要变更邮寄地址需要走什么流程？", "通过工单提交变更申请即可。", True),
        ("How tall is the door?", "The door is on the right.", False),
        ("How tall is the door?", "The opening is 8 feet tall.", True),
        ("Who can sign off on reports?", "We publish new reports weekly.", False),
        ("Who can sign off on reports?", "Maya can approve all reports.", True),
        ("I am using our forum website. Who edits the title?", "Change the shopping cart title.", False),
        ("I am using our forum website. How do I discuss my order?", "Check the last order.", True),
        ("I am using our forum website. Who edits the title?", "Edit the forum title about shopping.", True),
        ("I am using the shopping website. Where are settings?", "Change the community settings.", False),
        ("我在用公司的社区平台。怎样置顶？", "购物车管理页可以置顶商品。", False),
        ("贵司的文档有更新吗？", "昨天更新了操作手册", True),
    ],
)
def test_prompt_scope(query: str, evidence: str, permitted: bool) -> None:
    assert PromptScope.parse(query, query.casefold()).permits(evidence) is permitted


def test_alias_does_not_have_to_occur_in_the_displayed_fact() -> None:
    assert PromptScope.parse("What changed in BlueSky?", "what changed in        ?").permits("The shipping rate rose.")


def test_sql_stage_does_not_wait_for_worker_shutdown_on_timeout() -> None:
    from threading import Event
    from time import monotonic

    from octop_memory.pipeline.recall.timeout import TimeoutExceededError, with_deadline

    release = Event()
    start = monotonic()
    try:
        with pytest.raises(TimeoutExceededError):
            with_deadline(lambda: release.wait(2), stage="atom", budget_ms=15)
        assert monotonic() - start < 0.5
        assert with_deadline(lambda: 42, stage="atom", budget_ms=250) == 42
    finally:
        release.set()


def test_timing_report_is_per_call_and_does_not_change_prompt(tmp_path, monkeypatch):
    from octop_memory import Memory, MemoryService
    from octop_memory.pipeline.recall import multi_source
    from octop_memory.pipeline.recall.timeout import TimeoutExceededError

    memory = Memory("timing", "sqlite", {"db_path": str(tmp_path / "timing.db")})
    try:
        service = MemoryService(memory)
        service.save("Office is open on Thursdays.", topic="Business")
        first = service.recall("Thursdays")
        assert first.snippets
        timing = {"stale": -1.0}
        assert service.recall("Thursdays", stage_timings_ms=timing) == first
        assert "stale" not in timing and timing["atom"] >= 0

        def timeout(fn, *, stage, budget_ms):
            raise TimeoutExceededError(stage, budget_ms)

        monkeypatch.setattr(multi_source, "with_deadline", timeout)
        assert not service.recall("Thursdays", stage_timings_ms=timing).snippets
        assert set(timing) == {"atom_timeout"}
        service.recall("", stage_timings_ms=timing)
        assert timing == {}
    finally:
        memory.close()


@pytest.mark.parametrize(
    "query,product,permitted",
    [
        ("I am using our Alpine portal. Where is Cache?", "Alpine", True),
        ("I am using our Alpine portal. Where is Cache?", "AlpineBay", False),
        ("我在用Alpine系统。缓存开关呢？", "Alpine", True),
        ("我在用Alpine系统。缓存开关呢？", "AlpineBay", False),
    ],
)
def test_structured_observation_has_name_boundaries(query: str, product: str, permitted: bool) -> None:
    from octop_memory.pipeline.recall.observations import ScreenQuery, is_observation

    raw = f"RootWebArea '{product}'\n[5] link 'Cache 缓存开关'"
    assert is_observation(raw)
    assert not is_observation("The RootWebArea selector works.")
    assert not is_observation("RootWebArea is a browser term.\nI heard about it at work.")
    plan = ScreenQuery.parse(query)
    assert plan is not None
    assert plan.permits(raw) is permitted


def test_lookup_separates_output_instructions_from_a_past_suggestion() -> None:
    from octop_memory.pipeline.recall.evidence import _screen_query

    context = "I am using our Cascade website. "
    assert _screen_query(context + "Which page shows my subscriptions? Use a list in your answer.")
    assert _screen_query(context + "What did you recommend about subscriptions?") is None
    assert _screen_query(context + "What was your response to my request about subscriptions?") is None
    assert _screen_query("What was on our Cascade website?") is None


def test_raw_projection_keeps_line_content_but_excludes_image_markup() -> None:
    from octop_memory.domain.raw_search import raw_search_text

    body = "RootWebArea 'Draft'\n[1] link 'Preview'\n" + "\t[2] heading 'Form'\n" * 100
    assert raw_search_text(f"  {body}  ") == body.strip()
    assert raw_search_text(f"  {body}\n[image]\nUser sent an image.") == body.strip()
    assert raw_search_text(body + '{"type": "image", "url": "untouched"}') == body.strip()
    assert raw_search_text("  [image]  ") == ""
    assert raw_search_text('A\n{"type":"link","url":"sample"}\nB') == 'A\n{"type":"link","url":"sample"}\nB'


@pytest.mark.parametrize("case", ["both", "lexical", "vector", "outside", "other", "disabled", "shared"])
def test_named_aggregate_keeps_close_dual_ranked_facts(case: str) -> None:
    first = _hit("first", "Sold the previous camper", 0.95)
    detail = _hit("detail", "Bought a new camper", 0.75)
    detail.candidate.lexical_rank = None if case == "vector" else 1
    detail.candidate.vector_rank = None if case == "lexical" else 3 if case == "outside" else 1
    for hit, ref in [(first, "a"), (detail, "a" if case == "shared" else "b")]:
        c = hit.candidate
        c.origin_session = "travel"
        c.raw_payload = AtomCard(c.source_id, "owner", "trip", [ref], c.text, c.text, ref, [], NOW, "high", "low", NOW)
    result = select_for_prompt(
        [first, _hit("second", "Road trip", 0.9), detail, _hit("other", "Campsite booking", 0.61)],
        cap=3,
        limit=3,
        threshold=0.85,
        budget=make_budget_state(total_tokens=100),
        origins={"first": "travel", "detail": "travel", "other": "booking"},
        prefer_independent=case != "disabled",
        named_owners=("guest",) if case == "other" else ("owner",),
    )
    assert [h.candidate.source_id for h in result] == ["first", "second", "detail" if case == "both" else "other"]


@pytest.mark.parametrize("case", ["title", "phrase", "partial", "same", "other", "shared", "lexical", "disabled"])
def test_cross_session_title_needs_independent_visible_support(case: str) -> None:
    phrase = "Computer Science" if case in {"phrase", "partial"} else "《远航》"
    first = _hit("first", f"Finished {phrase} today", 0.90)
    first.candidate.lexical_rank = 1
    first.candidate.vector_rank = None if case == "lexical" else 0
    start = "Started Computer Music" if case == "partial" else f"Started {phrase} this spring"
    detail = _hit("detail", start, 0.54, "guest" if case == "other" else "owner")
    for hit, ref in [(first, "a"), (detail, "a" if case == "shared" else "b")]:
        c = hit.candidate
        c.origin_session = "same" if case == "same" else c.source_id
        c.raw_payload = AtomCard(
            c.source_id, c.entity_id or "", "read", [ref], c.text, c.text, ref, [], NOW, "high", "low", NOW
        )
    result = select_for_prompt(
        [first, _hit("second", "Library loan", 0.68), _hit("other", "Finished a short essay", 0.65), detail],
        cap=3,
        limit=3,
        threshold=0.85,
        budget=make_budget_state(total_tokens=100),
        origins={},
        prefer_independent=case != "disabled",
    )
    expected = "detail" if case in {"title", "phrase"} else "other"
    assert [h.candidate.source_id for h in result] == ["first", "second", expected]


@pytest.mark.parametrize("case", ["new", "same", "no_vote", "low", "one_session", "no_rerank"])
def test_only_corroborate_an_independent_high_ranked_detail_after_two_results(case: str) -> None:
    seed = _hit("seed", "Ordered a tent", 0.94)
    detail = _hit("detail", "Collected stakes on Saturday", 0.68)
    for hit, ref in [(seed, "a"), (detail, "a" if case == "same" else "b")]:
        c = hit.candidate
        c.origin_session = "trip"
        c.raw_payload = AtomCard(c.source_id, "owner", "trip", [ref], c.text, c.text, ref, [], NOW, "high", "low", NOW)
    detail.candidate.lexical_rank = 0
    detail.candidate.vector_rank = 3 if case == "low" else 1
    if case != "no_rerank":
        detail.factors["rerank"] = 0.2
    result = select_for_prompt(
        [seed, _hit("second", "Reading the forecast", 0.75), _hit("other", "Book a train", 0.71), detail],
        cap=3,
        limit=3,
        threshold=0.85,
        budget=make_budget_state(total_tokens=100),
        origins={"detail": "trip"} if case == "one_session" else {},
        prior_ids=frozenset() if case == "no_vote" else frozenset({"detail"}),
        prefer_independent=True,
    )
    expected = "detail" if case == "new" else "other"
    assert [h.candidate.source_id for h in result] == ["seed", "second", expected]
