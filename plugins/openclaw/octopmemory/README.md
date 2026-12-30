# OctopMemory for OpenClaw

OpenClaw memory plugin backed by the Python `octop-memory` runtime.

## Shared HTTP MCP space

Install the Python CLI and bridge with `python -m pip install 'octop-memory[cli]>=1.0.10'`.
Remote mode also requires the npm plugin built from the matching Git tag.
Build it in this directory or use a local archive from that build. A published
npm package with the same plugin version may lack remote support.

```bash
npm ci --legacy-peer-deps
npm pack
openclaw plugins install ./octop-memory-openclaw-0.9.0.tgz
```

Set `OCTOP_MEMORY_TOKEN` privately to a dedicated `read,write` token for
one trusted user's space. Keep `review` on a separate client. Use HTTPS off
loopback. Back up existing settings and inspect the preview before applying it.

```bash
octopmemory-bridge --probe
octop-memory install openclaw --url http://127.0.0.1:8790/mcp/ --dry-run
octop-memory install openclaw --url http://127.0.0.1:8790/mcp/
unset OCTOP_MEMORY_TOKEN
openclaw gateway restart
octop-memory doctor openclaw
```

- Test in an owner-private chat. The host must provide `memoryAudience.kind=owner-private`,
  a matching agent ID and `assertMemoryAudienceCurrent`. Group chats and
  unsupported hosts cannot use remote chat tools or automatic memory.
- Enable conversation access and prompt modification. `before_prompt_build`
  requires `currentUserMessage`, a session identifier and `runId`.
  The default `hybrid` prefetch injects active Atoms. After a successful
  turn, `agent_end` sends the original user message and final assistant text.
  Configure the extraction model on the memory server. Check candidates and
  verify an approved fact in a fresh conversation. `doctor` checks local setup.
- Use `--no-extract` to omit server extraction requests, or `--no-agent-end-hook`
  to disable automatic capture. `privacy.store_raw_content=false` also skips
  automatic uploads. Searches can still send queries to the service.
- `remote_config` points to a private connection file, normally
  `~/.openclaw/octopmemory/remote.json`. Reinstalling without `--url` keeps
  the current backend. Run `octop-memory install openclaw --local` and restart
  the gateway to restore local settings. Switching modes leaves history in
  place. Revoke unused tokens separately.

## Local installation

On first installation, `octop-memory install openclaw` defaults to local
storage with tool hints. Add `--recall-mode hybrid` to enable prefetch.
Local automatic extraction on `agent_end` needs capture,
`capture.extract_on_agent_end` and a configured `llm.endpoint`.
The original installation flow is also supported.

```bash
uv tool install 'octop-memory[cli]'
openclaw plugins install @octop-memory/openclaw
octop-memory openclaw setup
openclaw gateway restart
octop-memory openclaw doctor
```

Requires Python 3.12+ with SQLite FTS5 and a host version compatible with `package.json`.
Installation, configuration, profiles, troubleshooting and adapter development share one
[OpenClaw / Hermes guide](https://github.com/TencentCloud/octop-memory/blob/main/docs/integrations.md#openclaw).
