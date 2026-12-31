"""On-demand Codex review worker. Persist only turn metadata, never prompts or tokens."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import urllib.request
from contextlib import closing
from datetime import datetime
from pathlib import Path

# The hook runs with -I. Only import siblings from this installed adapter.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import octop_ingest as ingest
from codex_review import ReviewError, review
from transcript import UTC

CONFIG = Path(__file__).resolve().parents[1] / "config.json"
STATE = "octop-transcript-state.json"
EVENT_ID = re.compile(r"evt_[0-9a-f]{12}")
OPENER = urllib.request.build_opener(ingest._NoReviewRedirect())


def _log(root, message):
    with (root / "octop-hook.log").open("a", encoding="utf-8") as stream:
        print(f"[{datetime.now(UTC).isoformat()}] codex-background: {message}", file=stream)


def _settings(identity):
    cfg = ingest._config(str(CONFIG))
    key = [cfg.get(k) for k in ("url", "token", "tokenHeader", "codexBackgroundModel", "codexBackgroundBin")]
    key[2] = key[2] or "Authorization"
    digest = hashlib.sha256(json.dumps(key, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
    if (
        identity != digest
        or not all(key)
        or cfg.get("readOnly")
        or cfg.get("codexPanelSync")
        or cfg.get("codexExtraction") != "codex-background"
    ):
        raise ReviewError("settings_changed")
    return cfg


def _call(identity, name, **arguments):
    # An in-flight model may outlive an uninstall, a read-only switch or a token rotation.
    cfg = _settings(identity)
    status, body = ingest._post_with_opener(
        OPENER.open,
        cfg["url"].rstrip("/") + "/",
        ingest._headers(cfg),
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
        timeout=30,
    )
    result = body.get("result") if isinstance(body, dict) else None
    if (
        status != 200
        or not isinstance(result, dict)
        or body.get("jsonrpc") != "2.0"
        or type(body.get("id")) is not int
        or body["id"] != 1
        or "method" in body
        or "error" in body
        or result.get("isError")
        or not isinstance(result.get("structuredContent"), dict)
    ):
        raise ReviewError(name + "_failed")
    return result["structuredContent"]


def _state(root):
    try:
        return json.loads((root / STATE).read_bytes())
    except FileNotFoundError:
        return {}


def _ack(root, job):
    state = _state(root)
    previous = state.get(job["sid"], {})
    if previous and (previous["path"] != job["path"] or previous["offset"] >= job["end"]):
        return
    state[job["sid"]] = {"path": job["path"], "offset": job["end"]}
    with tempfile.NamedTemporaryFile(dir=root, delete=False, mode="w") as out:
        json.dump(state, out)
    os.replace(out.name, root / STATE)


def _settle(path):
    if os.environ.get("OCTOP_CAPTURE_SYNC") == "1":
        return
    time.sleep(int(os.environ.get("OCTOP_CAPTURE_DELAY_MS", "3000")) / 1000)
    deadline = time.monotonic() + int(os.environ.get("OCTOP_CAPTURE_MAX_WAIT_MS", "20000")) / 1000
    size = path.stat().st_size
    while time.monotonic() < deadline:
        time.sleep(max(0.01, int(os.environ.get("OCTOP_CAPTURE_POLL_MS", "1000")) / 1000))
        current = path.stat().st_size
        if current == size:
            break
        size = current


def _turn(job):
    """Read complete records only for this Stop, even if the next turn has already started."""
    path = Path(job["path"])
    _settle(path)
    start = None
    with path.open("rb") as stream:
        stream.seek(job["floor"])
        end = stream.tell()
        for line in stream:
            if not line.endswith(b"\n"):
                # A partial answer must not be permanently acknowledged as complete.
                raise ReviewError("turn_incomplete")
            if b'"turn_context"' in line or b'"task_started"' in line:
                try:
                    record = json.loads(line)
                except ValueError:
                    record = None
                payload = record.get("payload") if isinstance(record, dict) else None
                if isinstance(payload, dict) and (
                    record.get("type") == "turn_context"
                    or (record.get("type") == "event_msg" and payload.get("type") == "task_started")
                ):
                    if payload.get("turn_id") == job["turn"]:
                        if start is None:
                            start = end
                    elif start is not None and payload.get("turn_id"):
                        break
            end += len(line)
        if start is None:
            raise ReviewError("turn_missing")
        stream.seek(start)
        raw = stream.read(end - start)
    if len(raw) != end - start:
        raise ReviewError("transcript_changed")
    events = ingest._PARSERS["codex"](raw.decode("utf-8", "replace")).events
    model = _settings(job["identity"])["codexBackgroundModel"]
    entries, _ = ingest._event_entries(events, ingest._record_spans(raw), start, job["turn"], model)
    return [item for item, _ in entries if item["payload"].get("turn_id") == job["turn"]], end


def _batches(events):
    # Leave room for the RPC envelope within the server's 4 MiB request cap.
    limit = min(200, ingest._batch_size())
    batch, size = [], 0
    for event in events:
        length = len(json.dumps(event)) + 2
        if batch and (len(batch) >= limit or size + length > 3_900_000):
            yield batch
            batch, size = [], 0
        batch.append(event)
        size += length
    if batch:
        yield batch


def _capture(job, session):
    events, end = _turn(job)
    if not events:
        raise ReviewError("turn_empty")
    ids = []
    for batch in _batches(events):
        result = _call(
            job["identity"],
            "memory_capture",
            events=batch,
            session_id=session,
            source="codex",
            extract=False,
            evidence_for_turn=job["turn"],
        )
        evidence = result.get("user_event_ids")
        accepted = result.get("accepted")
        if (
            type(accepted) is not int
            or not 0 <= accepted <= len(batch)
            or result.get("session_id", session) != session
            or not isinstance(evidence, list)
            or any(not isinstance(i, str) or not EVENT_ID.fullmatch(i) for i in evidence)
        ):
            raise ReviewError("capture_receipt")
        ids.extend(evidence)
    return list(dict.fromkeys(ids))[-4:], end


def _classify(job, session, ids):
    identity = job["identity"]
    related = _call(identity, "memory_codex_related", event_ids=ids)
    messages = {}
    day = datetime.fromtimestamp(job["created"], UTC).date()
    for event_id in ids:
        data = _call(identity, "memory_get", path=f"raw/{day}/{event_id}.md", lines=500)
        metadata = data.get("metadata", {})
        if (
            metadata.get("id") != event_id
            or metadata.get("session_id") != session
            or metadata.get("event_type") != "user_message"
        ):
            raise ReviewError("wrong_evidence")
        text = data["content"].partition("\n---\n\n")[2].rstrip("\n")
        if not text:
            raise ReviewError("empty_evidence")
        if not data.get("truncated"):
            messages[event_id] = text
    cfg = _settings(identity)
    model = cfg["codexBackgroundModel"]
    facts = review(binary=cfg["codexBackgroundBin"], model=model, messages=messages, related=related)
    if not facts:
        return 0
    result = _call(identity, "memory_propose", facts=facts, review_model=model)
    if not isinstance(result.get("candidate_ids"), list):
        raise ReviewError("proposal_receipt")
    return len(result["candidate_ids"])


def _process(db, root, job):
    """Checkpoint before moving the capture cursor and before sending the final receipt."""
    session = "codex:" + job["sid"]
    key = job["rowid"]
    if job["ids"] is None:
        ids, end = _capture(job, session)
        job.update(ids=json.dumps(ids), end=end)
        db.execute("UPDATE jobs SET ids=?, end=? WHERE rowid=?", (job["ids"], end, key))
    _settings(job["identity"])
    _ack(root, job)
    ids = json.loads(job["ids"])
    if job["count"] is None:
        job["count"] = _classify(job, session, ids) if ids else 0
        db.execute("UPDATE jobs SET count=? WHERE rowid=?", (job["count"], key))
    if ids:
        result = _call(
            job["identity"],
            "memory_capture",
            source="codex",
            session_id=session,
            extract=False,
            completed_review_turn=job["turn"],
        )
        if type(result.get("accepted")) is not int or result["accepted"] != 0:
            raise ReviewError("completion_receipt")
    db.execute("UPDATE jobs SET done=1 WHERE rowid=?", (key,))
    _log(root, f"completed evidence={len(ids)} candidates={job['count']}")


def _drain(db, root, identity):
    # The OS releases this lock if the worker dies. Other Stops can still
    # enqueue while the classifier runs. A later Stop resumes unfinished work.
    with (root / "octop-codex-background.lock").open("a+b") as lock:
        if os.name == "nt":
            import errno
            import msvcrt

            # LK_LOCK times out after ten seconds, shorter than one model call.
            while True:
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EDEADLK, errno.EAGAIN):
                        raise
                    time.sleep(0.25)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX)
        jobs = db.execute(
            "SELECT rowid, * FROM jobs WHERE identity=? AND done=0 AND attempts<4 ORDER BY rowid", (identity,)
        ).fetchall()
        for row in jobs:
            _settings(identity)
            try:
                _process(db, root, dict(row))
            except Exception as exc:
                # Never log an exception body, CLI input, token or RPC response.
                code = str(exc) if isinstance(exc, ReviewError) else type(exc).__name__
                db.execute("UPDATE jobs SET attempts=attempts+1 WHERE rowid=?", (row["rowid"],))
                state = "pending" if row["attempts"] < 3 else "abandoned"
                _log(root, f"{state} attempt={row['attempts'] + 1} error={code}")


def main(root, identity, sid, turn, path, floor):
    root = Path(root)
    _settings(identity)
    if not Path(path).is_absolute() or (Path(path).exists() and not Path(path).is_file()):
        raise ReviewError("invalid_rollout")
    prior = _state(root).get(sid, {})
    if prior and (prior["path"] != path or int(floor) > prior["offset"]):
        raise ReviewError("rollout_changed")
    with closing(sqlite3.connect(root / "octop-codex-background.sqlite3", isolation_level=None, timeout=10)) as db:
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS jobs (
            identity TEXT, sid TEXT, turn TEXT, path TEXT, floor INTEGER, created REAL,
            ids TEXT, end INTEGER, count INTEGER, attempts INTEGER DEFAULT 0, done INTEGER DEFAULT 0,
            UNIQUE(identity, sid, turn))""")
        now = time.time()
        db.execute("DELETE FROM jobs WHERE created<?", (now - 7 * 86400,))
        db.execute(
            "INSERT OR IGNORE INTO jobs(identity, sid, turn, path, floor, created) VALUES(?,?,?,?,?,?)",
            (identity, sid, turn, path, int(floor), now),
        )
        _drain(db, root, identity)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        main(*sys.argv[1:])
    except Exception as exc:
        _log(Path(sys.argv[1]), "worker unavailable: " + type(exc).__name__)
        sys.exit(1)
