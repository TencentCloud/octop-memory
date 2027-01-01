#!/usr/bin/env node
import { beforeTurn, makeLogger } from "../lib/octop-memory-client.mjs";

// Claude Code injects command stdout as plain text on UserPromptSubmit.
await beforeTurn(makeLogger("urecall.claude-code"), {
  readPrompt: (input) => String(input?.prompt || ""),
  render: (text) => text,
  includePath: false,
  memoryGet: true,
  timeoutMs: null, // The host owns this command's deadline.
});
