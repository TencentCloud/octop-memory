import { makeHybridRecallPrefetcher } from "./auto-recall.js";
import type { BridgeClient } from "./bridge.js";
import type { EffectiveOctopMemoryConfig } from "./config.js";
import { RemoteTurns } from "./remote-turns.js";
import type { MemoryAccessContext, MemoryRecallPrefetcher } from "./sdk-shim.js";

/**
 * One adapter per plugin registration. Both callbacks can be passed directly
 * to the host and share the same bridge as the explicit memory tools.
 */
export class OpenClawAdapter {
  readonly beforeTurn: MemoryRecallPrefetcher;
  readonly captureEnabled: boolean;
  readonly remote?: RemoteTurns;
  private readonly extractEnabled: boolean;

  constructor(
    cfg: EffectiveOctopMemoryConfig,
    private readonly getBridge: () => Promise<Pick<BridgeClient, "call">>,
    private readonly logger?: { warn?: (...args: unknown[]) => void },
  ) {
    if (cfg.backend === "remote") this.remote = new RemoteTurns(cfg, getBridge, logger);
    // Remote prefetch needs the authority supplied by before_prompt_build.
    this.beforeTurn = this.remote ? async () => [] : makeHybridRecallPrefetcher(cfg, getBridge, logger);
    this.captureEnabled = cfg.capture.agent_end_hook !== false && (!this.remote || cfg.privacy.store_raw_content);
    this.extractEnabled = cfg.capture.extract_on_agent_end !== false && Boolean(cfg.llm?.endpoint);
  }

  readonly afterTurn = async (rawCtx: unknown, context?: MemoryAccessContext): Promise<void> => {
    if (!this.captureEnabled) return;
    if (this.remote) return this.remote.capture(rawCtx, context);
    const ctx = (rawCtx ?? {}) as Record<string, unknown>;
    try {
      const messages = Array.isArray(ctx.messages) ? (ctx.messages as Array<Record<string, unknown>>) : [];
      if (messages.length === 0) return;

      const events = messages
        .map((m) => {
          const role = typeof m.role === "string" ? m.role : "user";
          const content = flattenMessageContent(m.content);
          if (!content) return null;
          return {
            event_type: roleToEventType(role),
            content,
            payload: { role },
          };
        })
        .filter((x): x is { event_type: string; content: string; payload: { role: string } } => x !== null);

      if (events.length === 0) return;

      const bridge = await this.getBridge();
      await bridge.call("capture", {
        session_id: ctx.sessionId ?? null,
        thread_id: ctx.threadId ?? null,
        user: ctx.userId ?? null,
        host: "openclaw",
        events,
      });
    } catch (err) {
      // Capture failure must never block the agent's reply.
      this.logger?.warn?.("[octopmemory] agent_end capture failed:", err);
      return;
    }

    // The bridge owns extraction and promotion policy. A failed call
    // leaves the captured events available to the next agent_end.
    const sessionId = typeof ctx.sessionId === "string" && ctx.sessionId ? ctx.sessionId : null;
    if (!this.extractEnabled || !sessionId) return;
    try {
      const bridge = await this.getBridge();
      await bridge.call("extract", { session_id: sessionId });
    } catch (err) {
      this.logger?.warn?.("[octopmemory] agent_end extraction failed:", err);
    }
  };
}

/**
 * Normalize a message `content` field to plain text.
 *
 * OpenClaw / Claude-style transcripts carry either a plain string or an
 * array of content blocks (`{ type: "text", text }`, tool blocks, image
 * blocks, ...). Only text is durable memory material — other block
 * types are skipped rather than dropping the whole message.
 */
export function flattenMessageContent(content: unknown): string | null {
  if (typeof content === "string") {
    return content || null;
  }
  if (!Array.isArray(content)) return null;
  const parts: string[] = [];
  for (const block of content) {
    if (typeof block === "string") {
      if (block) parts.push(block);
      continue;
    }
    if (block && typeof block === "object") {
      const rec = block as Record<string, unknown>;
      if (typeof rec.text === "string" && rec.text) {
        parts.push(rec.text);
      }
    }
  }
  const joined = parts.join("\n").trim();
  return joined || null;
}

function roleToEventType(role: string): string {
  switch (role) {
    case "user":
      return "user_message";
    case "assistant":
      return "assistant_message";
    case "tool":
      return "tool_result";
    default:
      return "user_message";
  }
}
