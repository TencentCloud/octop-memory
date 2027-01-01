"""``memory import`` — replay a JSONL dump into a target namespace (5.2).

Streaming reader matched against :mod:`octop_memory.operations.migration.export`.
Robust against:

- gzipped files (``.gz`` suffix)
- mid-file partial v1 dumps (no ``__footer__``) — we still apply what we
  saw. Protected v2 archives require a valid footer and an atomic import.
- header-version mismatch — strict refuse with a clear error
- duplicate rows already present in the target — depends on
  ``on_conflict``: ``"skip"`` (default), ``"replace"``, or ``"raise"``

The importer dispatches each table to a small per-table apply function
keyed on the envelope's ``"table"`` field; this keeps the JSON shape
detached from the storage backend.
"""

from __future__ import annotations

import gzip
import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal, TextIO, cast

from octop_memory.core import Memory
from octop_memory.domain.datetime import as_utc
from octop_memory.domain.retention import (
    _WITHDRAWAL,
    WITHDRAWN_REPLY,
    _scope_key,
    prompt_exclusion_key,
    withdrawal_receipts,
    withdrawal_target,
)
from octop_memory.operations.migration import EXPORT_TABLES, EXPORT_VERSION, protection
from octop_memory.types import (
    ActiveEntity,
    Alias,
    AtomCard,
    Candidate,
    DecidedBy,
    Entity,
    EntityPage,
    JournalEntry,
    RawEvent,
)

OnConflict = Literal["skip", "replace", "raise"]


@dataclass
class ImportSummary:
    """Outcome of one :func:`import_namespace` call.

    ``applied`` counts rows successfully written; ``skipped`` counts
    rows we deliberately bypassed (e.g. ``on_conflict="skip"`` and the
    row already existed); ``errors`` is the count of rows we couldn't
    apply (typically schema mismatch — never silently swallowed,
    always surfaced).
    """

    applied: dict[str, int] = field(default_factory=dict)
    skipped: dict[str, int] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    header: dict[str, Any] = field(default_factory=dict)
    footer: dict[str, Any] = field(default_factory=dict)

    @property
    def total_applied(self) -> int:
        return sum(self.applied.values())

    @property
    def total_skipped(self) -> int:
        return sum(self.skipped.values())


# ---------------------------------------------------------------------------
# Stream reader
# ---------------------------------------------------------------------------


@contextmanager
def _open_input(path: Path) -> Iterator[TextIO]:
    if path.suffix == ".gz":
        with gzip.open(path, "rt", encoding="utf-8") as fp:
            yield fp
    else:
        with path.open("r", encoding="utf-8") as fp:
            yield fp


def _iter_records(fp: TextIO) -> Iterator[tuple[int, str, Any]]:
    expected: int | None = None
    for lineno, raw_line in enumerate(fp, 1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            envelope = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"line {lineno}: invalid JSON: {exc.msg}") from exc
        if not isinstance(envelope, dict):
            raise ValueError(f"line {lineno}: expected JSON object, got {type(envelope).__name__}")
        version = envelope.get("v")
        if type(version) is not int or version not in (EXPORT_VERSION, protection.PROTECTED_VERSION):
            raise ValueError(f"line {lineno}: incompatible export version")
        if expected is None:
            expected = version
            if version == protection.PROTECTED_VERSION and envelope.get("table") != "__header__":
                raise ValueError("protected migration requires an initial header")
        elif version != expected:
            raise ValueError("mixed migration versions")
        table = envelope.get("table")
        if not isinstance(table, str):
            raise ValueError(f"line {lineno}: missing 'table' field")
        if version == EXPORT_VERSION and table == protection.RECEIPTS:
            raise ValueError("protected migration requires a compatible reader")
        data = envelope.get("data")
        if table == "__header__":
            if not isinstance(data, dict) or data.get("version", version) != version:
                raise ValueError("inconsistent migration header")
            if version == protection.PROTECTED_VERSION and (
                data.get("version") != version or len(raw_line.rstrip("\r\n").encode()) > protection.HEADER_LIMIT
            ):
                raise ValueError("invalid protected migration header")
            if version == EXPORT_VERSION and {"retention_count", "retention_sha256"}.intersection(data):
                raise ValueError("protected migration requires a compatible reader")
        yield lineno, table, data


# ---------------------------------------------------------------------------
# Per-row constructors
# ---------------------------------------------------------------------------


def _dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value))


def _build_raw_event(d: dict[str, Any]) -> RawEvent:
    timestamp = _dt(d["timestamp"])
    if timestamp is None:
        raise ValueError("raw_events: missing timestamp")
    return RawEvent(
        id=str(d["id"]),
        host=str(d["host"]),
        session_id=d.get("session_id"),
        thread_id=d.get("thread_id"),
        user=d.get("user"),
        timestamp=timestamp,
        event_type=str(d["event_type"]),  # type: ignore[arg-type]
        content=str(d.get("content") or ""),
        payload=dict(d.get("payload") or {}),
    )


def _owner(d: dict[str, Any], *, prefix: str = "") -> bool:
    """Accept v1 User and explicit Person roles without truthy string coercion."""
    kind = d.get(f"{prefix}entity_type")
    owner = d.get(f"{prefix}is_owner", kind == "User")
    if not isinstance(owner, bool) or (owner and kind not in ("Person", "User")) or (kind == "User" and not owner):
        raise ValueError("inconsistent person role")
    return owner


def _build_candidate(d: dict[str, Any]) -> Candidate:
    return Candidate(
        id=str(d["id"]),
        raw_event_ids=list(d.get("raw_event_ids") or []),
        candidate_type=str(d["candidate_type"]),  # type: ignore[arg-type]
        status=str(d.get("status") or "pending"),  # type: ignore[arg-type]
        title=str(d.get("title") or ""),
        assertion=str(d.get("assertion") or ""),
        verbatim_quote=str(d.get("verbatim_quote") or ""),
        quote_event_id=str(d.get("quote_event_id") or ""),
        subject_name=str(d.get("subject_name") or ""),
        subject_entity_type=str(d.get("subject_entity_type") or "Fact"),  # type: ignore[arg-type]
        subject_is_owner=_owner(d, prefix="subject_"),
        target_entity_id=d.get("target_entity_id"),
        confidence=str(d.get("confidence") or "medium"),  # type: ignore[arg-type]
        importance=str(d.get("importance") or "medium"),  # type: ignore[arg-type]
        recommended_action=str(d.get("recommended_action") or "promote"),  # type: ignore[arg-type]
        promotion_reason=str(d.get("promotion_reason") or ""),
        extractor_version=str(d.get("extractor_version") or ""),
        created_at=_dt(d["created_at"]),  # type: ignore[arg-type]
        decided_at=_dt(d.get("decided_at")),
        decided_by=d.get("decided_by"),
        session_id=d.get("session_id"),
        payload=dict(d.get("payload") or {}),
    )


def _build_atom(d: dict[str, Any]) -> AtomCard:
    return AtomCard(
        id=str(d["id"]),
        entity_id=str(d["entity_id"]),
        candidate_id=str(d["candidate_id"]),
        raw_event_ids=list(d.get("raw_event_ids") or []),
        assertion=str(d["assertion"]),
        verbatim_quote=str(d["verbatim_quote"]),
        quote_event_id=str(d["quote_event_id"]),
        search_terms=list(d.get("search_terms") or []),
        occurred_at=_dt(d["occurred_at"]),  # type: ignore[arg-type]
        confidence=str(d.get("confidence") or "medium"),  # type: ignore[arg-type]
        importance=str(d.get("importance") or "medium"),  # type: ignore[arg-type]
        created_at=_dt(d["created_at"]),  # type: ignore[arg-type]
        superseded_by=d.get("superseded_by"),
        deprecated_at=_dt(d.get("deprecated_at")),
    )


def _build_entity(d: dict[str, Any]) -> Entity:
    return Entity(
        id=str(d["id"]),
        entity_type=str(d["entity_type"]),  # type: ignore[arg-type]
        is_owner=_owner(d),
        canonical_name=str(d["canonical_name"]),
        aliases=list(d.get("aliases") or []),
        atom_count=int(d.get("atom_count") or 0),
        last_promoted_at=_dt(d.get("last_promoted_at")),
        created_at=_dt(d["created_at"]),  # type: ignore[arg-type]
    )


def _build_alias(d: dict[str, Any]) -> Alias:
    raw_created_by = str(d.get("created_by") or "auto")
    created_by = cast(DecidedBy, raw_created_by if raw_created_by in {"auto", "user", "rule"} else "auto")
    return Alias(
        alias=str(d["alias"]),
        entity_id=str(d["entity_id"]),
        entity_type=str(d["entity_type"]),  # type: ignore[arg-type]
        is_owner=_owner(d),
        created_by=created_by,
        created_at=_dt(d["created_at"]),  # type: ignore[arg-type]
    )


def _build_entity_page(d: dict[str, Any]) -> EntityPage:
    return EntityPage(
        id=str(d["id"]),
        entity_id=str(d["entity_id"]),
        summary_markdown=str(d.get("summary_markdown") or ""),
        headline=str(d.get("headline") or ""),
        topics=list(d.get("topics") or []),
        dirty=bool(d.get("dirty", True)),
        regen_attempt_count=int(d.get("regen_attempt_count") or 0),
        summary_version=int(d.get("summary_version") or 0),
        last_regen_at=_dt(d.get("last_regen_at")),
        last_user_edit_at=_dt(d.get("last_user_edit_at")),
        created_at=_dt(d["created_at"]),  # type: ignore[arg-type]
        updated_at=_dt(d["updated_at"]),  # type: ignore[arg-type]
    )


def _build_active_entity(d: dict[str, Any]) -> ActiveEntity:
    return ActiveEntity(
        thread_id=str(d["thread_id"]),
        entity_id=str(d["entity_id"]),
        last_seen_at=_dt(d["last_seen_at"]),  # type: ignore[arg-type]
        source=str(d.get("source") or "recall_hit"),  # type: ignore[arg-type]
    )


def _build_journal(d: dict[str, Any]) -> JournalEntry:
    return JournalEntry(
        id=str(d["id"]),
        timestamp=_dt(d["timestamp"]),  # type: ignore[arg-type]
        action=str(d["action"]),  # type: ignore[arg-type]
        actor=str(d.get("actor") or "auto"),  # type: ignore[arg-type]
        target_entity_id=d.get("target_entity_id"),
        target_atom_id=d.get("target_atom_id"),
        target_candidate_id=d.get("target_candidate_id"),
        before=d.get("before"),
        after=d.get("after"),
        note=str(d.get("note") or ""),
    )


# ---------------------------------------------------------------------------
# Per-table apply
# ---------------------------------------------------------------------------


def _legacy_controls(path: Path) -> dict[str, datetime]:
    """Recover v1 account-level exact cutoffs, even when controls follow their sources.

    Legacy JSONL omitted all receipts. Only the old unprefixed control grammar
    applies across speakers. Never persist a reconstructed account-wide key.
    """
    controls: dict[str, datetime] = {}
    with _open_input(path) as stream:
        for _, table, row in _iter_records(stream):
            if table != "raw_events" or not isinstance(row, dict) or row.get("event_type") != "user_message":
                continue
            text = str(row.get("content") or "").strip()
            if not _WITHDRAWAL.match(text) or not (target := withdrawal_target(text)):
                continue
            try:
                event = _build_raw_event(row)
                stamp = as_utc(event.timestamp)
            except (KeyError, TypeError, ValueError):
                continue  # The normal per-row reader reports malformed rows.
            if key := _scope_key(event, target, legacy=True):
                controls[key] = max(controls.get(key, stamp), stamp)
    return controls


def _restore_raw(memory: Memory, event: RawEvent, legacy: dict[str, datetime] | None) -> None:
    """Even a legacy raw-only dump cannot grant permission on behalf of the target."""
    releases = [k for k, v in withdrawal_receipts([event], include_long=False) if v.endswith(("|allow", "|clear"))]
    blocked = False
    if (
        legacy
        and event.event_type == "user_message"
        and (key := _scope_key(event, event.content, legacy=True))
        and (cutoff := legacy.get(key))
    ):
        blocked = as_utc(event.timestamp) < cutoff
    if not releases and not blocked:
        memory.add_raw_batch([event])
        return
    with memory.backend.transaction():
        active = {k: memory.get_meta(k) for k in releases}
        memory.add_raw_batch([event])
        if blocked:
            memory.set_meta(prompt_exclusion_key(event.id) + "/purged", WITHDRAWN_REPLY)
        for key, value in active.items():
            if value and value.endswith(("|stop", "|hold")):
                memory.set_meta(key, value)


def _apply_row(
    memory: Memory,
    table: str,
    data: Any,
    *,
    on_conflict: OnConflict,
    legacy: dict[str, datetime] | None = None,
) -> tuple[bool, bool]:
    """Return ``(applied, skipped)``. Raises on hard schema errors.

    Conflicts (PK already exists) are handled per ``on_conflict``:
    - ``"skip"`` (default): return ``(False, True)``
    - ``"replace"``: behaves the same as ``"skip"`` for tables that
      don't yet expose an upsert API; logged as skipped so the user
      sees what happened. Full upsert support lands with the M6
      Postgres pass.
    - ``"raise"``: re-raise the underlying ``IntegrityError`` so the
      caller can inspect it.
    """
    if not isinstance(data, dict):
        raise ValueError(f"{table}: data must be object, got {type(data).__name__}")

    try:
        if table == "raw_events":
            event = _build_raw_event(data)
            if legacy and on_conflict != "raise" and memory.get_raw(event.id):
                return False, True
            _restore_raw(memory, event, legacy)
            return True, False

        if table == "candidates":
            memory.add_candidate(_build_candidate(data))
            return True, False

        if table == "atoms":
            atom = _build_atom(data)
            if "topics" not in data:
                # Legacy imports use the same candidate-based recovery as
                # the database upgrade. Never guess from arbitrary Fact names.
                memory.add_atom(atom)
                return True, False
            topics = data["topics"]
            if not isinstance(topics, list) or not all(isinstance(t, str) and t.strip() for t in topics):
                raise ValueError("atoms: topics must be a list of non-empty strings")
            with memory.backend.transaction():
                memory.add_atom(atom)
                memory.set_atom_topics(atom.id, topics)
            return True, False

        if table == "entities":
            memory.add_entity(_build_entity(data))
            return True, False

        if table == "aliases":
            memory.add_alias(_build_alias(data))
            return True, False

        if table == "entity_pages":
            # upsert-by-entity_id semantics — always replaces, so
            # on_conflict is N/A here.
            memory.upsert_entity_page(_build_entity_page(data))
            return True, False

        if table == "thread_active_entities":
            ae = _build_active_entity(data)
            memory.upsert_active_entity(
                ae.thread_id,
                ae.entity_id,
                source=ae.source,
                when=ae.last_seen_at,
                # Don't auto-evict during import — preserve dump order.
                keep=10**9,
            )
            return True, False

        if table == "journal":
            memory.append_journal(_build_journal(data))
            return True, False

        raise ValueError(f"unknown import table: {table!r}")
    except sqlite3.IntegrityError:
        if on_conflict == "raise":
            raise
        # ``skip`` and ``replace`` both surface as skipped here. Real
        # replace semantics arrive with M6's full-upsert backend pass.
        return False, True
    except KeyError as exc:
        raise ValueError(f"{table}: missing required field {exc}") from exc


def _read_protection(header: dict[str, Any], records: Iterator[tuple[int, str, Any]]) -> dict[str, str]:
    count = header.get("retention_count")
    if type(count) is not int or count <= 0:
        raise ValueError("invalid migration retention count")
    rows: dict[str, str] = {}
    for _ in range(count):
        _, table, row = next(records, (0, "", None))
        if table != protection.RECEIPTS or not isinstance(row, dict) or row.keys() != {"key", "value"}:
            raise ValueError("invalid or missing migration retention record")
        key, value = protection.receipt(row["key"], row["value"])
        if key in rows:
            raise ValueError("duplicate migration retention record")
        rows[key] = value
    if header.get("retention_sha256") != protection.fingerprint(rows):
        raise ValueError("migration retention checksum mismatch")
    return rows


def _existing(memory: Memory, table: str, data: dict[str, Any], journal: set[str]) -> bool:
    """Avoid conflicting inserts poisoning a PostgreSQL transaction on replay."""
    key = str(data.get("id", ""))
    if table == "journal":
        return key in journal
    if table == "entity_pages":
        return memory.get_entity_page(str(data["entity_id"])) is not None
    if table == "entities":
        entity = memory.get_entity(key)
        if entity and (entity.canonical_name, entity.is_owner) != (data["canonical_name"], _owner(data)):
            raise ValueError("migration entity identity collision")
        return entity is not None
    if table == "raw_events":
        raw = memory.get_raw(key)
        if raw and raw != _build_raw_event(data):
            raise ValueError("migration raw identity collision")
        return raw is not None
    if table in ("atoms", "candidates"):
        prior = memory.get_atom(key) if table == "atoms" else memory.get_candidate(key)
        if prior and (
            prior.raw_event_ids != data.get("raw_event_ids")
            or prior.quote_event_id != data.get("quote_event_id")
            or prior.assertion != data.get("assertion")
            or getattr(prior, "entity_id", None) != data.get("entity_id")
        ):
            raise ValueError("migration fact identity collision")
        return prior is not None
    return False


def _protected_import(
    memory: Memory, records: Iterator[tuple[int, str, Any]], summary: ImportSummary, on_conflict: OnConflict
) -> ImportSummary:
    """Validate the policy before any data and roll back truncated or malformed v2 archives."""
    rows = _read_protection(summary.header, records)
    tables = summary.header.get("tables")
    if not isinstance(tables, list) or any(t not in EXPORT_TABLES for t in tables):
        raise ValueError("invalid protected migration tables")
    protection.require_sources(tables)
    if not callable(getattr(memory.backend, "migration_receipts", None)):
        raise ValueError("backend does not support protected migration")
    counts = {table: 0 for table in tables}
    counts[protection.RECEIPTS] = len(rows)
    with memory.backend.transaction():
        protection.merge(memory, rows)
        # Replaying an older raw control can also write a mode receipt. Preserve
        # local opt-outs through that write without exposing a transient release.
        policy = protection.snapshot(memory)
        summary.applied[protection.RECEIPTS] = len(rows)
        journal = {entry.id for entry in memory.list_journal(limit=10**9)} if "journal" in tables else set()
        for lineno, table, data in records:
            if table == "__footer__":
                if (
                    not isinstance(data, dict)
                    or data.get("counts") != counts
                    or data.get("total_rows") != sum(counts.values())
                ):
                    raise ValueError("protected migration footer mismatch")
                if next(records, None) is not None:
                    raise ValueError("trailing protected migration records")
                summary.footer = data
                break
            if table not in tables or not isinstance(data, dict):
                raise ValueError(f"line {lineno}: unexpected protected migration record")
            counts[table] += 1
            if on_conflict != "raise" and _existing(memory, table, data, journal):
                summary.skipped[table] = summary.skipped.get(table, 0) + 1
                continue
            _apply_row(memory, table, data, on_conflict="raise")
            summary.applied[table] = summary.applied.get(table, 0) + 1
        else:
            raise ValueError("missing protected migration footer")
        protection.merge(memory, policy)
    return summary


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def import_namespace(
    memory: Memory,
    in_path: str | Path,
    *,
    on_conflict: OnConflict = "skip",
    expect_namespace: str | None = None,
) -> ImportSummary:
    """Replay a JSONL dump into ``memory``.

    Args:
        memory: target backend (already opened against the destination
            namespace).
        in_path: source file. ``.gz`` suffix triggers gzip read.
        on_conflict: behaviour when a row's PK already exists in the
            target. See :data:`OnConflict`.
        expect_namespace: if set, raise if the dump's header advertises
            a different namespace. Useful as a sanity check when the
            CLI passes the namespace explicitly.

    Protected archives include a policy count and checksum in the header.
    A legacy dump without its control rows cannot recover missing withdrawals.
    """
    summary = ImportSummary()
    path = Path(in_path).expanduser()
    legacy: dict[str, datetime] | None = None

    # Catch PostgreSQL duplicates only after the failed row has rolled back.
    # Standalone writes already do this. An enclosing backend transaction
    # owns its connection for the entire import and needs a savepoint per row.
    row_scope: Callable[[], AbstractContextManager[Any]] = nullcontext
    pg = memory._postgres_backend()
    if pg is not None and on_conflict != "raise":
        from psycopg.errors import UniqueViolation

        pg_duplicates: tuple[type[UniqueViolation], ...] = (UniqueViolation,)
        with pg._conn_lock:
            if pg._in_transaction:
                row_scope = pg._conn.transaction
    else:
        pg_duplicates = ()

    with _open_input(path) as fp:
        records = _iter_records(fp)
        for lineno, table, data in records:
            if table == "__header__":
                summary.header = data or {}
                if expect_namespace and summary.header.get("namespace") != expect_namespace:
                    raise ValueError(
                        f"namespace mismatch: dump says "
                        f"{summary.header.get('namespace')!r}, expected {expect_namespace!r}"
                    )
                if summary.header.get("version") == protection.PROTECTED_VERSION:
                    return _protected_import(memory, records, summary, on_conflict)
                continue
            if table == "__footer__":
                summary.footer = data or {}
                continue

            if table == "raw_events" and legacy is None:
                legacy = _legacy_controls(path)
            try:
                with row_scope():
                    applied, skipped = _apply_row(memory, table, data, on_conflict=on_conflict, legacy=legacy)
            except pg_duplicates as exc:
                # Do not hide a secondary unique constraint or a related write
                # (e.g. inserting an atom's tree node).
                if exc.diag.table_name != table or exc.diag.constraint_name != f"{table}_pkey":
                    raise
                applied, skipped = False, True
            except ValueError as exc:
                summary.errors.append(f"line {lineno}: {exc}")
                continue
            if applied:
                summary.applied[table] = summary.applied.get(table, 0) + 1
            if skipped:
                summary.skipped[table] = summary.skipped.get(table, 0) + 1

    return summary


__all__ = ["ImportSummary", "OnConflict", "import_namespace"]
