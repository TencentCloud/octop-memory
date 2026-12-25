"""Person roles within one memory namespace, independent of host-specific IDs."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from octop_memory.domain.alias import normalize_alias
from octop_memory.types import Entity, EntityType, RawEvent

HUMAN_TYPES = frozenset({"User", "Person"})
GENERIC_USER_NAMES = frozenset({"user", "the user", "i", "me", "myself", "用户", "我", "本人"})


class AccountDirectory(Protocol):
    def match_entity_names(self, names: Sequence[str]) -> dict[str, list[Entity]]: ...

    def list_entities(self, *, entity_type: EntityType | None = ..., limit: int = ...) -> list[Entity]: ...


class AmbiguousAccount(ValueError):
    """An implicit account write would choose among multiple owners."""


def account_owner(directory: AccountDirectory, name: str, *, inferred: bool) -> Entity | None:
    """Return the only account, or None for a namespace with no account yet."""
    accounts = directory.list_entities(entity_type="User", limit=2)
    if len(accounts) > 1:
        raise AmbiguousAccount("ambiguous account: multiple User entities; supply entity_id")
    account = accounts[0] if accounts else None
    label = normalize_alias(name)
    if label not in GENERIC_USER_NAMES:
        matches = directory.match_entity_names([label]).get(label, [])
        if inferred and any(e.entity_type == "Person" for e in matches):
            raise AmbiguousAccount("ambiguous account: name also identifies a Person")
        if (
            account is not None
            and normalize_alias(account.canonical_name) not in GENERIC_USER_NAMES
            and not any(e.id == account.id for e in matches)
        ):
            raise AmbiguousAccount("ambiguous account: unverified account alias; supply entity_id")
    return account


def transcript_speaker(event: RawEvent) -> dict[str, str] | None:
    """Expose only a typed host-provided speaker name, never IDs or message text."""
    speaker = event.payload.get("speaker")
    if not isinstance(speaker, dict) or event.event_type != "user_message":
        return None
    kind, name = speaker.get("entity_type"), speaker.get("name")
    if not isinstance(kind, str) or kind not in HUMAN_TYPES or not isinstance(name, str) or not name.strip():
        return None
    return {"entity_type": kind, "name": name.strip()}
