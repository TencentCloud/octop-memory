"""Reasoning preferences travel with the task and never leak across requests."""

import pytest

from octop_memory.ports.llm import ExtractionBudget, LLMClientError, LLMOutputLimitError
from octop_memory.ports.llm.reasoning import configure_reasoning, policy_for, request_options


class Client:
    supports_memory_reasoning = True
    model = "hy4"
    last_usage: dict[str, int] | None = None

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def call_llm(self, prompt: str, **options: object) -> str:
        self.calls.append(options)
        return "{}"


def test_stage_overrides_do_not_change_shared_client() -> None:
    client = Client()
    configured = configure_reasoning(client, {"episode": "high", "candidate": "provider_default"})
    assert policy_for(client, "episode").requested == "off"
    assert policy_for(configured, "episode").requested == "high"
    assert policy_for(configured, "candidate").requested == "provider_default"
    assert policy_for(configured, "page").requested == "off"
    assert policy_for(client, "consolidation").requested == "low"
    assert policy_for(client, "dreaming").requested == "low"
    with pytest.raises(ValueError):
        configure_reasoning(client, {"typo": "off"})
    with pytest.raises(ValueError):
        configure_reasoning(client, "enable")


def test_unknown_and_explicit_vendor_controls() -> None:
    assert request_options("hy4", "off") == {"thinking": {"type": "disabled"}}
    assert request_options("hy4", "high") == {"thinking": {"type": "enabled"}}
    assert request_options("hy4", "provider_default") == {}
    assert request_options("hy4", "low") is None
    assert request_options("unknown", "off") is None
    assert request_options("qwen3:4b", "off", ollama=True) == {"think": False}


def test_reasoning_only_is_not_a_sample_for_increasing_limits() -> None:
    class Exhausted(Client):
        def call_llm(self, prompt: str, **options: object) -> str:
            self.calls.append(options)
            self.last_usage = {"completion_tokens": 5120, "reasoning_tokens": 5120}
            raise LLMOutputLimitError()

    client = Exhausted()
    budget = ExtractionBudget(client, "candidate", 11000, None, retry=True)
    with pytest.raises(LLMClientError, match="reasoning_budget_exhausted"):
        budget.call("probe", 0)
    assert len(client.calls) == 1 and not budget.split and not budget.extra_calls
    assert budget.plan("/hy4") == 5120
