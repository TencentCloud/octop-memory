import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, it } from "node:test";

import { OpenClawAdapter } from "./adapter.js";
import { BridgeClient, buildBridgeOnlyArgs } from "./bridge.js";
import { type OctopMemoryPluginConfig, resolveEffectiveConfig } from "./config.js";
import plugin from "./index.js";
import type {
  AnyAgentTool,
  MemoryAccessContext,
  OpenClawPluginApi,
  RegisterMemoryCapabilityOptions,
} from "./sdk-shim.js";

const cfg = { backend: "remote", remote_config: resolve("private.json") } as const;
const owner: MemoryAccessContext = {
  agentId: "example",
  memoryAudience: { kind: "owner-private", agentId: "example" },
  assertMemoryAudienceCurrent() {},
  hookInvocation: { assertActive() {} },
  sessionId: "session",
  runId: "run",
};
const request = {
  currentUserMessage: "Which database?",
  currentUserMessageId: "admission",
  prompt: "old history plus a reconstructed question",
};
const result = {
  success: true,
  messages: [
    { role: "user", content: "historical message" },
    { role: "assistant", content: "old answer" },
    { role: "system", content: "system instructions" },
    { role: "user", content: "injected memory + current user text" },
    { role: "assistant", content: "intermediate" },
    { role: "tool", content: "tool output" },
    { role: "assistant", content: [
      { type: "image", text: "image" },
      { type: "thinking", text: "reasoning" },
      { type: "tool_use", text: "tool call" },
      { type: "text", text: "SQLite." },
    ] },
  ],
};
const hits = [
  { layer: "raw", path: "raw/secret", snippet: "not reviewed" },
  { layer: "atom", path: "atom/approved.md", snippet: "Choose SQLite." },
];

function fixture(overrides: OctopMemoryPluginConfig = {}) {
  const calls: Array<{ method: string; params: Record<string, unknown> }> = [];
  const warnings: unknown[] = [];
  const bridge = {
    async call(method: string, params: Record<string, unknown>) {
      calls.push({ method, params });
      return method === "memory_search" ? { hits } : { accepted: 2 };
    },
  };
  const adapter = new OpenClawAdapter(resolveEffectiveConfig({ ...cfg, ...overrides }), async () => bridge, {
    warn: (...args) => warnings.push(args),
  });
  return { adapter, calls, warnings, bridge, prepare: adapter.remote!.prepare, capture: adapter.afterTurn };
}

describe("OpenClaw remote backend", () => {
  it("registers the private path in the manifest and confines bridge arguments to remote policy", () => {
    const manifest = JSON.parse(readFileSync(new URL("../openclaw.plugin.json", import.meta.url), "utf8"));
    const props = manifest.configSchema.properties;
    assert.ok(props.backend.enum.includes("remote"));
    assert.equal(props.remote_config.type, "string");
    assert.equal(props.token, undefined);
    const effective = resolveEffectiveConfig(cfg);
    assert.equal(effective.recall.mode, "hybrid");
    assert.equal(effective.recall.host_files_policy, "off");
    assert.equal(effective.capture.host_files_watcher, false);
    assert.equal(effective.capture.min_message_chars, 0);
    assert.equal(effective.compaction.enabled, false);
    const args = buildBridgeOnlyArgs({
      namespace: "ns", backend: "remote", remoteConfig: cfg.remote_config,
      dbPath: "old.sqlite", hostFilesRoot: "old/files",
      config: { capture: { include_roles: ["user"] }, privacy: { store_raw_content: false },
        recall: { raw_policy: "never", host_files_policy: "include" },
        llm: { api_key: "never-forward-this" }, token: "never-forward-this" },
    });
    assert.deepEqual(args, [
      "--namespace", "ns", "--log-level", "info", "--backend", "remote",
      "--remote-config", cfg.remote_config,
      "--config-json", JSON.stringify({
        capture: { include_roles: ["user"] }, privacy: { store_raw_content: false }, recall: { raw_policy: "never" },
      }),
    ]);
    assert.throws(() => buildBridgeOnlyArgs({ namespace: "ns", backend: "remote" }), /absolute/);
    assert.throws(() => buildBridgeOnlyArgs({ namespace: "ns", backend: "remote", remoteConfig: "relative" }), /absolute/);
    assert.throws(() => buildBridgeOnlyArgs({ namespace: "ns", remoteConfig: cfg.remote_config }), /backend=remote/);
    assert.throws(() => resolveEffectiveConfig({ remote_config: cfg.remote_config }), /backend=remote/);
  });

  it("uses the host-authorized request and sends only the final text and clean current user message", async () => {
    const { prepare, capture, calls } = fixture();
    const prepared = await prepare(request, owner);
    assert.match(prepared?.prependContext ?? "", /Choose SQLite/);
    assert.doesNotMatch(prepared?.prependContext ?? "", /not reviewed/);
    assert.equal(await prepare({}, { ...owner, hookInvocation: { cacheOnly: true, assertActive() {} } }), undefined);
    await capture(result, owner);
    await capture(result, owner);
    assert.deepEqual(calls.map(({ method }) => method), ["memory_search", "capture"]);
    assert.equal(calls[0]?.params.query, request.currentUserMessage);
    assert.equal(calls[0]?.params.atomOnly, true);
    assert.equal(calls[0]?.params.session_id, "session");
    const params = calls[1]!.params;
    assert.equal(params.session_id, "session");
    assert.equal(params.host, "openclaw");
    assert.equal(params.extract, true);
    const events = params.events as Array<{ content: string; payload: { src_key: string } }>;
    assert.deepEqual(events.map((event) => event.content), [request.currentUserMessage, "SQLite."]);
    assert.notEqual(events[0]?.payload.src_key, events[1]?.payload.src_key);
    const retry = { ...owner, runId: "retry" };
    await prepare(request, retry);
    await capture(result, retry);
    assert.deepEqual(calls.at(-1)?.params.events, events);
    await prepare({ ...request, currentUserMessageId: "new" }, retry);
    await capture(result, retry);
    assert.notDeepEqual(calls.at(-1)?.params.events, events);
  });

  it("keeps parallel runs separate, with a sessionKey fallback and optional server extraction", async () => {
    const { prepare, capture, calls } = fixture({
      recall: { mode: "off" }, capture: { include_roles: ["user"], extract_on_agent_end: false },
      llm: { endpoint: "https://unused.example.com" },
    });
    const other = { ...owner, sessionId: undefined, sessionKey: "other" };
    await prepare(request, owner);
    await prepare({ currentUserMessage: "second" }, other);
    await capture(result, other);
    await capture(result, owner);
    assert.deepEqual(calls.map(({ method, params }) => [
      method, params.session_id, params.extract, (params.events as Array<{ content: string }>).map((msg) => msg.content),
    ]), [
      ["capture", "other", false, ["second"]],
      ["capture", "session", false, [request.currentUserMessage]],
    ]);
  });

  it("fails closed for missing, stale, cross-agent or conversation-only audiences", async () => {
    const { prepare, capture, calls, warnings } = fixture();
    const stale = { ...owner, assertMemoryAudienceCurrent() { throw new Error("expired"); } };
    for (const ctx of [
      {}, { ...owner, memoryAudience: undefined }, { ...owner, agentId: "other" }, stale,
      { ...owner, memoryAudience: { kind: "conversation" as const, agentId: "example" } },
      { ...owner, inputProvenance: { kind: "internal_system" } },
      { ...owner, hookInvocation: { assertActive() { throw new Error("expired"); } } },
    ]) {
      assert.equal(await prepare(request, ctx), undefined);
      await capture(result, ctx);
    }
    assert.equal(calls.length, 0);
    assert.equal(warnings.length, 1);
    await prepare(request, owner);
    await capture(result, stale);
    assert.deepEqual(calls.map((call) => call.method), ["memory_search"]);
  });

  it("drops incomplete and private turns, injected content, tool stops and missing current requests", async () => {
    const { prepare, capture, calls } = fixture({ recall: { mode: "off" } });
    for (const event of [
      { ...result, success: false }, { ...result, messages: [] }, { ...result, runId: "other" },
      { ...result, messages: [{ role: "tool", content: "secret" }] },
      { ...result, messages: [{ role: "assistant", content: "<octop_memory_context>echo" }] },
      { ...result, messages: [{ role: "assistant", content: "draft", stopReason: "toolUse" }] },
    ]) {
      await prepare(request, owner);
      await capture(event, owner);
    }
    await prepare({ prompt: "history" }, owner);
    await capture(result, owner);
    await prepare({ ...request, currentUserMessage: "" }, owner);
    await capture(result, owner);
    assert.deepEqual(calls, []);
    for (const overrides of [{ profile: "privacy" as const }, { capture: { agent_end_hook: false } }]) {
      const f = fixture({ ...overrides, recall: { mode: "tool_hint" } });
      await f.prepare(request, owner);
      await f.capture(result, owner);
      assert.deepEqual(f.calls, []);
    }
  });

  it("keeps remote failures out of logs and replies without local fallback", async () => {
    const { prepare, capture, bridge, warnings } = fixture();
    bridge.call = async () => { throw new Error("sensitive upstream details"); };
    assert.equal(await prepare(request, owner), undefined);
    await capture(result, owner);
    assert.equal(warnings.length, 2);
    assert.doesNotMatch(JSON.stringify(warnings), /sensitive/);
  });

  it("registers one authorized prefetch path and rechecks authority before returning explicit hits", async (t) => {
    const handlers = new Map<string, (event: unknown, ctx?: MemoryAccessContext) => unknown>();
    const capabilities: RegisterMemoryCapabilityOptions[] = [];
    const factories: Array<(ctx: MemoryAccessContext) => AnyAgentTool | null> = [];
    let chat = false;
    const api = {
      id: "octopmemory", name: "OctopMemory", pluginConfig: cfg,
      on: (event, fn) => handlers.set(event, fn),
      registerMemoryCapability: (capability) => capabilities.push(capability),
      registerTool: (fn) => factories.push(fn),
      registerCli() {},
      registerCommand() { chat = true; },
    } satisfies OpenClawPluginApi;
    plugin.register(api);
    assert.equal(chat, false);
    assert.equal(capabilities[0]?.recallPrefetcher, undefined);
    assert.equal(capabilities[0]?.flushPlanResolver({}), null);
    assert.deepEqual([...handlers.keys()].sort(), ["agent_end", "before_prompt_build"]);
    assert.equal(factories.length, 2);
    assert.ok(factories.every((factory) => factory({}) === null));
    let revoked = false;
    const ctx = { ...owner, assertInvocationCurrent() { if (revoked) throw new Error("revoked"); } };
    t.mock.method(BridgeClient.prototype, "start", async () => {});
    t.mock.method(BridgeClient.prototype, "call", async (method: string) => {
      if (method === "memory_get") revoked = true;
      return { hits };
    });
    const search = factories[0]!(ctx)!;
    const get = factories[1]!(ctx)!;
    const signal = new AbortController().signal;
    const response = await search.execute("tool", { query: "db" }, signal) as { details: { hits: unknown[] } };
    assert.deepEqual(response.details.hits, hits);
    await assert.rejects(get.execute("tool", { path: "atom/id.md" }, signal), /revoked/);
  });
});
