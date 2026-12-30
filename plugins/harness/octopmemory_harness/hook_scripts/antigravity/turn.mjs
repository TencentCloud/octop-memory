// Antigravity native hooks use camelCase and a step log. Match a Stop only to
// the top-level user turn observed by this installation at PreInvocation.
import { createHash } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { paths } from "../lib/octop-memory-client.mjs";

const digest = value => createHash("sha256").update(JSON.stringify(value)).digest("hex");
// Redact pasted space credentials before either request leaves the host.
const redact = text => text.replace(/omcp_[a-zA-Z0-9_-]{32,}/g, "[REDACTED]");
const stateDir = path.join(paths.hookDir, "antigravity", "state");

function inScope(input, project) {
  const roots = input.workspacePaths?.length ? input.workspacePaths : input.cwd ? [input.cwd] : [];
  // A project registration (even one using only MCP tools) takes precedence
  // over global hooks. Do not also send the turn to a different global space.
  const local = roots.filter(root => {
    const file = path.join(root, ".agents", "mcp_config.json");
    return fs.existsSync(file) && JSON.parse(fs.readFileSync(file, "utf8")).mcpServers?.["octop-memory"];
  });
  if (project) return local.length === 1 && fs.realpathSync(local[0]) === fs.realpathSync(project);
  return !local.length;
}

export function connectionId() {
  // Legacy MCP-only installers replace/remove registration.json. Their users
  // never authorized implicit recall/capture with the stale hook credentials.
  const receipt = path.join(paths.hookDir, "..", "registration.json");
  if (!fs.existsSync(receipt) || !fs.existsSync(paths.configPath)) return;
  const { mode } = JSON.parse(fs.readFileSync(receipt, "utf8"));
  const settings = JSON.parse(fs.readFileSync(paths.configPath, "utf8"));
  if (mode !== (settings.readOnly ? "read_only" : "auto")) return;
  return digest(settings);
}

function conversation(input, event) {
  const id = input?.conversationId;
  if (input?.hookEventName !== event || typeof id !== "string" || !/^[\w-]{1,128}$/.test(id) ||
      (input.rootConversationId && input.rootConversationId !== id)) return;
  const connection = connectionId();
  if (!connection) return;
  const settings = JSON.parse(fs.readFileSync(paths.configPath, "utf8"));
  if (!settings.token || !settings.url || !inScope(input, settings.project)) return;
  const file = input.transcriptPath?.replace(/^~[\\/]/, os.homedir() + path.sep);
  if (!file || !path.isAbsolute(file)) return;
  const actual = fs.existsSync(file) ? fs.realpathSync(file) : path.resolve(file);
  const home = fs.existsSync(file) ? fs.realpathSync(os.homedir()) : os.homedir();
  if (!["antigravity", "antigravity-cli", "antigravity-ide"].some(app =>
    actual === path.join(home, ".gemini", app, "brain", id, ".system_generated", "logs", "transcript.jsonl")
  )) return;
  return { file, id, connection, readOnly: settings.readOnly === true };
}

// Read a bounded suffix. Never replay a whole pre-installation transcript,
// inspect thinking, or treat tool output and injected steps as user messages.
function latestTurn(file) {
  if (!fs.existsSync(file)) return {};
  const fd = fs.openSync(file, "r");
  let lines;
  try {
    const { size } = fs.fstatSync(fd);
    const length = Math.min(size, 4 * 1024 * 1024);
    const tail = Buffer.alloc(length);
    if (fs.readSync(fd, tail, 0, length, size - length) !== length) return {};
    lines = tail.toString("utf8").split("\n");
    if (size > length) lines.shift();
  } finally {
    fs.closeSync(fd);
  }
  let answer;
  for (let i = lines.length - 1; i >= 0; i--) {
    if (!lines[i].trim()) continue;
    const step = JSON.parse(lines[i]);
    if (!answer && step.type === "PLANNER_RESPONSE") answer = step;
    if (step.type === "USER_INPUT") {
      if (step.source !== "USER_EXPLICIT" || !complete(step)) return {};
      return { user: step, answer };
    }
  }
  return {};
}

function complete(step) {
  return Number.isSafeInteger(step?.step_index) && step.step_index >= 0 &&
    (!step.status || step.status === "DONE") && typeof step.content === "string" &&
    step.content.trim() && !step.truncated_fields?.includes("content");
}

// Exclude overlapping duplicate native callbacks. Stable event IDs still
// protect server writes when a worker dies after committing a capture.
export function claim(key) {
  fs.mkdirSync(stateDir, { recursive: true, mode: 0o700 });
  const lock = path.join(stateDir, digest(key) + ".lock");
  try {
    if (fs.existsSync(lock) && Date.now() - fs.statSync(lock).mtimeMs > 90000) fs.unlinkSync(lock);
    fs.writeFileSync(lock, "", { flag: "wx", mode: 0o600 });
    return () => fs.rmSync(lock, { force: true });
  } catch {
    return null;
  }
}

function markerPath(id) {
  return path.join(stateDir, digest(id) + ".json");
}

export function marker(id) {
  const file = markerPath(id);
  return fs.existsSync(file) ? JSON.parse(fs.readFileSync(file, "utf8")) : {};
}

export function save(id, record) {
  fs.mkdirSync(stateDir, { recursive: true, mode: 0o700 });
  const file = markerPath(id);
  const temp = file + "." + process.pid + ".tmp";
  fs.writeFileSync(temp, JSON.stringify(record), { flag: "wx", mode: 0o600 });
  try {
    fs.renameSync(temp, file);
  } finally {
    fs.rmSync(temp, { force: true });
  }
}

export function begin(input) {
  const session = conversation(input, "PreInvocation");
  if (!session) return;
  const { user, answer } = latestTurn(session.file);
  // Newer hosts also send lastUserInput, which may arrive before the JSONL
  // writer flushes this turn. Older hosts need a fresh, explicit input step.
  const native = typeof input.lastUserInput === "string" && input.lastUserInput.trim();
  const ready = user && !answer && (!native || native === user.content.trim());
  const prompt = native || (ready && user.content.trim());
  if (!prompt || (!ready && input.invocationNum !== 0)) return;
  const index = ready ? user.step_index : Math.max(0, input.initialNumSteps - 1);
  if (!Number.isSafeInteger(index) || index < 0) return;
  const key = digest([session.file, session.id, index, prompt]);
  if (!ready && user && (index <= user.step_index || prompt === user.content.trim())) return;
  const release = claim(session.id);
  if (!release) return;
  try {
    if (marker(session.id).key === key) return;
    // Keep hashes, not messages, credentials or paths.
    save(session.id, { key, connection: session.connection });
    return redact(prompt);
  } finally {
    release();
  }
}

export function finish(input) {
  if (input?.fullyIdle !== true || input.error ||
      !["NO_TOOL_CALL", "TERMINAL_STEP_TYPE"].includes(input.terminationReason)) return;
  const session = conversation(input, "Stop");
  if (!session || session.readOnly) return;
  const started = marker(session.id);
  if (started.connection !== session.connection || started.sent) return;
  const { user, answer } = latestTurn(session.file);
  if (!user || !complete(answer) || answer.source !== "MODEL" || answer.tool_calls?.length ||
      answer.step_index <= user.step_index) return;
  const key = digest([session.file, session.id, user.step_index, user.content.trim()]);
  if (key !== started.key) return;
  if (typeof input.lastUserInput === "string" && input.lastUserInput.trim() &&
      input.lastUserInput.trim() !== user.content.trim()) return;
  const events = [user, answer].map((step, i) => ({
    event_type: i ? "assistant_message" : "user_message",
    content: redact(step.content),
    timestamp_iso: step.created_at,
    payload: { src_key: key + (i ? ":assistant" : ":user"), turn_id: key },
  }));
  return { id: session.id, key, connection: session.connection, events };
}
