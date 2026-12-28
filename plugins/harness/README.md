# octop-memory-harness

**English** · [中文](README_CN.md)

Use the installer to connect a coding terminal to the standalone Octop Memory HTTP MCP service.
The server issues a separate token for each client. Claude Code, Codex, Cursor, Kiro, and DSH support
automatic recall and session capture. Antigravity supports explicit search and readback through MCP.

## One-line quick install

macOS / Linux:

```bash
curl -fsSL https://raw.githubusercontent.com/TencentCloud/octop-memory/main/plugins/harness/install.sh \
  | sh -s -- --url https://<memory-host>/mcp/ --token omcp_…
```

Windows PowerShell:

```powershell
irm https://raw.githubusercontent.com/TencentCloud/octop-memory/main/plugins/harness/install.ps1 -OutFile install.ps1
.\install.ps1 -Url https://<memory-host>/mcp/ -Token omcp_…
```

The installer prefers `uvx` or `pipx` and falls back to a temporary `python3 -m venv` to install `octop-memory-harness`. Tokens are passed only at runtime and never written to a repository.

To let a local coding agent run the setup for you, copy the prompt in [`AI-SETUP.md`](./AI-SETUP.md) and supply your credentials locally.

## Manual installation

```bash
pip install octop-memory-harness
# Or from this repository checkout:
pip install ./plugins/harness
```

Then run:

```bash
octop-memory-harness install \
  --url https://<memory-host>/mcp/ \
  --token omcp_…                     # Space-scoped token issued for this client
```

- `--terminals codex`: install for a specific terminal. Issue a separate token per terminal installation.
- `--project /path/to/repo`: register MCP/hooks only for a single repository (hook scripts and token `config.json` still live under your user directory).
- Uninstall: `octop-memory-harness uninstall [--terminals …] [--project …]`

The installer stores credentials in your home directory. Terminals with hooks use a private `config.json` file.

## Supported terminals

| Terminal | Hooks directory | Registration target | Behavior |
|---|---|---|---|
| Claude Code | `~/.claude/hooks-events/` | `~/.claude/settings.json` | `UserPromptSubmit` recall + `Stop` capture |
| Kiro | `~/.kiro/hooks/` | `~/.kiro/hooks/*.json` | Same as above |
| DSH | — | `~/.dsh/bundles/dsh-octop-memory/` + profile | Native plugin `dsh-octop-memory` (npm-installed, in-process recall and capture without a hook bridge) |
| Codex | `~/.codex/hooks/` | `~/.codex/config.toml` (hooks can reuse existing `hooks.json`) | `UserPromptSubmit` recall + `Stop` capture. MCP exposes `memory_get` and `memory_save` |
| Cursor | `~/.cursor/hooks/` | `~/.cursor/hooks.json` | Same as above |
| Antigravity | — | Global or project MCP configuration | Explicit search and readback |

The DSH native plugin is published in its own repository at <https://github.com/ArvinQi/dsh-octop-memory>.

## Antigravity MCP

Set `OCTOP_MEMORY_TOKEN` to the token for this client, then run
`octop-memory-harness install --terminals antigravity --url https://<memory-host>/mcp/`.

- A global installation stores the endpoint and authorization header in `~/.gemini/config/mcp_config.json`.
- With `--project <dir>`, the project's `.agents/mcp_config.json` registers a local Python stdio relay.
  The relay reads the endpoint and token from your home directory and connects to the HTTP MCP service.

Install on each machine. Reopen the project, use `memory_search`, then pass a result's `path` to `memory_get`.
To remove the registration, run `octop-memory-harness uninstall --terminals antigravity` with the same project scope.

## Codex MCP

The installer registers Streamable HTTP MCP. `http_headers_helper` reads credentials from the `0600` local hook config so `~/.codex/config.toml` only stores the endpoint and helper command. The agent can expand recalled snippet paths with `memory_get` or save explicit facts with `memory_save`.

With a read/write token, you can set `OCTOP_CODEX_EXTRACTION=codex` before installing. After the `Stop` hook captures the turn, if there are citable user messages, the current Codex conversation model runs one review follow-up (using Codex model quota) and either skips or submits 1–3 evidence-backed facts via `memory_propose(facts=[...])`. Each fact states a single independently updatable fact, preference, or decision with the source message ID and verbatim quote. Explicit `memory_save` remains available. Set `OCTOP_CODEX_EXTRACTION=server` and reinstall to switch back to server-side extraction. Both installer and server must support candidate proposals.

Codex self-extraction first calls `memory_codex_related`. Octop-assisted extraction reads rules and related records from the same service. The model evaluates intent and durability sentence by sentence, submitting only long-term facts, preferences, or requirements while skipping transient instructions and pure questions. Verified repeats add evidence to the existing memory. A proposed change, even an explicit correction, waits for human approval. The previous value remains active until approval and stays in the history afterward. If the evidence changes during review, reopen the draft before approving it.

For read-only credentials, set `OCTOP_CODEX_READ_ONLY=1` to expose only `memory_get` and disable session capture. After installation, restart the MCP connection under **Settings → MCP Servers** and verify tools with `/mcp`, then review and trust the new hooks under **Settings → Hooks** or `/hooks`.

## DSH compatibility

The native plugin `dsh-octop-memory` declares `dsh.engines.dsh` / `peerDependencies` in `package.json` (currently `>= 0.2.0`, verified on `0.2.2-rc.1`). If your local DSH version is too old, the plugin will not load and the install log will report the constraint.

## How transcripts are captured

The server does not parse client transcripts directly. `Stop` hooks pass newly appended bytes to a local copy of `lib/octop_ingest.py`, which parses terminal-specific JSONL into `user_message` / `assistant_message` events and calls `memory_capture(events=[...])`:

- Parsing runs client-side so the server keeps a single write path (`MemoryRuntime.capture`) with unified secret masking, echo stripping, and length bounds.
- Incremental byte offsets are stored in `octop-transcript-state.json` inside the hook directory and advance only after an HTTP `2xx` response.
- Supports Claude Code, Kiro, Codex, and Cursor JSONL formats (implemented in `octopmemory_harness/transcript.py`).

## Configuration

Shape of the installer-managed `config.json`:

```json
{
  "url": "https://<memory-host>/mcp/",
  "token": "omcp_…",
  "tokenHeader": "Authorization"
}
```

The server tracks usage per issued token. Revoking one client's token disables only that client while other terminals in the same space keep working.

If no token is configured in `config.json`, both recall and transcript capture can use `OCTOP_MEMORY_MCP_URL`, `OCTOP_MEMORY_MCP_TOKEN` and the optional `OCTOP_TOKEN_HEADER` (default `Authorization`). When the file contains a token, the hooks use the connection settings from that file together, without mixing in environment values.

## Verification

```bash
# Recall: before each prompt, the hook logs hits=… http=200
tail -f ~/.claude/hooks-events/octop-hook.log

# Capture: after Stop, expect imported=N http=200
tail -f ~/.claude/hooks-events/octop-hook.log
```

## Sanitization

Installers, hooks, and documentation contain no internal hostnames, personal identifiers, or credentials. You supply tokens at runtime.
