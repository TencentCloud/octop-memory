# octop-memory-harness

**English** · [中文](README_CN.md)

Connect a terminal to the standalone HTTP MCP service. Codex, Claude Code, Cursor and [standalone CodeBuddy CLI](#codebuddy-cli) use turn hooks. Kiro prompts the model to search, DSH uses a native plugin and [Antigravity](#antigravity-mcp) supports MCP and native turn hooks. For hosted CodeBuddy use the [Wally extension](../wally/README.md).

## Unified CLI

The [host adapter installer](../../docs/integrations.md#install-a-host-adapter) ships with the terminal scripts
in `octop-memory` 1.0.10 and later. Run `python -m pip install 'octop-memory[cli]>=1.0.10'`, then
`octop-memory adapters`. With `OCTOP_MEMORY_TOKEN` set, use one command per installation.

```bash
octop-memory install codex --url http://127.0.0.1:8790/mcp/
```

This is equivalent to `octop-memory-harness install --terminals codex --url http://127.0.0.1:8790/mcp/`.
Either command writes the existing configuration and hook paths. Remove this registration
with `octop-memory uninstall codex`, using the same `--project <dir>` for a project installation.
Use the standalone installer below if you prefer the separate terminal package.

## One-line quick install

The legacy scripts fetch remote `main` by default. For local changes, use the local installation below. Set `OCTOP_MEMORY_TOKEN` privately on this machine first and replace the example endpoint.

macOS / Linux:

```bash
curl -fsSL https://raw.githubusercontent.com/TencentCloud/octop-memory/main/plugins/harness/install.sh \
  | sh -s -- --url https://memory.example.com/mcp/ --terminals codex
```

Windows PowerShell:

```powershell
irm https://raw.githubusercontent.com/TencentCloud/octop-memory/main/plugins/harness/install.ps1 -OutFile install.ps1
.\install.ps1 -Url https://memory.example.com/mcp/ -Terminals codex
```

The installer prefers `uvx` or `pipx` and falls back to a temporary `python3 -m venv` to install `octop-memory-harness`. Credentials are stored under the user directory. Unset the temporary variable after installation.

To let a local coding agent run the setup for you, copy the prompt in [`AI-SETUP.md`](./AI-SETUP.md) and supply your credentials locally.

## Manual installation

Choose `pip install octop-memory-harness` for the published installer or `python -m pip install ./plugins/harness` from this checkout. With a dedicated `OCTOP_MEMORY_TOKEN` set, run the command below.

```bash
octop-memory-harness install --terminals codex --url https://memory.example.com/mcp/
```

- `--terminals codex`: install for a specific terminal. Issue a separate token per terminal installation.
- `--project /path/to/repo` DSH is global only. For other terminals, limit registration to one repository (hook scripts and token `config.json` still live under your user directory).
- Uninstall: `octop-memory-harness uninstall [--terminals …] [--project …]`

The installer stores credentials in your home directory. Terminals with hooks use a private `config.json` file.

## Supported terminals

| Terminal | Hooks directory | Registration target | Behavior |
|---|---|---|---|
| Claude Code | `~/.claude/hooks-events/` | `~/.claude/settings.json` | `UserPromptSubmit` recall + `Stop` capture |
| Kiro | `~/.kiro/hooks/` | `~/.kiro/hooks/*.json` | Model prompted to search MCP and `Stop` capture. Configure MCP separately in project mode |
| DSH | — | `~/.dsh/bundles/dsh-octop-memory/` + profile | Native plugin `dsh-octop-memory` (npm-installed, in-process recall and capture without a hook bridge) |
| Codex | `~/.codex/hooks/` | `~/.codex/config.toml` (hooks can reuse existing `hooks.json`) | `UserPromptSubmit` recall + `Stop` capture. MCP exposes `memory_get` and `memory_save` |
| Cursor | `~/.cursor/hooks/` | `~/.cursor/hooks.json` | `beforeSubmitPrompt` recall and `stop` capture. No MCP tool registration |
| CodeBuddy CLI | `~/.codebuddy/octop-memory/` | `~/.codebuddy/settings.json` | `UserPromptSubmit` recall + `Stop` capture and server-side extraction |
| Antigravity | `~/.octop-memory/antigravity/<scope>/hooks/` | Global or project `hooks.json` and `mcp_config.json` | Fresh installs use `PreInvocation` recall and `Stop` capture by default. Read-only and MCP-only modes available |

The DSH native plugin is published in its own repository at <https://github.com/ArvinQi/dsh-octop-memory>.

## CodeBuddy CLI

Both hooks were tested with standalone `@tencent-ai/codebuddy-code` 2.173.0 and a local mock model.
For Wally Harness and Wally-hosted CodeBuddy, use only the [Wally extension](../wally/README.md).

CodeBuddy follows Codex's server-side extraction mode. `UserPromptSubmit` sends the prompt to
`memory_search(corpus="atom")` and adds matching active Atoms to the context. On `Stop`, a
background worker sends the user's text and final answer to `memory_capture` with
`source=codebuddy` and `extract=true`. Tool results and reasoning are excluded. The installer
does not register MCP tools for the agent or enable Codex self-extraction.

### Install or upgrade

1. Configure the [memory server](../../SERVER.md) with `llm.endpoint`, `llm.model` and the
   API key named by `llm.api_key_env` in the server environment. Restart the service.
   Set `OCTOP_MEMORY_TOKEN` locally to a dedicated `read,write` space token. Reserve `review`
   for a separate reviewer.
2. Use Node.js and Python 3.12+ (also Git Bash on Windows). Set `OCTOP_PYTHON` in the CLI
   environment to override the Python executable. With the [unified CLI](#unified-cli),
   run `octop-memory install codebuddy --url http://127.0.0.1:8790/mcp/`. For the standalone
   installer, run the following commands from the repository root. Reinstall the hooks when
   upgrading from capture only.

```bash
pip install --upgrade ./plugins/harness
octop-memory-harness install --terminals codebuddy --url http://127.0.0.1:8790/mcp/
```

Choose one scope. For project-only installation, add `--project <dir>`. The hook commands go
in `<dir>/.codebuddy/settings.local.json` and scripts and credentials stay in
`~/.codebuddy/octop-memory-projects/<hash>/`. Restart the CLI. Capture starts with the current
turn, even in a resumed session. Earlier `cb:<session_id>` records stay outside the new
`cb:server:<session_id>` extraction session. A failed upload can retry on the next `Stop`.

### Verify capture, extraction and recall

1. In a test space, state a lasting preference with a distinctive keyword. After the reply,
   check `octop-hook.log` in the hook directory for `source=codebuddy`, `http=200` and a
   positive `imported` count. Use the logged `session` value for `<session_id>` in an MCP client
   for that space and confirm the messages with `memory_raws(session_id="cb:server:<session_id>")`.
2. Check `memory_candidates(session_id="cb:server:<session_id>")` separately. The server
   requests extraction for new events with `promote=false`. Capture can succeed even if the
   model is unavailable or finds no durable facts.
3. Review the evidence with a separately authorized account. For a valid candidate, call
   `memory_promote(candidate_ids=["<id>"])` and check the result against the promotion rules.
4. Once the Atom is active, open a fresh session and ask about the keyword without repeating
   the answer. Look for `urecall.codebuddy` with a positive `hits` count and confirm the matching
   Atom with `memory_search(query="<keyword>", corpus="atom")`.

Run `octop-memory-harness uninstall --terminals codebuddy` with the same scope to remove both hooks.

## Antigravity MCP

Use an Antigravity version with [native hooks](https://antigravity.google/docs/hooks/), Node.js 18+ and Python 3.12+. Set `OCTOP_MEMORY_TOKEN` privately for this installation. Issue a dedicated `read,write` space token for full mode. Reserve review privileges for a separate reviewer.

```bash
octop-memory install antigravity --url http://127.0.0.1:8790/mcp/
```

The matching standalone installer also supports `octop-memory-harness install --terminals antigravity --url https://memory.example.com/mcp/`. Choose global or `--project <dir>` scope. Unset temporary environment variables after installation.

| Mode | Set before installation | What to check |
|---|---|---|
| Automatic recall and capture | Default on first install. Set `OCTOP_ANTIGRAVITY_MCP_ONLY=0` to upgrade an MCP-only installation | `PreInvocation` injects relevant Atoms. `Stop` captures this turn and requests server extraction |
| Automatic recall | `OCTOP_ANTIGRAVITY_READ_ONLY=1` with a `read` token | `PreInvocation` only, no `Stop` |
| MCP only | `OCTOP_ANTIGRAVITY_MCP_ONLY=1` | No turn hooks. Call `memory_search` and pass a hit's `path` to `memory_get` |

Reinstalling without a switch preserves the existing mode, including earlier MCP-only installations. Set only one switch at a time. All modes retain MCP tools. The server token controls actual tool permissions. **For read-only access, select read-only mode and issue a read-only token.** The installer does not infer scopes from a token.

- Global registration uses `~/.gemini/config/`. The endpoint and authorization header live in `mcp_config.json`, with enabled hooks in `hooks.json`.
- Project registration uses `.agents/`. The `mcp_config.json` entry starts a local Python stdio relay. Enabled hooks go in `hooks.json`. Credentials stay in your home directory. Install on each machine and inspect the workspace before trusting its hooks.
- Restart and inspect active events with `/hooks` in the CLI or `Customizations → Hooks` in the IDE. The hook directory is `~/.octop-memory/antigravity/<scope>/hooks/` where `<scope>` is `global` or a project path digest. Use `octop-hook.log` and the [verification steps](../../docs/integrations.md#activate-and-verify) to check repeated model calls in one turn for duplicate injection. Confirm that old turns and injected context stay out of new captures. Hooks accept transcripts only in the host's standard directories. Capture skips a turn if the last 4 MiB do not contain a complete exchange.
- Run `octop-memory uninstall antigravity` or `octop-memory-harness uninstall --terminals antigravity` in the original scope. Include the same `--project <dir>` for a project installation.

## Codex MCP

The installer registers Streamable HTTP MCP. `http_headers_helper` reads credentials from the `0600` local hook config so `~/.codex/config.toml` only stores the endpoint and helper command. The agent can expand recalled snippet paths with `memory_get` or save explicit facts with `memory_save`.

With a read/write token, you can set `OCTOP_CODEX_EXTRACTION=codex` before installing. After the `Stop` hook captures the turn, if there are citable user messages, the current Codex conversation model runs one review follow-up (using Codex model quota) and either skips or submits 1–3 evidence-backed facts via `memory_propose(facts=[...])`. Each fact states a single independently updatable fact, preference, or decision with the source message ID and verbatim quote. Explicit `memory_save` remains available. Set `OCTOP_CODEX_EXTRACTION=server` and reinstall to switch back to server-side extraction. Both installer and server must support candidate proposals.

**Background review with the Codex CLI.** Use an installer built from this checkout and set `OCTOP_MEMORY_TOKEN` privately to a dedicated read/write token. The installer must find `codex` on `PATH`. Check the CLI login and select a model the account can use without a custom provider in `config.toml`. The worker sends this turn's eligible user text and related memories to the model and consumes additional Codex quota.

```bash
codex login status
OCTOP_CODEX_EXTRACTION=codex-background \
  OCTOP_CODEX_BACKGROUND_MODEL=gpt-6-sol \
  octop-memory install codex --url http://127.0.0.1:8790/mcp/
```

The background model defaults to `gpt-6-sol`. To change it, set `OCTOP_CODEX_BACKGROUND_MODEL` to a model ID and repeat the command in the same installation scope. Leave `OCTOP_CODEX_PANEL_SYNC` off. The foreground chat keeps its own model, `memory_get` and `memory_save`. Stop queues the review without requesting a chat continuation. In an authorized test space, check the latest Codex review in Memory overview for the model and candidate count. A completed review can return zero candidates.

The worker starts on demand. Check `octop-hook.log` in the hook directory for completion or failure. The local queue stores turn metadata and evidence IDs. A later Stop can retry a failed job up to three times with the same connection and model. Losing a proposal reply can cost another model call. Jobs older than seven days are discarded when the queue is next opened. A failed review never switches to another extraction mode.

Codex self-extraction first calls `memory_codex_related`. Octop-assisted extraction reads rules and related records from the same service. The model evaluates intent and durability sentence by sentence, submitting only long-term facts, preferences, or requirements while skipping transient instructions and pure questions. Verified repeats add evidence to the existing memory. A proposed change, even an explicit correction, waits for human approval. The previous value remains active until approval and stays in the history afterward. If the evidence changes during review, reopen the draft before approving it.

For read-only credentials, set `OCTOP_CODEX_READ_ONLY=1` to expose only `memory_get` and disable session capture. After installation, restart the MCP connection under **Settings → MCP Servers** and verify tools with `/mcp`, then review and trust the new hooks under **Settings → Hooks** or `/hooks`.

## DSH compatibility

The native plugin `dsh-octop-memory` declares `dsh.engines.dsh` / `peerDependencies` in `package.json` (currently `>= 0.2.0`, verified on `0.2.2-rc.1`). If your local DSH version is too old, the plugin will not load and the install log will report the constraint.

## How transcripts are captured

Terminals parse transcripts locally. Antigravity identifies the current turn through its native hooks. The other terminals listed below pass newly appended bytes from `Stop` or `stop` to `lib/octop_ingest.py`, which parses terminal-specific JSONL into `user_message` / `assistant_message` events and calls `memory_capture(events=[...])`:

- Parsing runs client-side so the server keeps a single write path (`MemoryRuntime.capture`) with unified secret masking, echo stripping, and length bounds.
- Most hooks store byte offsets in `octop-transcript-state.json`. CodeBuddy writes each session atomically
  to `codebuddy/state/<digest>.json` inside the hook directory. Changing the URL or token starts
  a new capture boundary. A failed tool result leaves the upload pending even on HTTP 200.
- Supports Claude Code, Kiro, Codex, Cursor and CodeBuddy CLI JSONL formats (implemented in `octopmemory_harness/hook_scripts/lib/transcript.py`).

## Configuration

Shape of the installer-managed `config.json`:

```json
{
  "url": "https://memory.example.com/mcp/",
  "token": "omcp_…",
  "tokenHeader": "Authorization"
}
```

The server tracks usage per issued token. Revoking one client's token disables only that client while other terminals in the same space keep working.

## Verification

```bash
# Recall: before each prompt, the hook logs hits=… http=200
tail -f ~/.claude/hooks-events/octop-hook.log

# Capture: after Stop, expect imported=N http=200
tail -f ~/.claude/hooks-events/octop-hook.log
```

## Sanitization

Installers, hooks, and documentation contain no internal hostnames, personal identifiers, or credentials. You supply tokens at runtime.
