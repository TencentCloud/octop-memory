"""Memory CLI: ``entity`` subcommand group for L3 entity anchors.

Inspection only — entities are auto-created by the promotion worker
during candidate.subject resolution. Long-form summaries live in the
separate ``EntityPage`` table and are managed by the ``page`` commands.
"""

from __future__ import annotations

import json
import sys
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from typing import Any, get_args

import click

from octop_memory.adapters.cli.config import get_memory
from octop_memory.types import Entity, EntityType


def _entity_to_dict(e: Entity) -> dict[str, Any]:
    return {
        "id": e.id,
        "entity_type": e.entity_type,
        "is_owner": e.is_owner,
        "canonical_name": e.canonical_name,
        "aliases": e.aliases,
        "atom_count": e.atom_count,
        "last_promoted_at": e.last_promoted_at.isoformat() if e.last_promoted_at else None,
        "created_at": e.created_at.isoformat(),
    }


@click.group(name="entity")
def entity_group() -> None:
    """Inspect L3 entities (anchors for atoms)."""


@entity_group.command(name="list")
@click.option(
    "--type",
    "entity_type",
    type=click.Choice(list(get_args(EntityType))),
    default=None,
    help="Filter by entity_type.",
)
@click.option("--limit", default=100, show_default=True, type=int)
@click.pass_context
def list_cmd(
    ctx: click.Context,
    entity_type: str | None,
    limit: int,
) -> None:
    """List entities (alphabetical by canonical_name)."""
    memory = get_memory(ctx)
    entities = memory.list_entities(
        entity_type=entity_type,  # type: ignore[arg-type]
        limit=limit,
    )

    if ctx.obj.get("output_json"):
        click.echo(json.dumps([_entity_to_dict(e) for e in entities], ensure_ascii=False, indent=2))
        return

    if not entities:
        click.echo("No entities found.")
        return
    for e in entities:
        role = " [owner]" if e.is_owner else ""
        click.echo(f"{e.id[:8]}  {e.entity_type:10s}{role}  atoms={e.atom_count:3d}  {e.canonical_name}")


@entity_group.command(name="show")
@click.argument("entity_id")
@click.pass_context
def show_cmd(ctx: click.Context, entity_id: str) -> None:
    """Show entity details + its non-deprecated atoms (full UUID required)."""
    memory = get_memory(ctx)
    e = memory.get_entity(entity_id)
    if e is None:
        click.echo(f"Entity {entity_id} not found.", err=True)
        sys.exit(1)

    atoms = memory.list_atoms(entity_id=entity_id, limit=200)
    aliases = memory.list_aliases(entity_id=entity_id, limit=50)

    if ctx.obj.get("output_json"):
        click.echo(
            json.dumps(
                {
                    "entity": _entity_to_dict(e),
                    "atoms": [
                        {
                            "id": a.id,
                            "importance": a.importance,
                            "confidence": a.confidence,
                            "assertion": a.assertion,
                            "deprecated": a.deprecated_at is not None,
                        }
                        for a in atoms
                    ],
                    "aliases": [{"alias": al.alias, "created_by": al.created_by} for al in aliases],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    click.echo(f"id             : {e.id}")
    click.echo(f"type           : {e.entity_type}")
    if e.entity_type == "Person":
        click.echo(f"is_owner       : {e.is_owner}")
    click.echo(f"canonical_name : {e.canonical_name}")
    click.echo(f"atom_count     : {e.atom_count}")
    click.echo(f"created_at     : {e.created_at.isoformat()}")
    click.echo(f"last_promoted  : {e.last_promoted_at.isoformat() if e.last_promoted_at else '-'}")
    click.echo("")
    click.echo(f"aliases ({len(aliases)}):")
    for al in aliases:
        click.echo(f"  - {al.alias!r} (by {al.created_by})")
    click.echo("")
    click.echo(f"atoms ({len(atoms)}):")
    for a in atoms:
        flag = " DEPR" if a.deprecated_at else "     "
        click.echo(f"  - {a.id[:8]}{flag}  [{a.importance:6s}]  {a.assertion[:80]}")


@entity_group.command("dream")
@click.option("--limit", default=20, show_default=True, type=click.IntRange(min=1))
@click.option(
    "--review-conflicts",
    is_flag=True,
    help="Inspect up to 100 recorded conflicts instead of running the entity audit. No models or automatic approval.",
)
@click.option(
    "--candidate-id",
    "candidate_ids",
    multiple=True,
    metavar="ID",
    help="With --review-conflicts, select a candidate by ID. Repeat up to --limit times. Defaults to recent conflicts.",
)
@click.pass_context
def dream_cmd(ctx: click.Context, limit: int, review_conflicts: bool, candidate_ids: tuple[str, ...]) -> None:
    """Audit live atoms. Inspect findings with journal list --action entity_review.

    Conflict review reports IDs and reason codes only. It does not change
    candidates, facts, cursors or journal entries. Standard database
    initialization and migrations still run when opening the store.
    """
    if review_conflicts:
        _inspect_conflicts(ctx, limit, candidate_ids)
        return
    if candidate_ids:
        raise click.UsageError("--candidate-id requires --review-conflicts.")
    from octop_memory.pipeline.lifecycle.dreaming import run_entity_dreaming

    scanned = run_entity_dreaming(get_memory(ctx), limit=limit)
    click.echo(json.dumps({"atoms_scanned": scanned}) if ctx.obj.get("output_json") else f"Reviewed {scanned} atoms.")


def _inspect_conflicts(ctx: click.Context, limit: int, candidate_ids: tuple[str, ...]) -> None:
    from octop_memory.pipeline.lifecycle.conflict_review import review_conflicts
    from octop_memory.storage.driver_errors import REPORTABLE_ERRORS

    if limit > 100:
        raise click.UsageError("--review-conflicts requires --limit between 1 and 100.")
    if len(candidate_ids) > limit or any(not key.strip() for key in candidate_ids):
        raise click.UsageError("Supply at most --limit nonempty candidate IDs.")
    if ctx.obj["backend"] == "sqlite" and not Path(ctx.obj["db"]).expanduser().is_file():
        raise click.ClickException("Conflict review requires an existing SQLite database.")

    # Use the normal host configuration without opening an embedding provider or index.
    try:
        with (
            click.Context(ctx.command, parent=ctx, obj={**ctx.obj, "embedding": None}) as review_ctx,
            closing(get_memory(review_ctx)) as memory,
        ):
            rows = review_conflicts(memory, candidate_ids=candidate_ids or None, limit=limit)
    except REPORTABLE_ERRORS as exc:
        # Driver and validation errors may contain source text or credentials.
        raise click.ClickException("Conflict review failed. Check database access and schema compatibility.") from exc
    if ctx.obj.get("output_json"):
        click.echo(json.dumps([asdict(row) for row in rows], indent=2))
        return
    if not rows:
        click.echo("No matching conflict candidates.")
    for row in rows:
        # Escape control characters in imported identifiers.
        identifier = json.dumps(row.candidate_id)[1:-1]
        click.echo(f"{identifier}  {row.verdict}  {row.reason}")
