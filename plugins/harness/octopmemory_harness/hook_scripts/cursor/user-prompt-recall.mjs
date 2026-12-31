#!/usr/bin/env node
import { beforeTurn, hookOutput, makeLogger } from "../lib/octop-memory-client.mjs";

await beforeTurn(makeLogger("urecall.cursor"), {
  readPrompt: (input) => String(input?.prompt || input?.user_message || ""),
  render: (text) => hookOutput("beforeSubmitPrompt", text),
  includePath: false,
  memoryGet: true,
  timeoutMs: null, // The host owns this command's deadline.
});
