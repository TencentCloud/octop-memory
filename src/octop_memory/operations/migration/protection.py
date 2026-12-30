"""Portable policy records. This is deliberately not an arbitrary metadata transport."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from datetime import UTC, date, datetime

from octop_memory.core import Memory

PROTECTED_VERSION = 2
RECEIPTS = "retention"
HEADER_LIMIT = 8192
_HASH = r"[0-9a-f]{64}"
_CUTOFF = re.compile(rf"withdrawal/(?:v[12]|field/v1)/{_HASH}")
_MODE = re.compile(rf"withdrawal/field/v1/{_HASH}/mode")
_PENDING = re.compile(rf"withdrawal/pending/v1/{_HASH}")
_ORIGIN = re.compile(rf"withdrawal/origin/v1/{_HASH}")
_LINK = re.compile(rf"withdrawal/link/v1/{_HASH}")
_FIELD = re.compile(rf"withdrawal/field/v1/{_HASH}")
_EXCLUSION = re.compile(rf"prompt_excluded/v1/{_HASH}(/purged)?")
_ROLE = re.compile(rf"role_until/v1/{_HASH}")


def _utc_stamp(stamp: str) -> bool:
    try:
        parsed = datetime.fromisoformat(stamp)
    except ValueError:
        return False
    return parsed.tzinfo == UTC and parsed.isoformat(timespec="microseconds") == stamp


def receipt(key: object, value: object) -> tuple[str, str]:
    """Allow only fixed-size opaque IDs and canonical, typed values."""
    if isinstance(key, str) and isinstance(value, str) and len(key) <= 128 and len(value) <= 16384:
        if _ORIGIN.fullmatch(key):
            stamp, *addresses = value.split("|")
            if (
                _utc_stamp(stamp)
                and len(addresses) <= 128
                and len(set(addresses)) == len(addresses)
                and all(_CUTOFF.fullmatch(k) or _PENDING.fullmatch(k) or _MODE.fullmatch(k) for k in addresses)
            ):
                return key, value
        elif _LINK.fullmatch(key) and _FIELD.fullmatch(value):
            return key, value
        elif match := _EXCLUSION.fullmatch(key):
            if value == "withdrawn" or (not match[1] and value == "1"):
                return key, value
        elif _ROLE.fullmatch(key):
            try:
                if date.fromisoformat(value).isoformat() == value:
                    return key, value
            except ValueError:
                pass
        else:
            stamp, sep, flag = value.partition("|")
            if (
                (_CUTOFF.fullmatch(key) and not sep)
                or (_MODE.fullmatch(key) and flag in {"stop", "allow"})
                or (_PENDING.fullmatch(key) and flag in {"hold", "clear"})
            ) and _utc_stamp(stamp):
                return key, value
    raise ValueError("invalid migration retention record")


def require_sources(tables: Sequence[str]) -> None:
    """Do not detach derived content from the evidence that makes it ineligible."""
    selected = set(tables)
    if (selected.intersection({"atoms", "candidates"}) and "raw_events" not in selected) or (
        "entity_pages" in selected and not {"entities", "atoms", "raw_events"}.issubset(selected)
    ):
        raise ValueError("protected migration requires the source tables for derived content")


def snapshot(memory: Memory) -> dict[str, str]:
    reader = getattr(memory.backend, "migration_receipts", None)
    if reader is None:
        return {}
    return dict(sorted(receipt(k, v) for k, v in reader().items()))


def fingerprint(rows: dict[str, str]) -> str:
    """Catch missing or corrupt records. A checksum does not authenticate the sender."""
    digest = hashlib.sha256()
    for key, value in sorted(rows.items()):
        digest.update(f"{key}={value}\n".encode("ascii"))
    return digest.hexdigest()


def merge(memory: Memory, incoming: dict[str, str]) -> None:
    """An import cannot grant permission over an active local restriction."""
    existing = snapshot(memory)
    for key, proposed in incoming.items():
        value = proposed
        current = existing.get(key)
        if current is not None:
            if (_LINK.fullmatch(key) or _ORIGIN.fullmatch(key)) and value != current:
                raise ValueError("conflicting migration retention link")
            if key.startswith("role_until/"):
                value = min(value, current)
            elif current.endswith(("|stop", "|hold")) != value.endswith(("|stop", "|hold")):
                if current.endswith(("|stop", "|hold")):
                    continue
            else:
                value = max(value, current)
        if value != current:
            memory.set_meta(key, value)
