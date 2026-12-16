# octop-memory-harness

**English** · [中文](README_CN.md)
把本机终端接到 octop-memory MCP 的**客户端侧**安装器与 hooks。独立记忆服务提供
MCP 接口和 token；这个包负责在 Claude Code / Codex / Cursor / Kiro / DSH 里自动召回、
会话上报和 MCP 条目注册。Antigravity 支持通过 MCP 主动搜索和回读。

Client-side installer and hooks that connect local coding terminals to the **Octop Memory** standalone HTTP MCP service. The server provides the MCP endpoint and per-client tokens; this package installs automatic recall, session capture hooks, and MCP server entries for **Claude Code**, **Codex**, **Cursor**, **Kiro**, and **DSH**.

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

No credentials are baked into the installer: runtime tokens are written to per-terminal `config.json` files with mode `0600` outside any repository.

## Supported terminals

| Terminal | Hooks directory | Registration target | Behavior |
|---|---|---|---|
| Claude Code | `~/.claude/hooks-events/` | `~/.claude/settings.json` | `UserPromptSubmit` recall + `Stop` capture |
| Kiro | `~/.kiro/hooks/` | `~/.kiro/hooks/*.json` | Same as above |
| DSH | — | `~/.dsh/bundles/dsh-octop-memory/` + profile | Native plugin `dsh-octop-memory` (npm-installed, in-process recall/capture; no hook bridge) |
| Codex | `~/.codex/hooks/` | `~/.codex/config.toml` (hooks can reuse existing `hooks.json`) | `UserPromptSubmit` recall + `Stop` capture; MCP exposes `memory_get` and `memory_save` |
| Cursor | `~/.cursor/hooks/` | `~/.cursor/hooks.json` | Same as above |
安装器不内置任何凭据：token 由你在运行时传入，按接入方式保存在用户目录。带 hook 的终端将凭据保存在本机私有的 `config.json` 中。

## 支持的终端

| 终端 | hooks 目录 | 注册位置 | 说明 |
|------|-----------|---------|------|
| Claude Code | `~/.claude/hooks-events/` | `~/.claude/settings.json` | UserPromptSubmit 召回 + Stop 上报 |
| Kiro | `~/.kiro/hooks/` | `~/.kiro/hooks/*.json` | 同上 |
| DSH | — | `~/.dsh/bundles/dsh-octop-memory/` + profile | 原生插件 `dsh-octop-memory`（npm 安装，进程内召回/上报），不装 hook 桥接 |
| Codex | `~/.codex/hooks/` | `~/.codex/config.toml`，hooks 可沿用现有 `hooks.json` | UserPromptSubmit 召回 + Stop 上报，MCP 开放 `memory_get` 和 `memory_save` |
| Cursor | `~/.cursor/hooks/` | `~/.cursor/hooks.json` | 同上 |
| Antigravity | — | 全局或项目 MCP 配置 | 主动搜索与回读 |

The DSH native plugin is published in its own repository: <https://github.com/ArvinQi/dsh-octop-memory>.

## Codex MCP & review modes
## Antigravity MCP

使用 `octop-memory-harness install --terminals antigravity --url https://<memory-host>/mcp/`，通过环境变量 `OCTOP_MEMORY_TOKEN` 提供空间 token。全局条目写入 `~/.gemini/config/mcp_config.json`。加上 `--project <dir>` 时，项目的 `.agents/mcp_config.json` 登记本机 Python stdio 转发器。转发器从用户目录读取端点和 token，再访问同一个 HTTP MCP。每台机器分别安装。重新打开项目后，使用 `memory_search` 搜索，再把命中的 `path` 传给 `memory_get`。`octop-memory-harness uninstall --terminals antigravity` 使用同样的项目范围卸载。

## Codex MCP

The installer registers Streamable HTTP MCP. `http_headers_helper` reads credentials from the `0600` local hook config so `~/.codex/config.toml` only stores the endpoint and helper command. The agent can expand recalled snippet paths with `memory_get` or save explicit facts with `memory_save`.

With a read/write token, you can set `OCTOP_CODEX_EXTRACTION=codex` before installing. After the `Stop` hook captures the turn, if there are citable user messages, the current Codex conversation model runs one review follow-up (using Codex model quota) and either skips or submits 1–3 evidence-backed facts via `memory_propose(facts=[...])`. Each fact states a single independently updatable fact, preference, or decision with the source message ID and verbatim quote. Explicit `memory_save` remains available. Set `OCTOP_CODEX_EXTRACTION=server` and reinstall to switch back to server-side extraction. Both installer and server must support candidate proposals.

Codex self-extraction first calls `memory_codex_related`; Octop-assisted extraction reads rules and related records from the same service. The model evaluates intent and durability sentence by sentence, submitting only long-term facts, preferences, or requirements while skipping transient instructions and pure questions. Repeated statements merge verbatim evidence into the existing memory; explicit reversals replace confirmed facts while preserving history, and uncertain changes enter review.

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

## Verification

```bash
# Recall: before each prompt, the hook logs hits=… http=200
tail -f ~/.claude/hooks-events/octop-hook.log

# Capture: after Stop, expect imported=N http=200
tail -f ~/.claude/hooks-events/octop-hook.log
```

## Sanitization

Installers, hooks, and documentation contain no internal hostnames, personal identifiers, or credentials; tokens are supplied strictly at runtime by the user.
