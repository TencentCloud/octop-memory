"""Shared, untrusted model output for durable memory decisions."""

from collections.abc import Mapping
from typing import Any

from octop_memory.domain.alias import normalize_alias as norm

RELATIONS = frozenset({"new", "repeat", "change", "conflict", "exception"})


def proposal_fields(*, scope: str = "", aspect: str = "", value: str = "", relation: str = "new") -> dict[str, str]:
    if not isinstance(relation, str) or relation not in RELATIONS:
        raise ValueError("unknown memory relation")
    fields = {"relation": relation}
    for key, item in (("scope", scope), ("aspect", aspect), ("value", value)):
        if not isinstance(item, str) or len(item.strip()) > 160:
            raise ValueError(f"invalid memory {key}")
        if item.strip():
            fields[key] = item.strip()
    return fields


def property_key(fields: Mapping[str, Any]) -> tuple[str, str] | None:
    """An optional key within one resolved entity. Never infer a missing label."""
    scope, aspect = fields.get("scope"), fields.get("aspect")
    if isinstance(scope, str) and isinstance(aspect, str) and norm(scope) and norm(aspect):
        return norm(scope), norm(aspect)
    return None


def can_merge(fields: Mapping[str, Any], previous: Mapping[str, Any], *, identical: bool, quote: str) -> bool:
    """A repeat cannot silently change a known property or invent support for it."""
    relation = fields.get("relation", "new")
    if relation not in ("new", "repeat") or (not identical and relation != "repeat"):
        return False
    key = property_key(previous)
    if (not identical and not key) or (key and key != property_key(fields)):
        return False
    before, after = previous.get("value"), fields.get("value")
    if before:
        return bool(
            isinstance(before, str) and isinstance(after, str) and norm(before) == norm(after) and after in quote
        )
    return identical
