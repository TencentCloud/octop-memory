#!/usr/bin/env node
// Pin the transcript range at Stop. Server-side extraction runs off the chat path.
import { spawn } from "node:child_process";
import { createHash } from "node:crypto";
import { once } from "node:events";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import {
  capture,
  isConfigured,
  loadConfig,
  makeLogger,
  paths,
  readStdinJson,
} from "../lib/octop-memory-client.mjs";

const log = makeLogger("stopcap.codebuddy");
const worker = process.argv.includes("--worker");
let input;
try {
  input = worker ? JSON.parse(process.env.OCTOP_CODEBUDDY_JOB) : readStdinJson(log);
} catch {
  process.exit(0);
}
const sessionId = input?.session_id;
const transcriptPath = input?.transcript_path;
if (
  input?.hook_event_name !== "Stop" || input.agent_id || input.is_truncation_recovery || input.is_internal_continuation ||
  typeof sessionId !== "string" || !sessionId ||
  typeof transcriptPath !== "string" || !transcriptPath
) {
  process.exit(0);
}

// On first use the transcript can contain an entire pre-installation history.
// Find the current prompt in bytes, not JS characters, for the Python ingester.
function promptOffset(buffer) {
  let end = buffer.lastIndexOf(0x0a);
  while (end > 0) {
    const start = buffer.lastIndexOf(0x0a, end - 1) + 1;
    let record;
    try {
      record = JSON.parse(buffer.toString("utf8", start, end));
    } catch {
      // Blank or malformed line.
    }
    end = start - 1;
    if (record?.type !== "message" || record.role !== "user") continue;
    if (record.sessionId && record.sessionId !== sessionId) return;
    const meta = record.providerData;
    if (meta?.isMeta || meta?.isCompactInternal || meta?.skipRun) continue;
    if (input.generation_id && meta?.conversationRequestId !== input.generation_id) return;
    return start;
  }
}

// Independent files keep overlapping Stop deliveries from losing another
// session's retry. Replacing the connection invalidates even failed receipts.
const digest = (value) => createHash("sha256").update(JSON.stringify(value)).digest("hex");
const stateDir = path.join(paths.scratchDir, "codebuddy", "state");
const stateFile = path.join(stateDir, digest([paths.hookDir, sessionId]) + ".json");

function readCursor() {
  try {
    return JSON.parse(fs.readFileSync(stateFile, "utf8"));
  } catch {
    return null;
  }
}

function saveCursor(cursor) {
  fs.mkdirSync(stateDir, { recursive: true, mode: 0o700 });
  const temp = stateFile + "." + process.pid + ".tmp";
  fs.writeFileSync(temp, JSON.stringify(cursor), { mode: 0o600, flag: "wx" });
  try {
    fs.renameSync(temp, stateFile);
  } finally {
    fs.rmSync(temp, { force: true });
  }
}

function initializeCursor(buffer, connectionId) {
  const previous = readCursor();
  let offset;
  if (
    previous?.path === transcriptPath && previous.connectionId === connectionId &&
    Number.isSafeInteger(previous.offset) &&
    previous.offset >= 0 && previous.offset <= buffer.length &&
    (!previous.offset || buffer[previous.offset - 1] === 0x0a)
  ) {
    offset = previous.offset;
    if (offset === buffer.length) return;
  } else {
    offset = promptOffset(buffer);
    if (offset === undefined) return;
    // A repeated Stop for the previous credential's final turn is still old.
    if (previous?.path === transcriptPath && previous.connectionId !== connectionId &&
        offset < previous.seen && previous.seen <= buffer.length) return;
  }
  // Save the start *before* sending so even a failed first Stop is retried.
  saveCursor({ path: transcriptPath, connectionId, offset, seen: buffer.length });
  return offset;
}

async function main() {
  const config = loadConfig();
  if (!isConfigured(config) || config.readOnly) return;
  // The new namespace and cursor intentionally exclude capture-only history
  // from model processing, even if an old upload was still pending.
  const connectionId = digest([config.endpoint, config.token, "server"]);
  let { startOffset, endOffset } = input;
  if (worker) {
    if (input.connectionId !== connectionId || !Number.isSafeInteger(startOffset) ||
        !Number.isSafeInteger(endOffset) || startOffset < 0 || startOffset >= endOffset) return;
  } else {
    const buffer = fs.readFileSync(transcriptPath);
    startOffset = initializeCursor(buffer, connectionId);
    if (startOffset === undefined) return;
    endOffset = buffer.length;
    if (process.env.OCTOP_CAPTURE_SYNC !== "1") {
      const job = {
        hook_event_name: "Stop",
        session_id: sessionId,
        transcript_path: transcriptPath,
        connectionId,
        startOffset,
        endOffset,
      };
      const child = spawn(process.execPath, [fileURLToPath(import.meta.url), "--worker"], {
        detached: true,
        stdio: "ignore",
        env: { ...process.env, OCTOP_CODEBUDDY_JOB: JSON.stringify(job) },
      });
      await once(child, "spawn");
      child.unref();
      return;
    }
  }
  const result = await capture({
    config,
    log,
    event: "Stop",
    source: "codebuddy",
    sessionId,
    sessionPrefix: "cb:server:",
    startOffset,
    endOffset,
    connectionId,
    transcriptPath,
  });
  const cursor = readCursor();
  if (result.detail?.ok && cursor?.connectionId === connectionId && cursor.path === transcriptPath &&
      cursor.offset === startOffset && cursor.seen === endOffset) {
    saveCursor({ ...cursor, offset: result.detail.offset });
  }
}

try {
  await main();
} catch {
  log("Stop skipped: failed to read or upload the transcript");
}
