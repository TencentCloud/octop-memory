// octopmemory — OpenClaw native memory plugin entry.
//
// kind: "memory" — occupies `plugins.slots.memory` exclusively (D3
// Replace mode of the host memory design, locked 2026-06-04).
//
// Architecture:
//   ┌─────────────────────────────────────────────────────────────┐
//   │ OpenClaw host                                               │
//   │  ├── recallPrefetcher ──► adapter.beforeTurn (hybrid)       │
//   │  ├── promptBuilder ─────► sync prompt section               │
//   │  ├── flushPlanResolver ─► static (flush-plan.ts, sync)      │
//   │  ├── memory_search tool ─► Python bridge (search recall)    │
//   │  ├── memory_get tool ────► Python bridge (path projection)  │
//   │  └── agent_end hook ────► adapter.afterTurn (auto-capture)  │
//   └─────────────────────────────────────────────────────────────┘
//                                  │ stdin/stdout JSON-RPC
//                                  ▼
//                       octopmemory-bridge (Python)
//                                  │
//                                  ▼
//                    local store or remote MCP space
//
// The first tool or hook starts the shared bridge. Hosts supporting chat
// commands also warm it in the background during registration. The optional
// host_files watcher runs inside the bridge process.

import { homedir } from "node:os";

import { OpenClawAdapter } from "./adapter.js";
import { BridgeClient } from "./bridge.js";
import { registerChatCommand } from "./chat-command.js";
import { type EffectiveOctopMemoryConfig, type OctopMemoryPluginConfig, resolveEffectiveConfig } from "./config.js";
import { makeFlushPlanResolver } from "./flush-plan.js";
import { makePromptSectionBuilder } from "./prompt-section.js";
import { assertRemoteAccess } from "./remote-turns.js";
import {
  type AnyAgentTool,
  type OpenClawPluginApi,
  type OpenClawPluginToolContext,
  type ToolJsonSchema,
  definePluginEntry,
} from "./sdk-shim.js";

// ---------------------------------------------------------------------------
// Tool schemas — verbatim copies of memory-core's MemorySearchSchema /
// MemoryGetSchema (extensions/memory-core/index.ts) so any host that
// already supports memory-core's contract keeps working with us.
// ---------------------------------------------------------------------------

const MEMORY_SEARCH_SCHEMA: ToolJsonSchema = {
  type: "object",
  properties: {
    query: { type: "string" },
    maxResults: { type: "integer", minimum: 1 },
    minScore: { type: "number" },
    corpus: { type: "string", enum: ["memory", "wiki", "all", "sessions"] },
  },
  required: ["query"],
  additionalProperties: false,
};

const MEMORY_GET_SCHEMA: ToolJsonSchema = {
  type: "object",
  properties: {
    path: { type: "string" },
    from: { type: "integer", minimum: 1 },
    lines: { type: "integer", minimum: 1 },
    corpus: { type: "string", enum: ["memory", "wiki", "all"] },
  },
  required: ["path"],
  additionalProperties: false,
};

// ---------------------------------------------------------------------------
// Plugin config helpers
// ---------------------------------------------------------------------------

function readPluginCfg(api: OpenClawPluginApi): OctopMemoryPluginConfig {
  return (api.pluginConfig ?? {}) as OctopMemoryPluginConfig;
}

function namespaceFor(api: OpenClawPluginApi, cfg: EffectiveOctopMemoryConfig): string {
  if (cfg.namespace) return cfg.namespace;
  // Fallback: when the host doesn't supply a namespace, derive it
  // from the plugin id. The OpenClaw shell can override via config
  // when it has a stable user identity.
  return `openclaw__${api.id ?? "default"}`;
}

function defaultOpenClawWorkspace(): string {
  const profile = process.env.OPENCLAW_PROFILE?.trim();
  if (profile && profile !== "default") {
    return `${homedir()}/.openclaw/workspace-${profile}`;
  }
  return `${homedir()}/.openclaw/workspace`;
}

// ---------------------------------------------------------------------------
// Lazy bridge — one per plugin instance, started on first need.
// ---------------------------------------------------------------------------

function makeBridgeFactory(api: OpenClawPluginApi, cfg: EffectiveOctopMemoryConfig): () => Promise<BridgeClient> {
  let cached: BridgeClient | null = null;
  let pending: Promise<BridgeClient> | null = null;

  return async () => {
    if (cached) {
      await cached.start();
      return cached;
    }
    if (pending) return pending;

    const client = new BridgeClient({
      namespace: namespaceFor(api, cfg),
      backend: cfg.backend,
      remoteConfig: cfg.remote_config,
      command: cfg.bridge.command,
      python: cfg.bridge.python,
      logLevel: cfg.bridge.log_level,
      spawnTimeoutMs: cfg.bridge.spawn_timeout_ms,
      dbPath: cfg.db_path,
      hostFilesRoot: cfg.capture.host_files_watcher ? (cfg.host_files_root ?? defaultOpenClawWorkspace()) : undefined,
      hostFilesAllow: cfg.host_files_allow,
      config: {
        profile: cfg.profile,
        mode: cfg.mode,
        recall: cfg.recall,
        capture: cfg.capture,
        privacy: cfg.privacy,
        llm: cfg.llm,
        extraction: cfg.extraction,
      },
      // Single-argument form: some hosts treat logger.info printf-style and
      // drop extra args, which swallowed bridge tracebacks entirely.
      onStderr: (line) => {
        if (cfg.backend !== "remote") api.logger?.info?.(`[octopmemory-bridge] ${line}`);
      },
    });
    pending = client.start().then(() => {
      cached = client;
      return client;
    });
    try {
      return await pending;
    } finally {
      pending = null;
    }
  };
}

// ---------------------------------------------------------------------------
// Tool factories
// ---------------------------------------------------------------------------

function makeMemorySearchTool(getBridge: () => Promise<BridgeClient>, threadId?: string): AnyAgentTool {
  return {
    label: "Memory Search",
    name: "memory_search",
    description:
      "Search octopmemory's structured atoms, manual tree notes, raw events, and indexed host memory files. " +
      "Returns ranked snippets with source paths; atom, raw, and indexed host-file paths can be opened via memory_get.",
    parameters: MEMORY_SEARCH_SCHEMA,
    execute: async (_toolCallId, params) => {
      const bridge = await getBridge();
      // thread_id rides along so the Python side can resolve
      // co-references against the thread's active-entity stack and
      // use the per-thread recall cache. Not part of the agent-facing
      // schema — injected from the tool-registration context.
      return await bridge.call("memory_search", {
        ...(params as Record<string, unknown>),
        thread_id: threadId ?? null,
      });
    },
  };
}

function bindTool(
  tool: AnyAgentTool,
  ctx: OpenClawPluginToolContext,
  remote: boolean,
  getBridge: () => Promise<BridgeClient>,
): AnyAgentTool | null {
  if (!remote) return tool;
  if (ctx?.memoryAudience?.kind !== "owner-private" || ctx.memoryAudience.agentId !== ctx.agentId) return null;
  return {
    ...tool,
    description: tool.name === "memory_search"
      ? "Search shared Octop Memory. Use returned paths with memory_get."
      : "Open a path returned by memory_search in the same shared space.",
    execute: async (_id, params) => {
      assertRemoteAccess(ctx);
      const bridge = await getBridge();
      assertRemoteAccess(ctx);
      const details = await bridge.call(tool.name, tool.name === "memory_search"
        ? { ...params, session_id: ctx.sessionId || ctx.sessionKey, thread_id: ctx.sessionId || ctx.sessionKey }
        : params);
      assertRemoteAccess(ctx);
      return { content: [{ type: "text", text: JSON.stringify(details) }], details };
    },
  };
}

function makeMemoryGetTool(getBridge: () => Promise<BridgeClient>): AnyAgentTool {
  return {
    label: "Memory Get",
    name: "memory_get",
    description:
      "Read a specific memory document by path. Paths are virtual (atom/<id>.md, " +
      "page/<entity>.md, raw/<date>/<id>.md) or real host files (memory/<date>.md, " +
      "MEMORY.md). Optional `from` / `lines` slice the document; the response " +
      "includes truncation + continuation hints.",
    parameters: MEMORY_GET_SCHEMA,
    execute: async (_toolCallId, params) => {
      const bridge = await getBridge();
      return await bridge.call("memory_get", params as Record<string, unknown>);
    },
  };
}

// ---------------------------------------------------------------------------
// OpenClaw turn hooks
// ---------------------------------------------------------------------------

function registerAgentEnd(api: OpenClawPluginApi, adapter: OpenClawAdapter): void {
  if (adapter.remote) api.on("before_prompt_build", adapter.remote.prepare);
  if (!adapter.captureEnabled) {
    api.logger?.info?.("[octopmemory] agent_end auto-capture disabled by config");
    return;
  }
  api.on("agent_end", adapter.afterTurn);
}

// Keep the original helpers importable for standalone hook registrations.
export { flattenMessageContent } from "./adapter.js";

export function attachAgentEndHook(api: OpenClawPluginApi, getBridge: () => Promise<BridgeClient>): void {
  const cfg = resolveEffectiveConfig(readPluginCfg(api));
  registerAgentEnd(api, new OpenClawAdapter(cfg, getBridge, api.logger));
}

// ---------------------------------------------------------------------------
// CLI registration — native commands + admin Python fallback.
// ---------------------------------------------------------------------------

function registerCli(api: OpenClawPluginApi, getBridge: () => Promise<BridgeClient>): void {
  api.registerCli(
    async ({ program: _program }) => {
      // Implementation lives in cli.ts and is loaded lazily so plugin
      // startup doesn't import commander unless the CLI is actually used.
      const { registerOctopmemoryCli } = await import("./cli.js");
      registerOctopmemoryCli(_program, api, getBridge);
    },
    {
      descriptors: [
        {
          name: "octopmemory",
          description: "Inspect, search, show, reindex, and maintain OctopMemory.",
          hasSubcommands: true,
        },
      ],
    },
  );
}

// ---------------------------------------------------------------------------
// Plugin entry
// ---------------------------------------------------------------------------

export default definePluginEntry({
  id: "octopmemory",
  name: "OctopMemory",
  description: "Pluggable memory for OpenClaw (atom + tree + raw recall, FTS5-backed).",
  kind: "memory",
  register(api: OpenClawPluginApi) {
    const cfg = resolveEffectiveConfig(readPluginCfg(api));
    const getBridge = makeBridgeFactory(api, cfg);
    const adapter = new OpenClawAdapter(cfg, getBridge, api.logger);

    // Core capability — the slot-occupying registration.
    //
    // Why all four runtime methods intentionally return null/no-op:
    //
    // OpenClaw's bundled `memory-core` plugin owns its own
    // SQLite-on-disk store and exposes the runtime so the host can
    // *manage* that store (open/close indices, resolve backend
    // config). Our model is the inverse: we delegate everything to
    // the Python bridge subprocess, so the host has nothing to
    // manage on our behalf. We MUST still provide the four methods
    // (host calls them unconditionally) but they intentionally
    // return null / no-op — the host's "no backend to manage" path
    // is what we want.
    api.registerMemoryCapability({
      promptBuilder: makePromptSectionBuilder({
        // The real provider hook injects the query-specific context once.
        mode: adapter.remote && cfg.recall.mode === "hybrid" ? "tool_hint" : cfg.recall.mode,
        maxPromptChars: cfg.recall?.max_prompt_chars,
      }),
      ...(adapter.remote ? {} : { recallPrefetcher: adapter.beforeTurn }),
      flushPlanResolver: adapter.remote ? () => null : makeFlushPlanResolver({
        pluginOverrides: cfg.compaction,
      }),
      runtime: {
        // No file-shaped backend the host can introspect — point at
        // the bridge instead.
        resolveMemoryBackendConfig: () => null,
        // Host won't run a search manager — `memory_search` tool is
        // our path. Returning null tells the host "nothing to wire".
        getMemorySearchManager: async () => null,
        closeAllMemorySearchManagers: async () => undefined,
        closeMemorySearchManager: async () => undefined,
      },
    });

    // Tools — the agent-facing surface.
    api.registerTool((ctx) => bindTool(makeMemorySearchTool(getBridge, ctx?.sessionKey), ctx, !!adapter.remote, getBridge), {
      names: ["memory_search"],
    });
    api.registerTool((ctx) => bindTool(makeMemoryGetTool(getBridge), ctx, !!adapter.remote, getBridge), {
      names: ["memory_get"],
    });

    // Auto-capture (D52-C path B).
    registerAgentEnd(api, adapter);

    // CLI bridge.
    registerCli(api, getBridge);

    // Chat slash command (/octopmemory ...). The manifest commandAlias
    // only covers CLI routing; chat dispatch needs this runtime surface.
    // Slash commands lack a memory audience (e.g. an owner in a public room).
    if (!adapter.remote) registerChatCommand(api, getBridge);

    api.logger?.info?.(
      `[octopmemory] registered (profile=${cfg.profile}, mode=${cfg.mode}, recall=${cfg.recall.mode}, ` +
        `capture.agent_end=${cfg.capture.agent_end_hook}, ` +
        `capture.host_files=${cfg.capture.host_files_watcher})`,
    );
  },
});
