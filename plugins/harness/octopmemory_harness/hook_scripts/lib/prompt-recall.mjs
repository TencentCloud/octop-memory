import { beforeTurn, hookOutput } from "./octop-memory-client.mjs";

// Codex and CodeBuddy use the same event and the same continuation guards.
function readUserPrompt(input) {
  if (input?.hook_event_name && input.hook_event_name !== "UserPromptSubmit") return;
  if (input?.agent_id || input?.is_internal_continuation || input?.is_truncation_recovery) return;
  return input?.prompt;
}

export function recallPrompt(log, options = {}) {
  return beforeTurn(log, {
    readPrompt: readUserPrompt,
    render: (text) => hookOutput("UserPromptSubmit", text),
    ...options,
  });
}
