# OctopMemory for Hermes

Hermes `MemoryProvider` backed by the Python `octop-memory` runtime. Requires Hermes v0.10.0+
and Python 3.12+ with SQLite FTS5.

## Shared HTTP MCP space (unreleased)

**Use a dedicated, single-user Hermes profile.** A remote credential applies to
the entire `HERMES_HOME`. Keep group chats, shared profiles and multi-user
gateways out of this profile. Hermes may omit the author or chat type.

Install `.[cli]` from the root of this checkout into the Python environment
reported by `hermes --print-runtime-command`. Verify that it can import
`octop_memory.adapters.remote`. Privately set `OCTOP_MEMORY_TOKEN` to a
dedicated `read,write` token for this profile. To share with another client,
issue separate tokens in one user's space. Reserve `review` for a separate reviewer.

```bash
octop-memory install hermes --url http://127.0.0.1:8790/mcp/
unset OCTOP_MEMORY_TOKEN
hermes gateway restart
hermes memory status
octop-memory doctor hermes
```

Use HTTPS off loopback. Back up an existing provider and add `--force` to
replace it. Reinstalling without `--url` preserves the existing backend.
The private connection file lives at `$HERMES_HOME/octopmemory/remote/connection.json`.
To return to your local store, run `octop-memory install hermes --local --force`
and restart the gateway. This clears the connection and leaves both stores intact.
Revoke unused tokens on the server. An unavailable server never selects a local fallback.

`prefetch` retrieves active Atoms. The primary agent's `sync_turn` sends the
current user message and final answer in the background. Configure a model on
the memory server for extraction and check candidates before promotion.
Set `capture.extract_on_agent_end=false` in `$HERMES_HOME/octopmemory.json`
to disable extraction requests or `privacy.store_raw_content=false` to skip
automatic capture. Search queries may still reach the service.
Reserve `memory_save` for explicit requests to store durable facts.

`doctor` checks configuration locally. Test a synthetic turn, inspect the
server's raw events and candidates, review the evidence, and confirm that a
fresh session receives the approved fact.

## Local installation

A first install with `octop-memory install hermes` uses local SQLite.
Restart the gateway and check `hermes memory status`. Local `sync_turn`
only captures turns. Schedule extraction separately.

Alternatively, use the native Hermes installer with a pinned repository revision.

```bash
hermes plugins install TencentCloud/octop-memory/plugins/hermes/octopmemory \
  --ref <full-40-character-commit-sha>
hermes memory setup     # select octopmemory; the host installs pip_dependencies from plugin.yaml
hermes gateway restart
hermes memory status
```

`--ref` requires the full 40-character commit SHA (short SHAs are rejected); the pinned revision is
recorded in `~/.hermes/plugins/.install-metadata.json`. This artifact does not contain
`octopmemory.installer`, and the `octop-memory-hermes` installer package is not published to PyPI.

Installation, configuration, troubleshooting and adapter development share one
[OpenClaw / Hermes guide](https://github.com/TencentCloud/octop-memory/blob/main/docs/integrations.md#hermes).
