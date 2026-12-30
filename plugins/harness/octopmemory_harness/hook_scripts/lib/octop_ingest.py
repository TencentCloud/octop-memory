#!/usr/bin/env python3
"""Parse a terminal transcript locally and upload it as ``memory_capture`` events.

The MCP server no longer parses transcripts: the client does it and sends the
already-typed events, so redaction / echo protection / role filters run once on the
server through ``MemoryRuntime.capture``.

Called by the hook transport (``octop-memory-client.mjs``) for every host; reads the
hook's ``config.json`` for endpoint and token and prints one JSON line on stdout.
"""

from __future__ import annotations

import argparse
import hashlib
import tempfile
import json
import re
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from transcript import _PARSERS, SESSION_PREFIXES  # noqa: E402

BATCH_ENV = "OCTOP_INGEST_BATCH_SIZE"
DEFAULT_BATCH_SIZE = 200


def _batch_size() -> int:
    """Events per request; keep in sync with the server's batch cap (200)."""
    try:
        value = int(os.environ.get(BATCH_ENV) or DEFAULT_BATCH_SIZE)
    except ValueError:
        return DEFAULT_BATCH_SIZE
    return max(1, min(value, 500))


def _tool_error(body: dict) -> str:
    """MCP SDK wraps tool exceptions as HTTP 200 + ``result.isError=true``."""
    result = body.get("result")
    if not isinstance(result, dict) or not result.get("isError"):
        return ""
    parts = result.get("content")
    if isinstance(parts, list):
        text = " ".join(
            str(part.get("text") or "") for part in parts if isinstance(part, dict)
        ).strip()
        if text:
            return text
    return "MCP tool returned isError=true"


def _tool_ok(body: dict) -> bool:
    result = body.get("result")
    if not isinstance(result, dict) or result.get("isError"):
        return False
    structured = result.get("structuredContent")
    return isinstance(structured, dict) and "accepted" in structured


SKIP_MARKERS = (
    "[octop memory ",
    "## Memory Recall",
    "[memory] Earlier in this workspace",
    "[octop-memory hook]",
)


def _config(path: str) -> dict:
    try:
        return json.loads(Path(path).expanduser().read_text(encoding="utf-8"))
    except OSError:
        return {}


def _headers(config: dict) -> dict[str, str]:
    header = config.get("tokenHeader") or "Authorization"
    token = config.get("token") or ""
    common = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if header.lower() == "authorization":
        return {"Authorization": f"Bearer {token}", **common}
    return {header: token, **common}


def _sse_messages(raw: str) -> list[str]:
    """Collect only SSE data fields; comments and metadata are not replies."""
    events: list[str] = []
    data: list[str] = []
    for line in re.split(r"\r\n|\r|\n", raw.removeprefix("\ufeff")):
        if not line:
            if data:
                events.append("\n".join(data))
                data = []
            continue
        field, _, value = line.partition(":")
        if field == "data":
            data.append(value.removeprefix(" "))
    if data:
        # Preserve the existing tolerance for a final event without a blank line.
        events.append("\n".join(data))
    return events


def _rpc_response(raw: str, request_id: object, media_type: str) -> dict:
    """Decode the declared response format before matching an acknowledgement."""
    if media_type == "application/json":
        events = [raw.removeprefix("\ufeff")]
    elif media_type == "text/event-stream":
        events = _sse_messages(raw)
    else:
        raise ValueError("Unsupported JSON-RPC response content type")

    global_error = None
    for event in events:
        try:
            message = json.loads(event)
        except json.JSONDecodeError:
            continue
        if not isinstance(message, dict) or "method" in message:
            continue
        has_result, has_error = "result" in message, "error" in message
        if has_result == has_error:
            continue
        reply_id = message.get("id")
        if (
            message.get("jsonrpc") == "2.0"
            and "id" in message
            and not isinstance(reply_id, bool)
            and reply_id == request_id
        ):
            return message
        if reply_id is None and has_error:
            global_error = message
    if global_error is not None:
        return global_error
    raise ValueError("Response has no matching JSON-RPC reply")


def _post(url: str, headers: dict[str, str], body: dict, timeout: float = 60.0) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - user-configured endpoint
            raw = response.read().decode("utf-8", "replace")
            status = response.status
            response_headers = response.headers
    except urllib.error.HTTPError as exc:  # still a valid JSON-RPC error body
        raw = exc.read().decode("utf-8", "replace")
        status = exc.code
        response_headers = exc.headers
    except OSError as exc:
        return 0, {"error": str(exc)}

    try:
        media_type = (response_headers or {}).get("Content-Type", "").split(";", 1)[0].strip().lower()
        parsed = _rpc_response(raw, body.get("id"), media_type)
    except (ValueError, json.JSONDecodeError):
        return status, {"error": raw[:300]}
    return status, parsed


class _NoReviewRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _review_jobs(state_dir: Path, config: dict) -> Path:
    identity = json.dumps([config.get("url"), config["token"], config["codexReviewUrl"]])
    folder = state_dir / "codex-review-queue" / hashlib.sha256(identity.encode()).hexdigest()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    return folder


def _submit_reviews(folder: Path, config: dict) -> int:
    # Stored jobs contain only server-issued event ids. The Octop endpoint reads
    # the authorized evidence from Memory and keeps an idempotent turn receipt.
    failed = 0
    for job in sorted(folder.glob("*.json"))[:16]:
        try:
            request = urllib.request.Request(config["codexReviewUrl"], data=job.read_bytes(),
                                             headers=_headers(config), method="POST")
            with urllib.request.build_opener(_NoReviewRedirect()).open(request, timeout=40) as response:
                result = json.load(response)
            if not isinstance(result, dict) or (result.get("status") != "skipped" and not result.get("candidate_id")):
                raise ValueError("invalid review receipt")
            job.unlink(missing_ok=True)
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            failed += 1
    return failed


def _queue_review(folder: Path, session: str, turn: str, event_ids: list[str]) -> None:
    body = {"session_id": session, "turn_id": turn, "event_ids": list(dict.fromkeys(event_ids))[-4:]}
    key = hashlib.sha256(json.dumps([session, turn]).encode()).hexdigest()
    with tempfile.NamedTemporaryFile(mode="w", dir=folder, delete=False) as tmp:
        json.dump(body, tmp)
    os.replace(tmp.name, folder / f"{key}.json")


def _split_complete_lines(raw: bytes, start: int) -> tuple[list[bytes], bytes]:
    """Return complete lines from ``start``; a half-written trailing line is left out."""
    tail = raw[start:]
    parts = tail.split(b"\n")
    if parts and parts[-1] == b"":
        parts.pop()
        return parts, (b"\n".join(parts) + b"\n" if parts else b"")
    if len(parts) > 1:
        parts = parts[:-1]
        return parts, b"\n".join(parts) + b"\n"
    return [], b""


def _record_spans(complete: bytes) -> list[tuple[int, int]]:
    """Byte spans of parsed JSONL records, in parser index order.

    Mirrors ``transcript._iter_records``: blank/malformed lines are skipped and do
    not advance the record index.
    """
    spans: list[tuple[int, int]] = []
    offset = 0
    for line in complete.splitlines(keepends=True):
        stripped = line.strip()
        if stripped:
            try:
                json.loads(stripped)
            except ValueError:
                pass
            else:
                spans.append((offset, offset + len(line)))
        offset += len(line)
    return spans


_LINE_KEY = re.compile(r"^line(\d+):(\d+)$")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--source", required=True)
    parser.add_argument("--session", default="")
    parser.add_argument("--path", required=True)
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--connection-id")
    parser.add_argument("--end-offset", type=int)
    parser.add_argument("--prefix", default="")
    parser.add_argument("--turn-id", default="")
    parser.add_argument("--state-dir", type=Path)
    parser.add_argument("--model", default="")
    parser.add_argument("--codex-mode", choices=("codex", "octop", "server"))
    args = parser.parse_args(argv)

    config = _config(args.config)
    codebuddy = args.source == "codebuddy"
    if codebuddy and args.connection_id:
        # The installer may have replaced config.json after Stop selected
        # the unacknowledged bytes for the previous credential.
        identity = json.dumps(
            [config.get("url"), config.get("token"), "server"], ensure_ascii=False, separators=(",", ":")
        )
        if hashlib.sha256(identity.encode()).hexdigest() != args.connection_id:
            print(json.dumps({"ok": False, "error": "CodeBuddy connection changed"}))
            return 2
    if args.source == "codex" and config.get("codexPanelSync") and args.codex_mode:
        config["codexExtraction"] = args.codex_mode
    client_extraction = args.source == "codex" and config.get("codexExtraction") == "codex"
    delegated = args.source == "codex" and config.get("codexExtraction") == "octop"
    queue = _review_jobs(args.state_dir or Path(args.config).parent, config) if delegated else None
    url = (config.get("url") or "").rstrip("/")
    if not url or not config.get("token"):
        print(json.dumps({"ok": False, "error": "hook config has no url/token"}))
        return 2

    try:
        raw = Path(args.path).read_bytes()
    except OSError as exc:
        print(json.dumps({"ok": False, "error": f"read failed: {exc}"}))
        return 2

    if codebuddy and args.end_offset is not None:
        raw = raw[: args.end_offset]
    start = args.offset if 0 <= args.offset <= len(raw) else 0
    if start and raw[start - 1 : start] != b"\n":
        start = 0
    if codebuddy and start != args.offset:
        # The file changed between Stop and ingestion. Never retry from byte
        # zero when the initial prompt was explicitly selected mid-session.
        print(json.dumps({"ok": False, "error": "CodeBuddy transcript changed"}))
        return 2

    if delegated and args.turn_id and start:
        # A concurrent Stop worker may already have acknowledged bytes from this
        # turn. Include its turn_context so transcript parsing and evidence replay
        # remain stable across offsets and out-of-order stops.
        pos = 0
        for line in raw[:start].splitlines(keepends=True):
            if b'turn_context' in line:
                try:
                    record = json.loads(line)
                except (ValueError, UnicodeDecodeError):
                    record = None
                if isinstance(record, dict) and record.get("type") == "turn_context" and (record.get("payload") or {}).get("turn_id") == args.turn_id:
                    start = pos
                    break
            pos += len(line)
    _lines, complete = _split_complete_lines(raw, start)
    text = complete.decode("utf-8", "replace")

    parse = _PARSERS.get(args.source)
    if parse is None:
        print(json.dumps({"ok": False, "error": f"unknown source {args.source!r}"}))
        return 2
    full = parse(text)

    if codebuddy and full.session_id and args.session and full.session_id != args.session:
        print(json.dumps({"ok": False, "error": "CodeBuddy transcript session mismatch"}))
        return 2
    session_id = full.session_id or args.session
    if not session_id:
        print(json.dumps({"ok": False, "error": "no session id"}))
        return 2
    prefix = args.prefix or SESSION_PREFIXES.get(args.source, "")
    session = f"{prefix}{session_id}"

    # Codex/Claude fall back to ``line{index}`` inside each parse; index restarts for
    # every delta, so translate it to the record's absolute byte position. That key is
    # stable across batches and across Stop increments, so server-side dedupe cannot
    # collapse two different messages.
    spans = _record_spans(complete)
    if codebuddy and full.pending_record is not None:
        # Re-read the pending user prompt with its answer, even after a
        # successful upload of earlier turns or an empty first delta.
        complete = complete[: spans[full.pending_record][0]]
    events = full.events
    if codebuddy:
        # Keep complete pairs together when removing injected recall text.
        events = [
            event
            for prompt, answer in zip(events[::2], events[1::2], strict=True)
            if not any(marker in prompt.content or marker in answer.content for marker in SKIP_MARKERS)
            for event in (prompt, answer)
        ]
    entries: list[tuple[dict, int | None]] = []
    remaining: dict[int, int] = {}
    for event in events:
        content = event.content.strip()
        if not content or any(marker in content for marker in SKIP_MARKERS):
            continue
        payload = dict(event.payload or {})
        if client_extraction and args.model and payload.get("turn_id") == args.turn_id:
            payload["source_model"] = args.model
        record: int | None = None
        match = _LINE_KEY.match(str(payload.get("src_key") or ""))
        if match:
            index = int(match.group(1))
            if index < len(spans):
                record = index
                payload["src_key"] = f"pos:{start + spans[index][0]}:{match.group(2)}"
        entries.append(
            (
                {
                    "event_type": event.event_type,
                    "content": content,
                    "payload": payload,
                    "timestamp_iso": event.timestamp.isoformat(),
                },
                record,
            )
        )
        if record is not None:
            remaining[record] = remaining.get(record, 0) + 1

    if not entries:
        if queue is not None:
            _submit_reviews(queue, config)
        print(json.dumps({"ok": True, "status": 200, "imported": 0, "offset": start + len(complete)}))
        return 0

    batch_limit = _batch_size()
    if codebuddy:
        batch_limit = max(2, min(200, batch_limit - batch_limit % 2))
    next_record = 0
    safe_end = start
    # Events whose key is not line-based (uuid / content-hash parsers) cannot be
    # mapped to a record boundary; stay conservative and only advance to EOF after
    # every batch succeeded.
    has_unmapped = any(record is None for _, record in entries)

    def _advance(record: int) -> None:
        nonlocal next_record, safe_end
        if has_unmapped:
            return
        while next_record <= record and remaining.get(next_record, 0) == 0:
            if next_record < len(spans):
                safe_end = start + spans[next_record][1]
            next_record += 1

    user_event_ids: list[str] = []

    def _send(events: list[dict]) -> tuple[bool, str, int]:
        status, body = _post(
            f"{url}/",
            _headers(config),
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "memory_capture",
                    "arguments": {
                        "events": events,
                        "source": args.source,
                        "session_id": session,
                        "extract": not (client_extraction or delegated),
                        **({"octop_model_review": True} if delegated else {}),
                        **({"evidence_for_turn": args.turn_id} if (client_extraction or delegated) and args.turn_id else {}),
                    },
                },
            },
            **({"timeout": 3.0} if codebuddy and os.environ.get("OCTOP_CAPTURE_SYNC") == "1" else {}),
        )
        top_error = body.get("error")
        tool_error = _tool_error(body)
        ok = (
            200 <= status < 300
            and not top_error
            and not tool_error
            and _tool_ok(body)
        )
        message = ""
        if not ok:
            message = (
                (top_error or {}).get("message")
                if isinstance(top_error, dict)
                else (tool_error or f"HTTP {status}: unexpected tool result")
            ) or "capture failed"
        structured = body.get("result", {}).get("structuredContent") or {}
        if ok and (client_extraction or delegated):
            user_event_ids.extend(structured.get("user_event_ids", []))
        return ok, message, int(structured.get("accepted") or structured.get("imported") or 0)

    imported = 0
    batches = 0
    ok = True
    error = ""
    committed = start
    batch: list[dict] = []

    def _flush(final: bool) -> bool:
        nonlocal imported, batches, committed, batch, ok, error
        if not batch:
            return True
        good, message, accepted = _send(list(batch))
        batches += 1
        if not good:
            ok, error = False, message
            return False
        imported += accepted
        batch = []
        if final:
            committed = start + len(complete)
        elif not has_unmapped:
            committed = safe_end
        return True

    for item, record in entries:
        batch.append(item)
        if record is not None:
            remaining[record] -= 1
            if remaining[record] == 0:
                _advance(record)
        if len(batch) >= batch_limit and not _flush(final=False):
            break
    else:
        # An exact multiple of the limit is already flushed with final=False,
        # so commit the consumed bytes here once every batch succeeded.
        if _flush(final=True):
            committed = start + len(complete)

    if ok and queue is not None:
        if args.turn_id and user_event_ids:
            _queue_review(queue, session, args.turn_id, user_event_ids)
        if _submit_reviews(queue, config):
            error = "Octop review pending; the next capture will retry"
    print(
        json.dumps(
            {
                "ok": ok,
                "status": 200 if ok else 0,
                "imported": imported,
                "batches": batches,
                "offset": committed,
                "error": error,
                "user_event_ids": user_event_ids[-4:],
            }
        )
    )
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
