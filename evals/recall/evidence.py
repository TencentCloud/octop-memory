"""Offline evidence diagnostics over prepared cases, without an extractor or QA judge."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import platform
import sqlite3
import statistics
import tempfile
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import octop_memory
from octop_memory import Memory, MemoryService
from octop_memory.types import RawEvent


def probe(service: MemoryService, query: str, expected: set[str], sources: dict[str, str]) -> dict[str, Any]:
    start = time.perf_counter()
    result = service.search(query, max_results=5, corpus="memory")
    elapsed = time.perf_counter() - start
    # A session may occupy several snippet slots. Never count it twice toward coverage.
    hits = [sources[s["source_id"]] for s in result["hits"]]
    rank = next((i for i, hit in enumerate(hits, 1) if hit in expected), None)
    return {
        # Outside the timed region. Keep order and every public field without exporting conversations.
        "response_sha256": hashlib.sha256(json.dumps(result, sort_keys=True, ensure_ascii=False).encode()).hexdigest(),
        "rank": rank,
        "coverage": len(expected.intersection(hits)) / len(expected) if expected else None,
        "returned": len(hits),
        "extra": sum(h not in expected for h in hits),
        "ms": round(elapsed * 1000, 3),
    }


def replay(unit: dict[str, Any], *, by_session: bool) -> Iterator[tuple[str, dict[str, Any]]]:
    """Use one fresh SQLite namespace per history. Add only turns visible before the question."""
    with tempfile.TemporaryDirectory() as directory:
        memory = Memory(namespace="evidence", backend_config={"db_path": str(Path(directory) / "unit.sqlite")})
        try:
            yield from replay_sessions(memory, unit, by_session=by_session)
        finally:
            memory.close()


def replay_sessions(memory: Memory, unit: dict[str, Any], *, by_session: bool) -> Iterator[tuple[str, dict[str, Any]]]:
    service = MemoryService(memory)
    sources: dict[str, str] = {}
    for session in unit["sessions"]:
        batch = []
        for msg in session["dialogue"]:
            turn = msg["id"]
            if turn in sources:
                raise ValueError("duplicate turn id")
            sources[turn] = session["id"] if by_session else turn
            stamp = datetime.fromisoformat(msg["timestamp"])
            batch.append(
                RawEvent(
                    id=turn,
                    host="eval",
                    session_id=session["id"],
                    thread_id=None,
                    user=None,
                    timestamp=stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC),
                    event_type="user_message" if msg["role"] == "user" else "assistant_message",
                    content=msg["content"],
                )
            )
        memory.add_raw_batch(batch)
        for q in session["questions"]:
            refs = set(q["evidence"])
            if refs and q.get("abstain"):
                raise ValueError("abstentions must have no evidence")
            if refs.difference(sources.values()):
                raise ValueError("evidence outside visible history")
            row = probe(service, q["question"], refs, sources)
            if not refs and not q.get("abstain"):
                row["unlabeled"] = True
            row["kind"] = str(q.get("kind", "unknown"))
            yield f"{unit['user']}/{q['id']}", row


def summarize(rows: dict[str, dict[str, Any]]) -> dict[str, Any]:
    if not rows:
        raise ValueError("no evaluation questions")
    positive = [r for r in rows.values() if r["coverage"] is not None]
    negative = [r for r in rows.values() if r["coverage"] is None and not r.get("unlabeled")]
    times = sorted(r["ms"] for r in rows.values())
    return {
        "positive": len(positive),
        "hit_rate@5": sum(r["rank"] is not None for r in positive) / len(positive) if positive else None,
        "hit@1": sum(r["rank"] == 1 for r in positive),
        "hit@5": sum(r["rank"] is not None for r in positive),
        "all@5": sum(r["coverage"] == 1 for r in positive),
        "coverage": statistics.mean(r["coverage"] for r in positive) if positive else None,
        "mrr@5": statistics.mean(1 / r["rank"] if r["rank"] else 0 for r in positive) if positive else None,
        "negative": len(negative),
        "unlabeled": len(rows) - len(positive) - len(negative),
        "nonempty_negative": sum(bool(r["returned"]) for r in negative),
        "p50_ms": statistics.median(times),
        "p95_ms": times[math.ceil(len(times) * 0.95) - 1],
    }


def compare(report: dict[str, Any], previous: dict[str, Any]) -> dict[str, list[str]]:
    if report["spec"] != previous["spec"] or report["rows"].keys() != previous["rows"].keys():
        raise ValueError("incompatible run spec or questions")
    flips: dict[str, list[str]] = {"gained": [], "lost": []}
    for key, row in report["rows"].items():
        old = previous["rows"][key]
        if row["coverage"] is None:
            continue
        if bool(row["rank"]) != bool(old["rank"]):
            flips["gained" if row["rank"] else "lost"].append(key)
    return flips


def environment() -> dict[str, str]:
    # Hash the imported implementation. Two source trees can report the same distribution version.
    root = Path(octop_memory.__file__).parent
    code = hashlib.sha256()
    for path in sorted(root.rglob("*.py")):
        code.update(path.relative_to(root).as_posix().encode())
        code.update(hashlib.sha256(path.read_bytes()).digest())
    return {"code_sha256": code.hexdigest(), "python": platform.python_version(), "sqlite": sqlite3.sqlite_version}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dataset", choices=("locomo", "longmemeval-s", "beam", "timlmembench"))
    parser.add_argument("--prepared", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument(
        "--require-identical", action="store_true", help="fail if any ordered search response differs from --baseline"
    )
    args = parser.parse_args()
    if args.require_identical and not args.baseline:
        parser.error("--require-identical needs --baseline")
    if args.out.exists():
        parser.error("choose a new output path")
    digest = hashlib.sha256()
    rows = {}
    with (args.prepared / args.dataset / "cases.jsonl").open("rb") as stream:
        for line in stream:
            digest.update(line)
            for key, row in replay(json.loads(line), by_session=args.dataset == "longmemeval-s"):
                if key in rows:
                    raise ValueError("duplicate question id")
                rows[key] = row
    spec = {"dataset": args.dataset, "sha256": digest.hexdigest(), "k": 5, "mode": "raw-turns-v1"}
    groups = sorted({row["kind"] for row in rows.values()})
    by_kind = {kind: summarize({k: v for k, v in rows.items() if v["kind"] == kind}) for kind in groups}
    report = {"spec": spec, "environment": environment(), "summary": summarize(rows), "by_kind": by_kind, "rows": rows}
    if args.baseline:
        previous = json.loads(args.baseline.read_text())
        report["flips"] = compare(report, previous)
        report["baseline"] = {"summary": previous["summary"], "environment": previous["environment"]}
        print({k: len(v) for k, v in report["flips"].items()})
        if args.require_identical:
            if any("response_sha256" not in row for row in previous["rows"].values()):
                parser.error("baseline has no response fingerprints, replay it with the same runner")
            changed = [
                key for key, row in rows.items() if row["response_sha256"] != previous["rows"][key]["response_sha256"]
            ]
            report["changed_responses"] = changed
    with args.out.open("x") as out:
        json.dump(report, out, indent=2)
    print(spec, report["summary"])
    if report.get("changed_responses"):
        raise SystemExit(f"{len(changed)} search responses changed, see {args.out}")


if __name__ == "__main__":
    main()
