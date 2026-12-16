"""Deterministic task preferences. A capable adapter translates them after routing."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, cast

from ._protocol import LLMClient

DEFAULT_REASONING = MappingProxyType(
    {
        "candidate": "off",
        "episode": "off",
        "promotion": "off",
        "page": "off",
        "digest": "off",
        "manual_review": "low",
        "consolidation": "low",
        "dreaming": "low",
    }
)
REASONING_MODES = ("inherit", "auto", "off", "low", "medium", "high", "provider_default")


@dataclass(frozen=True)
class MemoryPolicy:
    stage: str
    default: str
    override: str

    @property
    def requested(self) -> str:
        return self.default if self.override in ("inherit", "auto") else self.override


class _Configured:
    """Per-runtime view of an adapter. Never mutate a client shared by two hosts."""

    def __init__(self, client: LLMClient, overrides: str | Mapping[str, str]) -> None:
        self._client = client
        self.memory_reasoning = overrides

    def __getattr__(self, key: str) -> Any:
        return getattr(self._client, key)


def configure_reasoning(client: LLMClient, overrides: object) -> LLMClient:
    if overrides in (None, "inherit") or overrides == {}:
        return client
    if isinstance(overrides, Mapping):
        if set(overrides) - DEFAULT_REASONING.keys() or any(v not in REASONING_MODES for v in overrides.values()):
            raise ValueError("invalid extraction.reasoning stage or mode")
        modes: str | Mapping[str, str] = dict(overrides)
    elif isinstance(overrides, str) and overrides in REASONING_MODES:
        modes = overrides
    else:
        raise ValueError("invalid extraction.reasoning mode")
    if getattr(client, "supports_memory_reasoning", False) is not True:
        raise ValueError("explicit extraction.reasoning requires an adapter supporting memory reasoning")
    return cast(LLMClient, _Configured(client, modes))


def policy_for(client: LLMClient, stage: str) -> MemoryPolicy:
    mode = getattr(client, "memory_reasoning", "inherit")
    if isinstance(mode, Mapping):
        mode = mode.get(stage, "inherit")
    if not isinstance(mode, str):
        mode = "inherit"
    if mode not in REASONING_MODES:
        raise ValueError("invalid memory reasoning mode")
    return MemoryPolicy(stage, DEFAULT_REASONING[stage], mode)


def stage_options(client: LLMClient, stage: str) -> dict[str, Any]:
    if getattr(client, "supports_memory_reasoning", False) is True:
        return {"memory_policy": policy_for(client, stage)}
    return {}


def request_options(model: str, mode: str, *, ollama: bool = False) -> dict[str, Any] | None:
    """Translate known wire formats. None means unsupported, {} means intentionally omitted."""
    if mode == "provider_default":
        return {}
    name = model.rsplit("/", 1)[-1].lower()
    if ollama:
        if name.startswith("gpt-oss") and mode in ("low", "medium", "high"):
            return {"think": mode}
        if name.startswith(("qwen3:", "qwen3.5:", "deepseek-r1:")) or name in ("qwen3", "deepseek-r1"):
            return {"think": False} if mode == "off" else None
        return None
    if name in ("hy4", "hy4-flash", "hy4-preview", "hy3") and mode in ("off", "high"):
        return {"thinking": {"type": "disabled" if mode == "off" else "enabled"}}
    if re.fullmatch(r"qwen3(?:[-:_].*)?", name) and "thinking" not in name and mode == "off":
        return {"chat_template_kwargs": {"enable_thinking": False}}
    if re.fullmatch(r"gpt-5\.[1-5](?:-(?:mini|nano))?(?:-\d{4}-\d{2}-\d{2})?", name) and mode in (
        "off",
        "low",
        "medium",
        "high",
    ):
        return {"reasoning_effort": "none" if mode == "off" else mode}
    return None
