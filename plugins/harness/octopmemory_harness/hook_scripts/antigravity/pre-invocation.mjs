#!/usr/bin/env node
import { beforeTurn, makeLogger } from "../lib/octop-memory-client.mjs";
import { begin } from "./turn.mjs";

// PreInvocation runs before every model call. Inject once for this user step.
let injected = false;
await beforeTurn(makeLogger("pre.antigravity"), {
  readPrompt: begin,
  render(text) {
    injected = true;
    return JSON.stringify({ injectSteps: [{ systemMessage: { systemMessage: text } }] });
  },
});
if (!injected) process.stdout.write("{}\n");
