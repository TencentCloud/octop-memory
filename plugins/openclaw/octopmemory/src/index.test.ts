import assert from "node:assert/strict";
import { describe, it } from "node:test";

import { OpenClawAdapter } from "./adapter.js";
import type { BridgeClient } from "./bridge.js";
import { resolveEffectiveConfig } from "./config.js";
import pluginEntry from "./index.js";
import { attachAgentEndHook, flattenMessageContent } from "./index.js";
import type { OpenClawPluginApi, RegisterMemoryCapabilityOptions } from "./sdk-shim.js";

describe("flattenMessageContent", () => {
  it("passes plain strings through", () => {
    assert.equal(flattenMessageContent("你好，记住我用pnpm"), "你好，记住我用pnpm");
  });

  it("returns null for empty string", () => {
    assert.equal(flattenMessageContent(""), null);
  });

  it("extracts text blocks from block arrays", () => {
    const blocks = [
      { type: "text", text: "用户决定改用裸机部署" },
      { type: "tool_use", id: "t1", name: "bash", input: {} },
      { type: "text", text: "原因是性能问题" },
    ];
    assert.equal(flattenMessageContent(blocks), "用户决定改用裸机部署\n原因是性能问题");
  });

  it("accepts string items inside arrays", () => {
    assert.equal(flattenMessageContent(["part one", "part two"]), "part one\npart two");
  });

  it("returns null when the array has no text", () => {
    const blocks = [{ type: "image", source: {} }, { type: "tool_use" }];
    assert.equal(flattenMessageContent(blocks), null);
  });

  it("returns null for non-string non-array content", () => {
    assert.equal(flattenMessageContent({ unexpected: true }), null);
    assert.equal(flattenMessageContent(undefined), null);
    assert.equal(flattenMessageContent(null), null);
  });
});

// ---------------------------------------------------------------------------
// attachAgentEndHook — capture + extraction trigger wiring
// ---------------------------------------------------------------------------

type Handler = (ctx: unknown) => unknown | Promise<unknown>;

function makeFakeApi(pluginConfig: Record<string, unknown>): {
  api: OpenClawPluginApi;
  handlers: Map<string, Handler>;
  warnings: unknown[][];
} {
  const handlers = new Map<string, Handler>();
  const warnings: unknown[][] = [];
  const api = {
    id: "octopmemory",
    name: "OctopMemory",
    pluginConfig,
    logger: {
      debug: () => undefined,
      info: () => undefined,
      warn: (...args: unknown[]) => warnings.push(args),
    },
    on: (eventName: string, handler: Handler) => {
      handlers.set(eventName, handler);
    },
  } as unknown as OpenClawPluginApi;
  return { api, handlers, warnings };
}

function makeFakeBridge(failOn?: string): {
  bridge: BridgeClient;
  calls: Array<{ method: string; params: Record<string, unknown> }>;
} {
  const calls: Array<{ method: string; params: Record<string, unknown> }> = [];
  const bridge = {
    call: async (method: string, params: Record<string, unknown>) => {
      calls.push({ method, params });
      if (method === failOn) throw new Error(`${method} failed`);
      return {};
    },
  } as unknown as BridgeClient;
  return { bridge, calls };
}

const AGENT_END_CTX = {
  sessionId: "sess-42",
  threadId: "thread-1",
  messages: [
    { role: "user", content: "记住：部署用裸机，不用容器" },
    { role: "assistant", content: "好的，已记录" },
  ],
};

describe("OpenClawAdapter", () => {
  it("keeps the recall, capture and extraction contracts across detached host callbacks", async () => {
    const cfg = resolveEffectiveConfig({
      recall: { mode: "hybrid" },
      llm: { endpoint: "https://api.example.com/v1", model: "small" },
    });
    const calls: Array<{ method: string; params: Record<string, unknown> }> = [];
    const bridge = {
      async call(method: string, params: Record<string, unknown>) {
        calls.push({ method, params });
        if (method === "memory_search") {
          return {
            hits: [
              { layer: "raw", path: "raw/sensitive.md", snippet: "Unreviewed" },
              { layer: "atom", path: "atom/approved.md", snippet: "Approved" },
            ],
          };
        }
        return {};
      },
    };
    const { beforeTurn, afterTurn } = new OpenClawAdapter(cfg, async () => bridge);
    const hits = await beforeTurn({
      query: "What database?",
      threadId: "thread-1",
      availableTools: new Set(),
      citationsMode: "auto",
    });
    assert.deepEqual(hits.map((hit) => hit.snippet), ["Approved"]);
    await afterTurn({
      sessionId: "sess-42",
      threadId: "thread-1",
      userId: "user-1",
      messages: [
        { role: "user", content: "What database?" },
        { role: "tool", content: "database catalog" },
        { role: "assistant", content: [{ type: "image" }, { type: "text", text: "PostgreSQL" }] },
      ],
    });
    assert.deepEqual(calls, [
      {
        method: "memory_search",
        params: { query: "What database?", thread_id: "thread-1", atomOnly: true, maxResults: 5, corpus: "all" },
      },
      {
        method: "capture",
        params: {
          session_id: "sess-42",
          thread_id: "thread-1",
          user: "user-1",
          host: "openclaw",
          events: [
            { event_type: "user_message", content: "What database?", payload: { role: "user" } },
            { event_type: "tool_result", content: "database catalog", payload: { role: "tool" } },
            { event_type: "assistant_message", content: "PostgreSQL", payload: { role: "assistant" } },
          ],
        },
      },
      { method: "extract", params: { session_id: "sess-42" } },
    ]);
  });

  it("keeps the bridge lazy when hooks are disabled or receive no usable content", async () => {
    let starts = 0;
    const getBridge = async () => {
      starts++;
      return makeFakeBridge().bridge;
    };
    const cfg = { capture: { agent_end_hook: false } };
    const { api, handlers } = makeFakeApi(cfg);
    attachAgentEndHook(api, getBridge);
    assert.equal(handlers.has("agent_end"), false);
    const adapter = new OpenClawAdapter(resolveEffectiveConfig(cfg), getBridge);
    await adapter.afterTurn(AGENT_END_CTX);
    const hits = await adapter.beforeTurn({
      query: "What database?",
      availableTools: new Set(),
      citationsMode: "auto",
    });
    assert.deepEqual(hits, []);

    const active = new OpenClawAdapter(resolveEffectiveConfig({}), getBridge);
    await active.afterTurn({ messages: [{ role: "user", content: [{ type: "image" }] }] });
    assert.equal(starts, 0);
  });
});

describe("attachAgentEndHook", () => {
  it("captures then triggers extract when llm endpoint is configured", async () => {
    const { api, handlers } = makeFakeApi({
      llm: { endpoint: "https://api.example.com/v1", model: "small" },
    });
    const { bridge, calls } = makeFakeBridge();
    attachAgentEndHook(api, async () => bridge);

    await handlers.get("agent_end")?.(AGENT_END_CTX);

    assert.deepEqual(
      calls.map((c) => c.method),
      ["capture", "extract"],
    );
    assert.equal(calls[1].params.session_id, "sess-42");
  });

  it("does not trigger extract without llm endpoint", async () => {
    const { api, handlers } = makeFakeApi({});
    const { bridge, calls } = makeFakeBridge();
    attachAgentEndHook(api, async () => bridge);

    await handlers.get("agent_end")?.(AGENT_END_CTX);

    assert.deepEqual(
      calls.map((c) => c.method),
      ["capture"],
    );
  });

  it("respects capture.extract_on_agent_end=false", async () => {
    const { api, handlers } = makeFakeApi({
      llm: { endpoint: "https://api.example.com/v1", model: "small" },
      capture: { extract_on_agent_end: false },
    });
    const { bridge, calls } = makeFakeBridge();
    attachAgentEndHook(api, async () => bridge);

    await handlers.get("agent_end")?.(AGENT_END_CTX);

    assert.deepEqual(
      calls.map((c) => c.method),
      ["capture"],
    );
  });

  it("skips extract when sessionId is missing", async () => {
    const { api, handlers } = makeFakeApi({
      llm: { endpoint: "https://api.example.com/v1", model: "small" },
    });
    const { bridge, calls } = makeFakeBridge();
    attachAgentEndHook(api, async () => bridge);

    await handlers.get("agent_end")?.({ ...AGENT_END_CTX, sessionId: undefined });

    assert.deepEqual(
      calls.map((c) => c.method),
      ["capture"],
    );
  });

  it("does not extract when capture fails", async () => {
    const { api, handlers, warnings } = makeFakeApi({
      llm: { endpoint: "https://api.example.com/v1", model: "small" },
    });
    const { bridge, calls } = makeFakeBridge("capture");
    attachAgentEndHook(api, async () => bridge);

    await handlers.get("agent_end")?.(AGENT_END_CTX);

    assert.deepEqual(
      calls.map((c) => c.method),
      ["capture"],
    );
    assert.equal(warnings.length, 1);
  });

  it("extraction failure only warns and does not throw", async () => {
    const { api, handlers, warnings } = makeFakeApi({
      llm: { endpoint: "https://api.example.com/v1", model: "small" },
    });
    const { bridge, calls } = makeFakeBridge("extract");
    attachAgentEndHook(api, async () => bridge);

    await handlers.get("agent_end")?.(AGENT_END_CTX);

    assert.deepEqual(
      calls.map((c) => c.method),
      ["capture", "extract"],
    );
    assert.equal(warnings.length, 1);
  });
});

describe("plugin registration", () => {
  it("binds both callbacks to the memory capability and agent_end hook", async () => {
    const handlers = new Map<string, Handler>();
    const capabilities: RegisterMemoryCapabilityOptions[] = [];
    const api = {
      id: "octopmemory",
      name: "OctopMemory",
      pluginConfig: { recall: { mode: "hybrid" } },
      logger: {
        debug: () => undefined,
        info: () => undefined,
        warn: () => undefined,
        error: () => undefined,
      },
      registerMemoryCapability: (opts: RegisterMemoryCapabilityOptions) => {
        capabilities.push(opts);
      },
      registerTool: () => undefined,
      registerCli: () => undefined,
      on: (name: string, handler: Handler) => handlers.set(name, handler),
    } as unknown as OpenClawPluginApi;

    pluginEntry.register(api);

    assert.equal(capabilities.length, 1);
    const [capability] = capabilities;
    assert.equal(typeof capability?.promptBuilder, "function");
    assert.ok(capability?.recallPrefetcher);
    const atom = { path: "atom/current.md", layer: "atom", snippet: "Approved." };
    const hits = await capability.recallPrefetcher({
      availableTools: new Set(),
      citationsMode: "auto",
      recallResults: [atom, { path: "raw/discard.md", layer: "raw", snippet: "Raw." }],
    });
    assert.deepEqual(hits, [atom]);
    assert.equal(typeof handlers.get("agent_end"), "function");
    await handlers.get("agent_end")?.({ messages: [] });
  });
});
