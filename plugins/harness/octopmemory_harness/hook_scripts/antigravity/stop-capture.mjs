#!/usr/bin/env node
import { spawn } from "node:child_process";
import { once } from "node:events";
import { fileURLToPath } from "node:url";
import { callTool, loadConfig, makeLogger, readStdinJson } from "../lib/octop-memory-client.mjs";
import { claim, connectionId, finish, marker, save } from "./turn.mjs";

const log = makeLogger("stop.antigravity");
const worker = process.argv.includes("--worker");

async function send(job) {
  const release = claim(job.key);
  if (!release) return;
  try {
    const current = marker(job.id);
    if (current.key === job.key && current.sent) return;
    await upload(job);
  } finally {
    release();
  }
}

async function upload({ connection, key, id, events }) {
  const config = loadConfig();
  if (!connection || config.readOnly || connection !== connectionId()) return;
  const session = "agy:server:" + id;
  const result = await callTool(config, "memory_capture", {
    source: "antigravity", session_id: session, thread_id: session, events, extract: true,
  }, AbortSignal.timeout(60000));
  const count = result.detail?.accepted;
  if (!result.ok || !Number.isSafeInteger(count)) {
    log("upload failed, http=" + result.status);
    return;
  }
  log("accepted=" + count + " http=" + result.status);
  const release = claim(id);
  if (!release) return;
  try {
    const current = marker(id);
    if (current.key === key && connection === connectionId()) save(id, { ...current, sent: true });
  } finally {
    release();
  }
}

async function run() {
  const input = readStdinJson(log);
  if (worker) return send(input);
  const job = finish(input);
  if (!job) return;
  if (process.env.OCTOP_CAPTURE_SYNC === "1") return send(job);
  // Pass only this user/assistant pair over a private pipe. Neither text nor
  // credentials appear in argv, environment variables or temporary job files.
  const child = spawn(process.execPath, [fileURLToPath(import.meta.url), "--worker"], {
    detached: true, stdio: ["pipe", "ignore", "ignore"],
  });
  await once(child, "spawn");
  const flushed = once(child.stdin, "finish");
  child.stdin.end(JSON.stringify(job));
  await flushed;
  child.unref();
}

try {
  await run();
} catch {
  log("capture unavailable");
}
if (!worker) process.stdout.write("{}\n");
