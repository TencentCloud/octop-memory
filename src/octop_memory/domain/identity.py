"""Person roles within one memory namespace, independent of host-specific IDs."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Protocol

from octop_memory.domain.alias import normalize_alias
from octop_memory.types import Entity, EntityType, RawEvent

UNASSIGNED_ENTITY_ID = "system:unassigned"
HUMAN_TYPES = frozenset({"Person"})
GENERIC_USER_NAMES = frozenset({"user", "the user", "i", "me", "myself", "用户", "我", "本人"})


def legacy_type(kind: EntityType, is_owner: bool) -> EntityType:
    """Keep SQL rows and v1 backups readable by pre-role clients."""
    return "User" if is_owner and kind == "Person" else kind


class AccountDirectory(Protocol):
    def match_entity_names(self, names: Sequence[str]) -> dict[str, list[Entity]]: ...

    def list_entities(self, *, entity_type: EntityType | None = ..., limit: int = ...) -> list[Entity]: ...


def document_identifies_subject(memory: AccountDirectory, subject: Entity | None, quote: str) -> bool:
    """A model's same_subject verdict alone must not retire a namesake's facts."""
    if subject is None:
        return False
    if subject.entity_type != "Person":
        return True
    if subject.is_owner and len(memory.list_entities(entity_type="User", limit=2)) != 1:
        return False
    text = normalize_alias(quote)
    labels = {normalize_alias(name) for name in (subject.canonical_name, *subject.aliases)}
    mentioned = [
        name
        for name in labels - GENERIC_USER_NAMES
        if name and re.search(rf"(?<![a-z0-9_]){re.escape(name)}(?![a-z0-9_])", text)
    ]
    if not mentioned:
        return subject.is_owner
    people = {
        person.id
        for matches in memory.match_entity_names(mentioned).values()
        for person in matches
        if person.entity_type == "Person"
    }
    return people == {subject.id}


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
        if inferred and any(e.entity_type == "Person" and not e.is_owner for e in matches):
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
    return speaker_role(event.payload.get("speaker")) if event.event_type == "user_message" else None


def speaker_role(speaker: object) -> dict[str, str] | None:
    """Parse the same typed speaker projection for capture and policy reads."""
    if not isinstance(speaker, dict):
        return None
    kind, name = speaker.get("entity_type"), speaker.get("name")
    if not isinstance(kind, str) or kind not in ("Person", "User") or not isinstance(name, str) or not name.strip():
        return None
    role = speaker.get("role", "owner" if kind == "User" else "participant")
    if role not in ("owner", "participant") or (kind == "User" and role != "owner"):
        return None
    return {"entity_type": "Person", "name": name.strip(), "role": role}
