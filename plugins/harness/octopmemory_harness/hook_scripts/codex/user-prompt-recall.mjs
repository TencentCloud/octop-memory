#!/usr/bin/env node
import { makeLogger } from "../lib/octop-memory-client.mjs";
import { recallPrompt } from "../lib/prompt-recall.mjs";

if (process.env.OCTOP_MEMORY_WORKER !== "1") {
  await recallPrompt(makeLogger("urecall.codex"), { memoryGet: true });
}
