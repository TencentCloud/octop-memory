"""Route, sampling, retry and context safety for the extraction policy."""

import pytest

from octop_memory.ports.llm import ExtractionBudget, InputLimitError, MockLLMClient


def test_history_is_bounded_and_scoped_to_client_route_stage_and_size() -> None:
    client = MockLLMClient()
    plan = ExtractionBudget(client, "candidate", 5, None, retry=True)
    assert plan.plan("A/model") == 2048
    for n in (200, 300, 400, 2400):
        plan.success(n)
    assert ExtractionBudget(client, "candidate", 100, None, retry=True).plan("A/model") == 3000
    assert plan.plan("B/model") == 2048
    assert ExtractionBudget(client, "episode", 5, None, retry=True).plan("A/model") == 2048
    assert ExtractionBudget(MockLLMClient(), "candidate", 5, None, retry=True).plan("A/model") == 2048
    assert ExtractionBudget(client, "candidate", 12000, None, retry=True).plan("A/model") > 3000
    for _ in range(40):
        plan.success(150)
    assert plan.plan("B/model") == 1024


def test_limited_by_context_and_model_and_one_growth() -> None:
    budget = ExtractionBudget(MockLLMClient(), "candidate", 2, None, retry=True)
    assert budget.plan("m", context=4096, prompt_tokens=1500, max_output=5000) == 2048
    assert budget.truncated() == 2596
    assert budget.truncated() is None
    assert budget.plan("m", max_output=128) == 128
    with pytest.raises(InputLimitError):
        budget.plan("m", context=2000, prompt_tokens=2000)
    with pytest.raises(InputLimitError):
        budget.plan("m", context=2000, prompt_tokens=1999)
    with pytest.raises(InputLimitError):
        budget.plan("m", max_input=100, prompt_tokens=101)


def test_fixed_budget_does_not_train_or_grow() -> None:
    client = MockLLMClient()
    fixed = ExtractionBudget(client, "episode", 100, 2048, retry=True)
    assert fixed.plan("m", max_output=1200) == 1200
    assert fixed.truncated() is None
    assert ExtractionBudget(client, "episode", 100, None, retry=True).plan("m") == 2048
