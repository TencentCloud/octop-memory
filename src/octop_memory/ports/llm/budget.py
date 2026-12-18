"""Bounded per-batch completion budgets for structured extraction.

A host can opt in to planning after routing, where the actual model and
context limits are known. Ordinary LLMClient implementations still receive
an integer max_tokens and require no new arguments.
"""

from __future__ import annotations

import math
from collections import OrderedDict, deque
from threading import Lock
from typing import Any, Literal, cast
from weakref import WeakKeyDictionary

from ._protocol import DEFAULT_EXTRACT_MAX_TOKENS as SEED
from ._protocol import LLMClient, LLMClientError, is_output_limit
from .reasoning import policy_for, stage_options

# Per live client. Never retain prompts, completions, credentials or session IDs.
_Key = tuple[str, str, int, str]
_History = OrderedDict[_Key, deque[tuple[int, bool]]]
_histories: WeakKeyDictionary[LLMClient, _History] = WeakKeyDictionary()
_lock = Lock()


class InputLimitError(LLMClientError):
    """The prompt needs a smaller batch before dispatch."""

    input_limit = True


def _positive(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


class ExtractionBudget:
    """One plan per input batch. Only one increase is allowed before splitting."""

    def __init__(
        self,
        client: LLMClient,
        stage: Literal["candidate", "episode"],
        chars: int,
        fixed: int | None,
        *,
        retry: bool,
        split: bool = True,
    ) -> None:
        self.client = client
        self.stage = stage
        self.reasoning = policy_for(client, stage).requested
        self.fixed = fixed
        self.bucket = min(4, (max(0, chars - 1) // 2048).bit_length())
        self.retry = retry
        self.split = split
        self.warnings: list[str] = []
        self.extra_calls = 0
        self.limit = self.ceiling = SEED
        self.key: _Key = ("", stage, self.bucket, self.reasoning)
        with _lock:
            try:
                self.history = _histories.setdefault(client, OrderedDict())
            except TypeError:  # unhashable or non-weak-referenceable third-party clients
                self.history = OrderedDict()

    def plan(
        self,
        route: str,
        *,
        max_output: int | None = None,
        context: int | None = None,
        max_input: int | None = None,
        prompt_tokens: int = 0,
    ) -> int:
        """Plan on the resolved route, including any fallback model."""
        self.key = (route, self.stage, self.bucket, self.reasoning)
        ceiling = self.fixed or (8 * SEED if _positive(max_output) else 4 * SEED)
        if output := _positive(max_output):
            ceiling = min(ceiling, output)
        if window := _positive(context):
            # Avoid sending a nearly full prompt with no space for the JSON envelope.
            if window - prompt_tokens < min(128, ceiling):
                raise InputLimitError("insufficient context for extraction output")
            ceiling = min(ceiling, window - prompt_tokens)
        if (input_cap := _positive(max_input)) and input_cap < prompt_tokens:
            raise InputLimitError("estimated prompt exceeds model input/context limit")
        self.ceiling = ceiling
        if self.fixed is not None:
            self.limit = ceiling
            return self.limit

        # Start small for short inputs. Recent actual output (including any
        # reasoning) and censored samples guide subsequent, similar batches.
        target = SEED + self.bucket * (SEED // 2)
        with _lock:
            samples = list(self.history.get(self.key, ()))
        successes = sorted(n for n, length in samples if not length and n)
        if len(successes) >= 4:
            p95 = successes[math.ceil(0.95 * len(successes)) - 1]
            target = max(SEED // 2, math.ceil(p95 * 1.25))
        recent = [n for n, length in samples[-8:] if length]
        if recent:
            target = max(target, 2 * max(recent))
        self.limit = min(target, ceiling)
        return self.limit

    def _record(self, tokens: int, length: bool) -> None:
        if self.fixed is not None:
            return
        with _lock:
            self.history.setdefault(self.key, deque(maxlen=32)).append((_positive(tokens) or 0, length))
            self.history.move_to_end(self.key)
            if len(self.history) > 64:
                self.history.popitem(last=False)

    def success(self, tokens: int) -> None:
        self._record(tokens, False)

    def truncated(self, *, can_retry: bool = True) -> int | None:
        self._record(self.limit, True)
        if not (self.retry and can_retry) or self.extra_calls or self.limit >= self.ceiling:
            self.warnings.append(f"output length limit: {self.limit} tokens, no increase available")
            return None
        new = min(self.ceiling, 2 * self.limit)
        self.warnings.append(f"output length limit: budget {self.limit} -> {new}")
        self.extra_calls += 1
        self.limit = new
        return new

    def call(self, prompt: str, temperature: float) -> str:
        if getattr(self.client, "supports_extraction_budget", False) is True:
            return cast(
                str,
                cast(Any, self.client).call_llm(
                    prompt,
                    tier="light",
                    temperature=temperature,
                    max_tokens=self.fixed,
                    response_format="json",
                    extraction_budget=self,
                    **stage_options(self.client, self.stage),
                ),
            )
        route = getattr(self.client, "model", "")
        endpoint = getattr(self.client, "endpoint_id", "")
        limit = self.plan(f"{endpoint if isinstance(endpoint, str) else ''}/{route if isinstance(route, str) else ''}")
        while True:
            try:
                text = self.client.call_llm(
                    prompt,
                    tier="light",
                    temperature=temperature,
                    max_tokens=limit,
                    response_format="json",
                    **stage_options(self.client, self.stage),
                )
            except LLMClientError as exc:
                if not is_output_limit(exc):
                    raise
                usage = getattr(self.client, "last_usage", None)
                if isinstance(usage, dict):
                    completion = _positive(usage.get("completion_tokens") or usage.get("output_tokens"))
                    thinking = _positive(usage.get("reasoning_tokens"))
                    if completion and thinking == completion:
                        # No evidence that a smaller input or more JSON space would help.
                        self.split = False
                        self.warnings.append(f"reasoning exhausted the entire output budget ({thinking} tokens)")
                        raise LLMClientError("reasoning_budget_exhausted: disable or reduce reasoning") from exc
                if (new := self.truncated()) is None:
                    raise
                limit = new
                continue
            usage = getattr(self.client, "last_usage", None)
            usage = usage if isinstance(usage, dict) else {}
            self.success(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
            return text
