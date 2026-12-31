"""Topic labels have a separate namespace from entity names and aliases."""

import hashlib
from collections.abc import Sequence

from octop_memory.domain.alias import normalize_alias


def topic_id(name: str) -> str:
    """Use a bounded index key even for long labels from historical stores."""
    return "topic:" + hashlib.sha256(normalize_alias(name).encode()).hexdigest()


def normalize_topics(values: Sequence[str]) -> list[str]:
    """Preserve first spelling and order while deduplicating normalized labels."""
    if isinstance(values, (str, bytes)):
        raise ValueError("topics must be a sequence of strings")
    names: dict[str, str] = {}
    for value in values:
        if not isinstance(value, str):
            raise ValueError("topic names must be strings")
        if key := normalize_alias(value):
            names.setdefault(key, value.strip())
    return list(names.values())
