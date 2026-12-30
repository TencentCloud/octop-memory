# Octop Memory for Wally Harness and hosted CodeBuddy

**English** · [中文](README_CN.md)

One Wally Open extension serves both chat paths through the
[Octop Memory HTTP MCP server](../../SERVER.md). It uses Wally's FastAPI, HTTPX and
database connection. Wally needs no Octop Python package. Use the
[standalone hooks](../harness/README.md#codebuddy-cli) only for CodeBuddy outside
Wally. Installing both on the same conversation can duplicate recall and capture.

**Before upgrading from a capture-only version**, check your settings. Both `recall` and `extract` default
to `true`, even for existing configurations. To keep capture only, set both to `false`
before installation. Let pending approvals and uploads finish first. Changing
`extract`, the MCP URL, space or token starts at the latest message and skips pending
turns. Restart Wally after changing code or settings. Hot reload is unsupported.

## Install or upgrade

1. For server-side extraction, configure `llm.endpoint`, `llm.model` and the key named by
   `llm.api_key_env` on the memory server and restart it. Create a separate space and
   dedicated `read,write` token for each Wally owner. Reserve `review` for a separate
   reviewer. The server checks the token against `X-Octop-Space`.
2. Store this JSON outside extension directories, repositories and CLI workspaces.
   Allow only the Wally service account to read it. Use exact Wally account names in
   `owners` and a stable `instance` unique to that Wally database. Both switches apply to
   every listed owner. Capture stays enabled when both are off.

   ```json
   {
     "url": "https://memory.example.com/mcp/",
     "instance": "wally-primary",
     "recall": true,
     "extract": true,
     "owners": {
       "alice": {"space": "alice-private", "token": "<alice-read-write-token>"}
     }
   }
   ```

3. Set `OCTOP_WALLY_CONFIG` in the **Wally server** environment to the absolute path of
   the JSON file. With Docker, mount it read-only and use a URL reachable from that
   container. Use HTTPS across hosts. Leave Wally extensions enabled. Without the
   variable the extension is idle.
4. Choose one installation method. To use the [unified CLI](../../docs/integrations.md#install-a-host-adapter),
   run `python -m pip install 'octop-memory[cli]>=1.0.10'`. Run the first command below as the Wally service
   account to install directly. The second command creates a ZIP to upload in the Wally extension manager.
   Review any differing files before adding `--force` to replace them.

   ```sh
   octop-memory install wally --data-dir "${WALLY_DATA_DIR:?set the existing Wally data directory}"
   # Or export the extension for upload
   octop-memory install wally --zip wally.zip
   ```

   Manual installation from the octop-memory checkout also works. Copy the two runtime
   files into the existing Wally data directory or put them at the root of a ZIP.
   Keep the extension ID and restart Wally after installation.

   ```sh
   target="${WALLY_DATA_DIR:?set the existing Wally data directory}/extensions/octop-memory-capture"
   mkdir -p "$target"
   cp plugins/wally/backend.py plugins/wally/wally-extension.yaml "$target/"
   ```

## Verify the default flow

1. In a test space, state a lasting preference with a distinctive keyword in a new
   Harness or hosted CodeBuddy chat. After the reply, allow a background scan to run.
   From an MCP client with read access, call `memory_raws(query="<keyword>")`. Check
   the prompt and answer with `memory_raws(session_id="<returned session_id>")`.
   Expect `wally-harness:server:` or `wally-codebuddy:server:`. With `extract=false`,
   session IDs omit `server:` so earlier capture-only records stay out of extraction.
2. Check `memory_candidates(session_id="<returned session_id>")` separately. As in Codex
   server mode, `memory_capture(extract=true)` requests extraction of new events with
   `promote=false`. Raw capture can succeed even if the model is unavailable or finds
   no durable facts.
3. With a separately authorized reviewer, check the evidence and call
   `memory_promote(candidate_ids=["<id>"])` for a valid candidate. Check the result.
   Existing promotion rules apply. The extension grants no approval and registers
   no agent tools.
4. Once the Atom is active, confirm it with `memory_search(query="<keyword>", corpus="atom")`.
   Start a new chat as the same owner on the other path. Ask about the keyword without
   giving the answer. Check the model input for the matching `[octop memory search]`
   block using test data only.

## Operations and limits

- With `recall=true`, ordinary prompts go to `memory_search` after the owner check.
  Up to five active Atom snippets are added to the Harness prefix or CodeBuddy prompt.
  Empty results, errors or a two-second timeout let the turn continue without recall.
  Snippets may be visible in CLI arguments, session history and model requests. Use
  only spaces appropriate for those destinations.
- Every two seconds a worker starts a scan for each owner without a scan in progress.
  First use skips history. It sends adjacent user text and successful replies through the
  server's filtering and redaction rules. Streaming approvals stay pending. Failed,
  stopped, slash-command, tracked task and repository plan replies are excluded,
  as are active SOP conversations, repository child conversations and generated
  autopilot choices. Tool, attachment and reasoning fields are omitted. Anything
  pasted into visible messages remains part of the text.
- Persist `<data_dir>/octop-memory-capture/`. Its checkpoints hold message IDs and
  an activation marker. Failed uploads retry on later scans. Retain the same settings
  and credentials for retries. Lost checkpoints or reactivation start at the latest
  message. Removing an owner and later restoring the same credentials can resume
  an old checkpoint. Issue a new token to start fresh.
- Disabling the extension pauses future lookups and capture. Private session files
  retain previously injected memory blocks, which can persist in resumed chats.
  Restart after enabling if it was disabled at startup. To uninstall, disable it,
  remove the extension, configuration and environment variable, restart Wally and
  revoke its tokens. Octop records remain.
- Tested with Wally Open `8567ac1` on SQLite, real Harness and hosted CodeBuddy 2.173.0
  using local mock models. Retest after Wally upgrades. Capture depends on the chat
  schema and recall wraps `harness_adapter.prepare_harness_message` and
  `cli_turn.start` in process. Direct SDK calls are outside this integration.
  Wally's own PostgreSQL backend is unverified. Concurrent commits out of ID order
  may cause missed turns.
