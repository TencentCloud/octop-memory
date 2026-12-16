"""Benchmark and verify checkpoint growth under realistic LangGraph workloads.

Usage:
    python -m evals.checkpoint_growth.run --turns 40 --prune-every 5
    python -m evals.checkpoint_growth.run --backend postgres --postgres-dsn "$TEST_POSTGRES_DSN"
    python -m evals.checkpoint_growth.run --json
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import tempfile
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Annotated, Any, TypedDict

from langchain_core.messages import AIMessage, HumanMessage
from langgraph.channels.delta import DeltaChannel
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import _messages_delta_reducer

from octop_memory.application.checkpoint_maintenance import read_checkpoint_messages
from octop_memory.core import Memory
from octop_memory.pipeline.lifecycle.checkpoint_gc import prune_checkpoints
from octop_memory.pipeline.lifecycle.maintenance import maybe_truncate_wal
from octop_memory.pipeline.lifecycle.vacuum import nudge_vacuum
from octop_memory.storage.backends.sqlite_checkpoint import CompactSqliteSaver
from octop_memory.storage.backends.sqlite_checkpoint_maintenance import collect_unused_blobs


@dataclass
class TurnSample:
    turn: int
    total_bytes: int
    root_checkpoints: int
    subgraph_checkpoints: int
    writes: int
    blobs: int
    blob_bytes: int
    replay_ok: bool


@dataclass
class ScenarioResult:
    name: str
    backend: str
    turns: int
    elapsed_seconds: float
    samples: list[TurnSample] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def growth_controlled(self) -> bool:
        if len(self.samples) < 2:
            return True
        last = self.samples[-1]
        return last.root_checkpoints <= 1 and last.subgraph_checkpoints == 0 and last.replay_ok


def _build_graph(memory: Memory) -> tuple[Any, DeltaChannel[list[Any]]]:
    """Build a realistic graph with DeltaChannel messages, large state channels, and a task subgraph."""
    messages_channel: DeltaChannel[list[Any]] = DeltaChannel(_messages_delta_reducer, list, snapshot_frequency=100)

    SubState = TypedDict(  # noqa: UP013
        "SubState",
        {
            "messages": Annotated[list[Any], messages_channel],
            "last_sub_result": str,
        },
    )

    def sub_step(state: Any) -> dict[str, Any]:
        last_msg = state["messages"][-1].content
        return {"last_sub_result": f"subagent-output:{last_msg}:{'x' * 1024}"}

    subgraph = (
        StateGraph(SubState)
        .add_node("sub_step", sub_step)
        .add_edge(START, "sub_step")
        .add_edge("sub_step", END)
        .compile()
    )

    RootState = TypedDict(  # noqa: UP013
        "RootState",
        {
            "messages": Annotated[list[Any], messages_channel],
            "skills_metadata": str,
            "memory_contents": str,
            "last_sub_result": str,
        },
    )

    def final_reply(state: Any) -> dict[str, Any]:
        turn_text = str(state["messages"][-1].content)
        reply = f"reply-for-{turn_text} ({len(state.get('last_sub_result', ''))}B sub)"
        return {"messages": [AIMessage(content=reply, id=f"ai-{uuid.uuid4().hex[:8]}")]}

    app = (
        StateGraph(RootState)
        .add_node("subagent", subgraph)
        .add_node("final_reply", final_reply)
        .add_edge(START, "subagent")
        .add_edge("subagent", "final_reply")
        .add_edge("final_reply", END)
        .compile(checkpointer=memory)
    )
    return app, messages_channel


def _sqlite_metrics(db_path: Path, thread_id: str) -> tuple[int, int, int, int, int, int]:
    total_bytes = 0
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{db_path}{suffix}")
        if candidate.is_file():
            total_bytes += candidate.stat().st_size
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        root_cp = int(
            conn.execute(
                "SELECT COUNT(*) FROM checkpoints WHERE thread_id = ? AND checkpoint_ns = ''",
                (thread_id,),
            ).fetchone()[0]
        )
        sub_cp = int(
            conn.execute(
                "SELECT COUNT(*) FROM checkpoints WHERE thread_id = ? AND checkpoint_ns != ''",
                (thread_id,),
            ).fetchone()[0]
        )
        writes = int(
            conn.execute(
                "SELECT COUNT(*) FROM writes WHERE thread_id = ?",
                (thread_id,),
            ).fetchone()[0]
        )
        blob_table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='hm_checkpoint_blobs'"
        ).fetchone()
        if blob_table:
            blobs, blob_bytes = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(LENGTH(value)), 0) FROM hm_checkpoint_blobs"
            ).fetchone()
        else:
            blobs, blob_bytes = 0, 0
    finally:
        conn.close()
    return total_bytes, root_cp, sub_cp, writes, int(blobs), int(blob_bytes)


def _postgres_metrics(dsn: str, thread_id: str) -> tuple[int, int, int, int, int, int]:
    import psycopg

    with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT COALESCE(pg_total_relation_size('public.checkpoints'), 0)"
            " + COALESCE(pg_total_relation_size('public.checkpoint_writes'), 0)"
            " + COALESCE(pg_total_relation_size('public.checkpoint_blobs'), 0)"
        )
        total_bytes = int(cur.fetchone()[0])
        cur.execute(
            "SELECT COUNT(*) FROM checkpoints WHERE thread_id = %s AND checkpoint_ns = ''",
            (thread_id,),
        )
        root_cp = int(cur.fetchone()[0])
        cur.execute(
            "SELECT COUNT(*) FROM checkpoints WHERE thread_id = %s AND checkpoint_ns != ''",
            (thread_id,),
        )
        sub_cp = int(cur.fetchone()[0])
        cur.execute("SELECT COUNT(*) FROM checkpoint_writes WHERE thread_id = %s", (thread_id,))
        writes = int(cur.fetchone()[0])
        cur.execute(
            "SELECT COUNT(*), COALESCE(SUM(octet_length(blob)), 0) FROM checkpoint_blobs WHERE thread_id = %s",
            (thread_id,),
        )
        row = cur.fetchone()
        blobs, blob_bytes = int(row[0]), int(row[1])
    return total_bytes, root_cp, sub_cp, writes, blobs, blob_bytes


def _verify_replay(
    memory: Memory,
    app: Any,
    thread_id: str,
    messages_channel: DeltaChannel[list[Any]],
    expected_msg_count: int,
) -> bool:
    config = {"configurable": {"thread_id": thread_id}}
    state_msgs = app.get_state(config).values.get("messages", [])
    if len(state_msgs) != expected_msg_count:
        return False
    if isinstance(memory._checkpointer, CompactSqliteSaver):
        read_msgs = read_checkpoint_messages(memory._checkpointer, thread_id, messages_channel=messages_channel)
        if len(read_msgs) != expected_msg_count:
            return False
    return True


def run_sqlite_scenario(
    *,
    name: str,
    turns: int,
    prune_every: int,
    enable_prune: bool,
    churn_memory_every: int = 0,
    run_offline_blob_gc_at_end: bool = False,
) -> ScenarioResult:
    started = time.monotonic()
    sample_points = sorted({max(1, turns // 4), max(1, turns // 2), max(1, (3 * turns) // 4), turns})
    skills_blob = "skill-catalog:" + ("S" * 20_000)
    memory_blob_base = "memory-doc:" + ("M" * 12_000)
    thread_id = f"eval-{name}-{uuid.uuid4().hex[:8]}"
    samples: list[TurnSample] = []
    extra: dict[str, Any] = {}

    with tempfile.TemporaryDirectory(prefix=f"octop-eval-{name}-") as tmpdir:
        db_path = Path(tmpdir) / "memory.db"
        memory = Memory(namespace="eval", backend="sqlite", backend_config={"db_path": str(db_path)})
        try:
            app, messages_channel = _build_graph(memory)
            config = {"configurable": {"thread_id": thread_id}}
            for turn in range(1, turns + 1):
                mem_val = (
                    f"{memory_blob_base}-rev-{turn // churn_memory_every}"
                    if churn_memory_every > 0
                    else memory_blob_base
                )
                with memory.checkpoint_activity(thread_id):
                    app.invoke(
                        {
                            "messages": [HumanMessage(content=f"user-turn-{turn}", id=f"u-{turn}")],
                            "skills_metadata": skills_blob,
                            "memory_contents": mem_val,
                            "last_sub_result": "",
                        },
                        config,
                    )
                if enable_prune and (turn % prune_every == 0 or turn == turns):
                    with memory.checkpoint_maintenance(thread_id) as acquired:
                        if acquired:
                            prune_checkpoints(
                                memory,
                                keep_last=1,
                                thread_id=thread_id,
                                drop_subgraph_streams=True,
                                skip_pending=True,
                                messages_channel=messages_channel,
                            )
                    nudge_vacuum(memory, pages=5000)
                    maybe_truncate_wal(memory, min_wal_bytes=1)

                if turn in sample_points:
                    total_bytes, root_cp, sub_cp, writes, blobs, blob_bytes = _sqlite_metrics(db_path, thread_id)
                    replay_ok = _verify_replay(memory, app, thread_id, messages_channel, turn * 2)
                    samples.append(
                        TurnSample(
                            turn=turn,
                            total_bytes=total_bytes,
                            root_checkpoints=root_cp,
                            subgraph_checkpoints=sub_cp,
                            writes=writes,
                            blobs=blobs,
                            blob_bytes=blob_bytes,
                            replay_ok=replay_ok,
                        )
                    )

            if run_offline_blob_gc_at_end and isinstance(memory._checkpointer, CompactSqliteSaver):
                deleted_blobs = collect_unused_blobs(memory._checkpointer)
                nudge_vacuum(memory, pages=5000)
                maybe_truncate_wal(memory, min_wal_bytes=1)
                after_bytes, _, _, _, after_blobs, after_blob_bytes = _sqlite_metrics(db_path, thread_id)
                extra["offline_blob_gc"] = {
                    "blobs_deleted": deleted_blobs,
                    "blobs_after": after_blobs,
                    "blob_bytes_after": after_blob_bytes,
                    "total_bytes_after": after_bytes,
                }
        finally:
            memory.close()

    return ScenarioResult(
        name=name,
        backend="sqlite",
        turns=turns,
        elapsed_seconds=round(time.monotonic() - started, 3),
        samples=samples,
        extra=extra,
    )


def run_sqlite_guard_check() -> dict[str, Any]:
    """Verify cooperative guard prevents concurrent maintenance while a turn is active."""
    with tempfile.TemporaryDirectory(prefix="octop-eval-guard-") as tmpdir:
        db_path = Path(tmpdir) / "memory.db"
        memory = Memory(namespace="eval", backend="sqlite", backend_config={"db_path": str(db_path)})
        tid = "guard-thread"
        results: dict[str, Any] = {}
        try:
            entered = threading.Event()
            release = threading.Event()

            def active_turn() -> None:
                with memory.checkpoint_activity(tid):
                    entered.set()
                    release.wait(timeout=5)

            worker = threading.Thread(target=active_turn)
            worker.start()
            entered.wait(timeout=5)
            with memory.checkpoint_maintenance(tid) as acquired_during_turn:
                results["maintenance_blocked_during_turn"] = not acquired_during_turn
            release.set()
            worker.join(timeout=5)
            with memory.checkpoint_maintenance(tid) as acquired_after_turn:
                results["maintenance_allowed_after_turn"] = bool(acquired_after_turn)
        finally:
            memory.close()
    return results


def run_postgres_scenario(
    *,
    dsn: str,
    turns: int,
    prune_every: int,
    enable_prune: bool,
) -> ScenarioResult:
    started = time.monotonic()
    name = "pg_coordinated_keep_one" if enable_prune else "pg_unpruned_baseline"
    sample_points = sorted({max(1, turns // 4), max(1, turns // 2), max(1, (3 * turns) // 4), turns})
    skills_blob = "skill-catalog:" + ("S" * 20_000)
    memory_blob = "memory-doc:" + ("M" * 12_000)
    thread_id = f"eval-{name}-{uuid.uuid4().hex[:8]}"
    samples: list[TurnSample] = []

    memory = Memory(
        namespace=f"eval_{uuid.uuid4().hex[:8]}",
        backend="postgres",
        backend_config={"dsn": dsn},
    )
    try:
        app, messages_channel = _build_graph(memory)
        config = {"configurable": {"thread_id": thread_id}}
        for turn in range(1, turns + 1):
            with memory.checkpoint_activity(thread_id):
                app.invoke(
                    {
                        "messages": [HumanMessage(content=f"user-turn-{turn}", id=f"u-{turn}")],
                        "skills_metadata": skills_blob,
                        "memory_contents": memory_blob,
                        "last_sub_result": "",
                    },
                    config,
                )
            if enable_prune and (turn % prune_every == 0 or turn == turns):
                with memory.checkpoint_maintenance(thread_id) as acquired:
                    if acquired:
                        prune_checkpoints(
                            memory,
                            keep_last=1,
                            thread_id=thread_id,
                            drop_subgraph_streams=True,
                            skip_pending=True,
                            offline=True,
                            messages_channel=messages_channel,
                        )
                nudge_vacuum(memory)

            if turn in sample_points:
                total_bytes, root_cp, sub_cp, writes, blobs, blob_bytes = _postgres_metrics(dsn, thread_id)
                replay_ok = _verify_replay(memory, app, thread_id, messages_channel, turn * 2)
                samples.append(
                    TurnSample(
                        turn=turn,
                        total_bytes=total_bytes,
                        root_checkpoints=root_cp,
                        subgraph_checkpoints=sub_cp,
                        writes=writes,
                        blobs=blobs,
                        blob_bytes=blob_bytes,
                        replay_ok=replay_ok,
                    )
                )
    finally:
        memory.close()

    return ScenarioResult(
        name=name,
        backend="postgres",
        turns=turns,
        elapsed_seconds=round(time.monotonic() - started, 3),
        samples=samples,
    )


def _format_kb(num_bytes: int) -> str:
    return f"{num_bytes / 1024:.1f} KiB"


def _print_report(results: list[ScenarioResult], guard: dict[str, Any] | None) -> None:
    print("\n=== Octop-Memory Checkpoint Growth Eval ===\n")
    for res in results:
        status = "BOUNDED" if res.growth_controlled else "GROWING"
        print(f"[{res.backend.upper()}] {res.name} ({res.turns} turns, {res.elapsed_seconds}s) -> {status}")
        print(
            f"  {'Turn':>4} | {'Disk/Rel':>10} | {'Root CP':>7} | {'Sub CP':>6} | "
            f"{'Writes':>6} | {'Blobs':>5} | {'Blob Size':>10} | {'Replay':>6}"
        )
        print("  " + "-" * 74)
        for s in res.samples:
            print(
                f"  {s.turn:>4} | {_format_kb(s.total_bytes):>10} | {s.root_checkpoints:>7} | "
                f"{s.subgraph_checkpoints:>6} | {s.writes:>6} | {s.blobs:>5} | "
                f"{_format_kb(s.blob_bytes):>10} | {'OK' if s.replay_ok else 'FAIL':>6}"
            )
        if "offline_blob_gc" in res.extra:
            gc = res.extra["offline_blob_gc"]
            print(
                f"  -> After collect_unused_blobs(): deleted={gc['blobs_deleted']}, "
                f"blobs={gc['blobs_after']} ({_format_kb(gc['blob_bytes_after'])}), "
                f"disk={_format_kb(gc['total_bytes_after'])}"
            )
        print()
    if guard is not None:
        print(f"[GUARD] Cooperative lock check: {guard}\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate octop-memory checkpoint growth.")
    parser.add_argument("--turns", type=int, default=40, help="Number of conversation turns per scenario.")
    parser.add_argument("--prune-every", type=int, default=5, help="Run maintenance every N turns.")
    parser.add_argument(
        "--backend",
        choices=("sqlite", "postgres", "all"),
        default="sqlite",
        help="Target backend(s) to evaluate.",
    )
    parser.add_argument(
        "--postgres-dsn",
        default=os.environ.get("TEST_POSTGRES_DSN", ""),
        help="PostgreSQL DSN (defaults to $TEST_POSTGRES_DSN).",
    )
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")
    args = parser.parse_args()

    results: list[ScenarioResult] = []
    guard: dict[str, Any] | None = None

    if args.backend in ("sqlite", "all"):
        results.append(
            run_sqlite_scenario(
                name="sqlite_unpruned_baseline",
                turns=args.turns,
                prune_every=args.prune_every,
                enable_prune=False,
            )
        )
        results.append(
            run_sqlite_scenario(
                name="sqlite_coordinated_keep_one_with_subgraphs",
                turns=args.turns,
                prune_every=args.prune_every,
                enable_prune=True,
            )
        )
        results.append(
            run_sqlite_scenario(
                name="sqlite_blob_churn_online_vs_offline",
                turns=args.turns,
                prune_every=args.prune_every,
                enable_prune=True,
                churn_memory_every=2,
                run_offline_blob_gc_at_end=True,
            )
        )
        guard = run_sqlite_guard_check()

    if args.backend in ("postgres", "all"):
        if not args.postgres_dsn:
            raise SystemExit("PostgreSQL eval requires --postgres-dsn or TEST_POSTGRES_DSN.")
        results.append(
            run_postgres_scenario(
                dsn=args.postgres_dsn,
                turns=args.turns,
                prune_every=args.prune_every,
                enable_prune=False,
            )
        )
        results.append(
            run_postgres_scenario(
                dsn=args.postgres_dsn,
                turns=args.turns,
                prune_every=args.prune_every,
                enable_prune=True,
            )
        )

    if args.as_json:
        print(
            json.dumps(
                {
                    "results": [{**asdict(r), "growth_controlled": r.growth_controlled} for r in results],
                    "guard": guard,
                },
                indent=2,
            )
        )
    else:
        _print_report(results, guard)


if __name__ == "__main__":
    main()
