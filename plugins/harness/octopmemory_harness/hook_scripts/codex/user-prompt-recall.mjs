#!/usr/bin/env node
import { makeLogger } from "../lib/octop-memory-client.mjs";
import { recallPrompt } from "../lib/prompt-recall.mjs";

await recallPrompt(makeLogger("urecall.codex"), { memoryGet: true });
