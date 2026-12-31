import { spawn, spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { once } from "node:events";
import path from "node:path";
import { isConfigured, loadState, paths } from "../lib/octop-memory-client.mjs";

// This local mode never requests a continuation or follows panel changes.
// Pass only the identifiers needed to enqueue the turn, never the hook body.
export async function enqueue(config, hookInput, log) {
  const { session_id, turn_id, transcript_path } = hookInput;
  if (!isConfigured(config) || hookInput.hook_event_name !== "Stop" ||
      hookInput.stop_hook_active !== false || hookInput.agent_id || hookInput.is_internal_continuation ||
      hookInput.is_truncation_recovery || ![session_id, turn_id, transcript_path].every(v => typeof v === "string" && v)) {
    return;
  }
  const identity = createHash("sha256").update(JSON.stringify([
    config.endpoint, config.token, config.tokenHeader, config.codexBackgroundModel, config.codexBackgroundBin,
  ])).digest("hex");
  // Snapshot the cursor before detaching. A later Stop may finish first.
  const prior = loadState()[session_id];
  if (prior && (prior.path !== transcript_path || !Number.isSafeInteger(prior.offset) || prior.offset < 0)) {
    throw new Error("invalid cursor");
  }
  const args = ["-I", "-B", path.join(paths.hookDir, "lib", "codex_background.py"),
    paths.scratchDir, identity, session_id, turn_id, transcript_path, String(prior?.offset ?? 0)];
  // npm's codex executable uses /usr/bin/env node, even under a GUI host.
  const options = {
    stdio: "ignore", windowsHide: true,
    env: { ...process.env, PATH: path.dirname(process.execPath) + path.delimiter + (process.env.PATH || "") },
  };
  if (process.env.OCTOP_CAPTURE_SYNC === "1") {
    const child = spawnSync(config.codexBackgroundPython, args, { ...options, timeout: 180000 });
    if (child.status !== 0) log("background review failed");
  } else {
    const child = spawn(config.codexBackgroundPython, args, { ...options, detached: true });
    await once(child, "spawn");
    child.unref();
  }
}
