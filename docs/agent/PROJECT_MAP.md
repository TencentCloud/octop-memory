# PROJECT_MAP.md

Current modules, call chains, and data contracts. Design reasons are in [DECISIONS](DECISIONS.md),
limitations in [KNOWN_RISKS](KNOWN_RISKS.md), and scoped validation in [TEST_MATRIX](TEST_MATRIX.md).

⚠️ Recall/write path change. Selective extraction, scoped withdrawal, prompt filtering,
conflict inspection, receipt extension and protected migration are **unreleased**.

## Entry points and layers

The distribution/CLI is `octop-memory`, Python package `octop_memory`, plugin ID `octopmemory`,
and bridge `octopmemory-bridge`. Configuration uses `OCTOP_MEMORY_*`/`OCTOPMEMORY_*` variables.
Public Python imports are `from octop_memory import Memory, MemoryService`.

```text
Python host → MemoryService ─────────┐
Local Hermes → Bridge      ──────────┤
Local OpenClaw → Bridge ─────────────┴→ MemoryRuntime → pipeline → Memory
CLI → application / operations ──────────────────────────────────┘
                                                     ├→ SQLite / PostgreSQL
                                                     └→ optional VectorIndex

Remote Hermes → RemoteMemory ────────────────────┐
Remote OpenClaw → stdio RemoteBridge → RemoteMemory → HTTP MCP space → MemoryRuntime
Antigravity → native hooks + explicit MCP tools ─┘
```

`MemoryService.recall()` uses the recall pipeline directly; some CLI operations call Memory/operations directly.
Dependency constraints: pipeline/storage/domain do not import adapters, storage does not import pipeline,
and service does not import bridge. Backend-specific SQL stays in storage.
The source dashboard's direct SQLite access is an existing exception.
`tests/test_architecture_boundaries.py` validates these import boundaries.

### Module map

Paths in this table are relative to `src/octop_memory/`.

| Entry | Responsibility |
|---|---|
| `types.py`, `domain/` | Data structures, aliases, UTC, and provenance rules |
| `core.py` | `Memory` API, backend factory, optional LangGraph saver |
| `service.py`, `application/runtime.py` | Typed host API; shared capture/search/get/extract/promote orchestration |
| `application/config.py` | Runtime defaults and configuration conversion. OpenClaw expands profiles in TS; Python Runtime does not switch policy from a profile label |
| `application/host_files.py`, `path_projection.py` | Host Markdown index and virtual paths |
| `application/checkpoint_maintenance.py`, `storage/backends/sqlite_checkpoint*.py` | SQLite checkpoint content reuse, offline/online maintenance, reader compatibility |
| `server/admin.py`, `server/control.py`, `server/registry.py` | Standalone space and token management. A token identifies one client installation in one space. Its ID owns request counts, capture attribution and revocation. Admin moves require permission for both the original and destination spaces. The CLI and admin API resolve storage through `server/config.py`. Registration confirms existing bindings and rejects a different target for the same ID within the control-store transaction. Opening rechecks the effective mappings, including configured spaces. SQLite reserves a normalized prefix per physical file and PostgreSQL reserves a normalized namespace across the control store. |
| `server/mcp.py` | Standalone HTTP tools default to atom-only search through `MemoryRuntime`, expose explicit raw-event search through `Memory.search_raw`, and map paginated reads to the MCP response contract. |
| `storage/backends/__init__.py`, `sqlite.py`, `postgres.py`, `postgres_pool.py` | `MemoryBackend` contract, SQL, FTS, transactions, namespaces, pools |
| `storage/backends/postgres_legacy.py` | Pre-1.0 `harness_memory` schema: automatic copy on open, status, merge, purge marker (PG only) |
| `storage/driver_errors.py` | Exception tuples allowed to degrade at each boundary |
| `storage/vector/`, `ports/llm/` | Optional vector indexes, embeddings, `LLMClient` |
| `pipeline/` | extractor, promotion, page, episode, recall, lifecycle pipelines |
| `adapters/bridge/`, `adapters/cli/`, `adapters/dashboard/` | JSON-RPC, Click CLI, source dashboard |
| `operations/migration/`, `operations/migration/portable/` | JSONL export/import, namespace migration, backfill, portable packages |
| `operations/retention.py` | Historical runtime-error governance, semantic manual-document reconciliation, audit metadata |

### External host adapters

- `adapters/hosts.py` discovers `plugins/<id>/adapter.json` and describes the native
  before/after callbacks, transport and extraction policy. `adapters/cli/host_cmd.py`
  dispatches `adapters`, `install`, `uninstall` and `doctor`. Discovery is offline and
  describes capabilities, independent of activation. See the [integration guide](../integrations.md).
- Seven terminal adapters own their installation and removal fragments. At render
  time `plugins/harness/octopmemory_harness/registry.py` reads the same declarations
  for script files, hook directories, lifecycle events and legacy menu slots.
  The POSIX and PowerShell launchers embed the same Python programs. Retain
  `plugins/harness` as the legacy package root and the home of deployed hook payloads.
  Its `transcript.py` re-exports the standalone parser sent to clients.
- The main wheel bundles installation resources under `adapters/_hosts`. It adds no
  top-level provider package. The terminal wheel carries a private copy of the terminal
  manifests and fragments. Existing clients keep their own configuration and tokens.
- WallyAdapter and HermesAdapter expose `before_turn` and `after_turn`. OpenClawAdapter
  exposes `beforeTurn` and `afterTurn` on its TypeScript plugin. Each host schedules
  its own work. Local Hermes captures without extracting. Local OpenClaw uses its own
  model configuration. Remote clients request extraction from the service.
- `adapters/remote.py` binds a private endpoint and token for the client lifetime.
  `adapters/bridge/remote.py` limits the remote stdio surface to handshake, search,
  get and capture. Remote modes never construct local memory or a host file index.
  Session and thread IDs include source, extraction mode, client binding and host ID.
  Receipt keys must be stable across retries. Credentials select the remote space.
  Changing the token starts a fresh session stream, without importing prior messages.

MCP capture normalizes each source key in `domain/capture.py`. After admission and redaction,
`Memory.capture_raw_batch` commits new raws and unique per-caller/session receipts together.
On first delivery, an atomic marker guards a streamed backfill of legacy rows. Existing duplicate
evidence IDs remain readable. Receipts survive raw pruning and database restarts. Low-level
append and unkeyed native turn capture retain their existing semantics.

Claude Code, Cursor, Codex and CodeBuddy call the shared `beforeTurn` in
`lib/octop-memory-client.mjs`. Codex and CodeBuddy additionally share
`lib/prompt-recall.mjs` for Atom-only `UserPromptSubmit` recall. Stop runs `octop_ingest.py` in a background worker.
`parse_codebuddy_text` reads native JSONL and pairs prompts with completed answers.
The [Wally extension](../../plugins/wally/README.md) wraps `prepare_harness_message`
and `cli_turn.start` during the router lifespan. It reads committed, owner-scoped
messages for capture and releases the host connection before upload. Both clients
use message keys and `memory_capture(extract=true)` by default. Server extraction
requires an LLM. Only reviewed, eligible Atoms can enter subsequent prompt recall.

The Codex installer registers a Streamable HTTP MCP server in `config.toml`. Its header helper reads the same
local credential file as the hooks. Recall includes virtual paths for `memory_get`. Read-only setup exposes
only `memory_get` and skips transcript capture. With `OCTOP_CODEX_EXTRACTION=codex`, writable Codex captures
pass `extract=false` and request evidenced user event IDs for the active turn. Stop can continue that turn once.
The authenticated `memory_propose` tool checks the caller and matches the quote against the stored user event
before storing up to three separate assertions and their evidence in one transaction. Redelivery
rechecks source eligibility before returning turn results. Legacy single-quote clients remain supported.
The captured model slug is client-reported provenance.
The review prompt asks the model to end with an empty final response for both submissions and skips.
The continued Stop sends a completion receipt through `memory_capture`. Overview reads
`last_codex_review` from eligible user events, the matching receipt and submitted quote candidates.
`last_extract_run` continues to describe server extraction.
[octop-memory-eval](https://github.com/Bosheng0422/octop-memory-eval) owns the reusable recall benchmarks, competitor evidence comparisons, reports and local reader trial.
In this repository, `tests/` contains behavior tests, `evals/recall/` the bilingual regression fixture, and `examples/basic_usage.py` a public-API
example of temporary-database writes, trees, and prompt recall. The [decision walkthrough](../../examples/decision_conflict_walkthrough.py)
traces an explicit `replace_atom()` correction through recall, the original RawEvent, and the edit Journal. `scripts/` contains builds, deployments,
real-host E2E, and maintenance launchers; deployments are not substitutes for unit tests.

Delegated review (`OCTOP_CODEX_EXTRACTION=octop`) queues event IDs for the configured Octop endpoint.
`memory_codex_review_evidence` checks space, credential, turn and source before disclosing user text.
Native review gets policy and related records from `memory_codex_related`. In the unreleased
implementation, `fact_history` can expose a separately authorized instruction from a mixed turn.
Ineligible source IDs block review. `memory_propose` rechecks sources, including on retry.

`Memory._apply_codex_fact` reconciles `host-facts/v2` within one credential and space. Both SQL
stores exclude drafts held for evidence review. The service checks every citation before selecting
a draft or active Atom. A valid repeat can append evidence to the draft and its live Atom. Differently
worded repeats require matching scope, aspect and value, with the prior value supported by the new
quote. The receiving assertion also passes evidence checks. The turn receipt includes merged IDs.
The shared review prompt requests only `new`, `repeat`, `change` and `conflict` because Octop validates
the entire batch. Omit temporary exceptions. A valid `change` always enters `conflict`. Only a reviewer can
supersede a linked Atom or retire a draft. A model-supplied ID alone cannot establish that link.
Approval rechecks withdrawals and requires the same unique target within the credential and scope.
`Memory._review_writer` serializes Codex proposals, approvals and expiry for the same caller.
Re-read the draft and all citations after acquiring the lock. A repeat returns the updated draft.
After inference, discard any decision based on an obsolete review snapshot. Never wait for the model
while holding the writer lock.

On redelivery, `domain/codex_review.py` and `core.py` check the recorded evidence before
extending a proposal receipt. A distinct missing property can append a new slot. Relabelling
an old claim cannot reopen a rejection or replace its value. The added proposal and receipt
commit together. Missing or incomplete receipts cannot authorize a supplement.

### Public API responsibilities

| Scenario | Entry and result |
|---|---|
| Explicitly save a fact | `Memory.store()` / `MemoryService.save()` → `MemoryNode` leaf |
| Basic fact retrieval | `Memory.recall()` → atom-backed tree leaves |
| Search archived chat messages | `Memory.search()` → conversation-message results |
| Prompt context | `MemoryService.recall()` / `recall_for_prompt()` → `RecallResult.snippets`, `rendered` |
| Recheck stored Atom references (unreleased) | `MemoryService.replayable_atom_ids(atom_ids)` returns a subset of live eligible IDs. The host verifies the original message and audience and drops the combined snapshot if any ID fails. |
| Host search/read tools | `MemoryService.search()` / `get()` → hits / path excerpt; Bridge methods are `memory_search` / `memory_get` |
| Capture/extract a session | `MemoryService.capture_turn()` / `extract()`; without an LLM, capture/FTS work and extraction returns `failure_reason` |
| Manual-document review | `reconcile_manual_documents()` explicitly reconciles; `review_new_memory()` is called by a host background worker |

Service configuration feeds Runtime tool search, capture, privacy, and extraction.
`MemoryService.recall()` calls `recall_with_status` directly with Atom routing.
Automatic injection is atom-only; Runtime raw/host-file configuration does not widen it.
Tool search retains its multi-source policies and file sources.

## Memory configuration

### Shared native-host memory (unreleased)

`octop-memory adapters --json` lists supported `backends`. The CLI installs one
host at a time. An installation has one credential and one trust boundary. Use
independent tokens in the same space to share an owner's memory across hosts.
Use separate installations and spaces for different owners.

| Setting | Behavior and verification |
|---|---|
| `install hermes --url` / `install openclaw --url` | Use `OCTOP_MEMORY_TOKEN` once. Require HTTPS or loopback HTTP. Without a URL, first installs stay local and existing mode is preserved. `--local` restores local storage without migrating data. Restart the gateway after changes. Run the matching `doctor` for configuration checks and verify a synthetic turn separately. |
| Hermes remote connection | `$HERMES_HOME/octopmemory/remote/connection.json` belongs to the service account. The enclosing directory selects remote mode. The provider prefetches Atoms and captures the current pair through `sync_turn`. `capture.extract_on_agent_end` defaults to true remotely. Set false for capture only. Existing provider replacement requires `--force`. |
| OpenClaw `backend=remote` and `remote_config` | Use a matching npm plugin and Python bridge. `--remote-config` names a private connection file. The remote installer defaults to `hybrid` recall, `agent_end` capture and server extraction. Use `--no-extract` to opt out. Check the owner-private audience, current user message and matching run in `before_prompt_build` / `agent_end`. |
| Remote policy | `privacy.store_raw_content=false` disables automatic capture. Sensitive text passes through local redaction before network I/O. `recall.raw_policy=never` restricts remote searches to Atoms and denies direct raw paths. A remote request has a 3 s socket timeout for reads or explicit save and 25 s for capture. Server-side LLM and independent review control candidate creation and activation. |
| Antigravity | New installs use `PreInvocation` and `Stop` plus MCP. Older MCP-only receipts keep their mode. Set `OCTOP_ANTIGRAVITY_MCP_ONLY=0` to opt in, `=1` for tools only, or `OCTOP_ANTIGRAVITY_READ_ONLY=1` with a read token for recall without capture. Reinstall in the same scope. Global MCP uses Streamable HTTP, project MCP a private stdio relay. Verify active hooks, original user step, final answer and a single injection across model calls. |

The serving process owns embedding configuration. Read candidates with an independent
authorized client and verify `memory_search(corpus="atom")` before and after review.
For each host distinguish explicit tool results from actual prompt injection.

### CodeBuddy and Wally server mode

- `octop-memory-harness install --terminals codebuddy` installs both hooks. Use
  `OCTOP_MEMORY_TOKEN` with the MCP URL and optionally `--project`. Restart the
  client. `OCTOP_RECALL_MAX_RESULTS` accepts a positive integer (default 5).
  `OCTOP_CAPTURE_SYNC=1` runs Stop synchronously for debugging (default background).
  Verify `cb:server:` evidence with `memory_raws` and inspect `memory_candidates`.
- `OCTOP_WALLY_CONFIG` defaults to unset (idle). Set it on Wally Open to a private
  JSON path with `url`, stable `instance`, and `owners` mapping exact owner names
  to distinct `space` and `token` values. Top-level booleans `recall` and `extract`
  both default to true, including for existing files. Use false for both to
  retain capture only. Restart Wally. Changing extraction mode resets the cursor.
  Polling runs every two seconds. Look for `wally-harness:` and `wally-codebuddy:`.
- Use dedicated read/write credentials and a separate reviewer in the same
  space. Approve a candidate and check a fresh session for Atom recall. Both
  clients limit automatic search to two seconds. Wally requests up to five hits.

### Optional embedding configuration

`embedding.enabled` defaults to false. Python accepts the section via `Memory(embedding_config=...)`.
The CLI and standalone MCP SpaceRegistry pass the same section. Required fields are `model` and positive
`dimensions`. The OpenAI-compatible `base_url` defaults to `https://api.openai.com/v1`. `api_key_env`
defaults to `OPENAI_API_KEY`. The local Chroma `directory` defaults to `~/.octop-memory/chroma`.
`revision` defaults to `"1"`. Store identity, model endpoint, name, dimension and revision select the collection.
`min_similarity` is a cosine floor in [-1,1], default 0.75. `query_budget_ms` defaults to 1500 for the vector stage of an explicit tool search. Tool search adds this allowance to its
200 ms lexical budget. Automatic prompt recall and host prefetch still clamp the vector stage to the remaining
200 ms total budget. `timeout_seconds` defaults to 3 for the HTTP call itself.
Reopen instances to apply settings. Inspect or reconcile with `db sync-embeddings`. Both SQL backends
provide keyset scans and defer projection I/O until the outer transaction commits.
[Setup and maintenance](../integrations.md#atom-embeddings)

`embedding.prompt_fallback_only` (unreleased, boolean, default `false`) applies to
automatic Atom recall with managed embeddings and both lexical and vector sources.
Set it in the same Python, CLI or standalone MCP embedding section and reopen the
instance. Hosts must forward the setting. When enabled, an eligible lexical candidate
skips the vector query. Only a complete, empty lexical pass with time remaining can
retry the existing hybrid search. Both passes share one deadline and prompt budget.
Explicit MCP searches and multi-source tools keep their usual routing. No index rebuild
is needed. Provider startup and write-time indexing still run. Check `vector_lexical`
in `stage_timings_ms` on a lexical hit and compare provider calls on a semantic-only hit.

The same optional section accepts `provider` (default `openai`, also `openai-compatible`, `openai_compatible`, or `onnx`).
For `onnx`, `model` is a trusted directory with `tokenizer.json` and `onnx/model.onnx` or `model.onnx`.
`storage/vector/onnx.py` uses a CPU session. ONNX-only `pooling` selects the masked mean (default
`mean`, existing identity) or the unmasked first token (`cls`). Both paths L2-normalize. A change
selects a different collection and requires a new sync. HTTP providers reject this key. The graph must emit
token-level embeddings. `threads` controls intra-op threads (integer 1–16, default 2), `max_length`
limits input tokens including prefixes (integer 8–8192, default 256). For managed ONNX, the Python
embedding configuration and the CLI/MCP embedding section pass optional `query_max_length`
(integer 8 through `max_length`, default the document limit) through `storage/vector/managed.py` to
`embed_query` only. Reopen the provider, check a long query with and without the cap and inspect
`db sync-embeddings --status`. This query-only control leaves the document index unchanged.
It can drop a constraint near the end of a long query. Both `query_prefix` and
`document_prefix` default to empty strings. No HTTP key is needed. Local graph and tokenizer paths,
sizes and mtimes, prefixes, document length and explicit revision participate in projection identity.
Restart and resync when changing generations. Bump `revision` for changes to external weights.

With managed embeddings, `embedding.contextual_query` (boolean, default false) allows a second
local ONNX encoding on eligible entity-scoped Atom requests. `embedding.reranker` (object,
absent by default) takes `model` (a trusted local ONNX pair classifier directory) and optional
`threads` (integer 1–16, default 2). The classifier runs locally even when the primary encoder
uses HTTP. Both options apply on reopen through the same Python, CLI and standalone MCP
section. Neither changes document embeddings or the collection key. A host must forward
the section explicitly. Check `stage_timings_ms` for a rerank stage and compare latency
and injected sources on the target hardware. See [ADR-067](DECISIONS.md#adr-067-verify-neighbors-before-ranking-visible-claims-local-implementation).

### Recall threshold and result limits

`recall.min_token_coverage` sets the minimum fraction of distinct query terms a candidate must cover.
The default `0.0` skips this filter and leaves automatic recall running. At `0.05`, matching one of 20 terms
qualifies. Numbers count as terms, including a port written beside Han text. At `1.0`, a query for
`port 8088` requires both terms. When a query resolves to one entity, its own facts and page already
satisfy the name or alias. Coverage for those candidates uses the remaining query terms. Searching only
the project name can therefore return its facts even when their text omits the name.

Coverage is checked during gathering. Managed semantic hits use the configured cosine floor in place of lexical coverage. Only eligible hits can use an entity slot, suppress a similar
candidate, or block explicit raw fallback. A rejected atom leaves its cited raw evidence eligible for
explicit search under the usual session and manual-document exclusions. Results can be empty, and a
higher threshold can discard useful paraphrases.

| Entry point | Where the threshold or limit comes from | When it takes effect |
|---|---|---|
| Standalone MCP `memory_search` | Set `recall.min_token_coverage` in the server JSON. The registry shares it across served spaces. Accepted range is `0.0`–`1.0` inclusive. Missing, invalid, or out-of-range runtime values use `0.0`. | Restart the memory service. The default `atom` search uses the floor. Explicit `raw` searches use a separate raw-event lookup. |
| Python `MemoryService.search()` / bridge `memory_search` | Set `recall.min_token_coverage` in the configuration passed to the service or runtime. | Applies to that instance's recall pipeline. Runtime evaluates each search against current memory, including repeated queries in the same thread. |
| Python `MemoryService.recall()` | Pass `min_token_coverage=0.05` on the call. Omitting it uses `0.0` even when a service search threshold is configured. | That call only. |
| Python `MemoryService.recall()` context | Optional `now` (default current UTC, naive treated as UTC), `context_entity_ids` (default empty tuple, verified participants in this namespace), `per_entity_cap` (positive integer, default 3). | Per request. The caller supplies the history visible to this clock. Hosts must explicitly forward these options. |
| Explicit dialogue evidence | Use `MemoryService.search(..., corpus="evidence")`, bridge `memory_search` or standalone MCP. `supports_evidence_search` is the service capability flag. Caller-provided `thread_id` and `session_id` exclude the active conversation. | Exclusions apply to this lookup only. Namespace access must already be authorized. |
| Result count | Standalone MCP defaults to `max_results=8`. The Codex prompt hook requests `corpus="atom"` and reads `OCTOP_RECALL_MAX_RESULTS` from its environment, default `5`. Both counts are positive integers. | Per request. A higher cap allows more hits that qualify. |

For standalone MCP, merge this field into the existing server configuration (by default
`~/.octop-memory/config.json`, or the file selected by `--config`), then restart the service.

```json
{"recall": {"min_token_coverage": 0.05}}
```

To verify a change, run read-only `memory_search` calls before and after the restart with the same space,
queries, `corpus="atom"`, and result cap. Compare the hit paths and count useful hits lost as well as
irrelevant hits removed. The [threshold tests](../../tests/test_recall_token_coverage_floor.py) and
[standalone MCP test](../../tests/test_server.py) cover the boundary and its wiring.

### Embedded runtime settings

Pass these groups when constructing `MemoryService(memory, config=...)` or starting the bridge with `--config-json`.
Recreate the instance to load edited settings. The standalone JSON registry forwards the recall threshold and
LLM settings. The other rows below describe the embedded runtime. Consult the
[runtime defaults](../../src/octop_memory/application/config.py) and [runtime consumers](../../src/octop_memory/application/runtime.py).

| Setting | Default | Effect and overrides |
|---|---|---|
| `recall.default_max_results`, `recall.default_corpus` | `5`, `"all"` | Bridge search defaults when a request omits the count or corpus. Python `MemoryService.search()` supplies its own arguments, which default to `5` and `"all"`. |
| `recall.raw_policy`, `recall.host_files_policy` | `"fallback"`, `"include"` | Recreate MemoryService or reload a supporting host with `never`, `fallback`, `always` or `adaptive`. Host files accept `off`, `include`, `only`. Verify ordered `search` layers and `warning` separately from automatic Atom-only injection. General search and path lookup exclude Episodes under every raw policy. |
| `recall.layer_order` | `["atom", "host_file", "page", "raw"]` | Order result layers before applying the final tool search limit. Hits within a layer keep their relative order. |
| `capture.include_roles`, `capture.min_message_chars`, `capture.skip_memory_echo` | `["user", "assistant"]`, `12`, `true` | Select roles, set the CJK-weighted minimum and skip recall echoes. Setting an explicit minimum disables the default short-reply exception described below, even if set to `12`. |
| `capture.include_tool_calls`, `capture.include_tool_results`, `privacy.store_tool_payloads` | All `false` | Keep tool-call fields, admit tool results, and retain tool payloads respectively. The standalone MCP loads the server capture/privacy sections at startup. Structured `tool_result` takes precedence over legacy payload roles. Capturing tool results also requires `tool` in `include_roles`. |
| `privacy.redact_secrets`, `privacy.redact_patterns`, `privacy.store_raw_content` | `true`, `[]`, `true` | Apply built-in secret redaction, add regex patterns, and choose whether captured events retain raw text. These affect subsequent captures. |
| `extraction.reasoning` | `inherit` | Stage preferences or explicit adapter-supported controls. See [host configuration](../integrations.md#extraction-budgets). |
| `extraction.max_candidates`, `extraction.max_tokens` | `20`, `null` | Candidate count and completion budget. Omit the key or use `null` or `"auto"` for adaptive planning. Positive integers set a ceiling. |
| `extraction.keep_rules`, `extraction.skip_rules` | Both `null` | Optional text for the extractor describing what to retain or skip. Each rule is trimmed to 2,000 characters. |
| `extraction.promote`, `extraction.regen_pages`, `extraction.page_regen_limit` | `true`, `true`, `5` | Run candidate promotion and regenerate up to five dirty pages by default. Explicit extract arguments override the two switches. Python `MemoryService.extract()` supplies both switches. |

### Codex extraction settings

| Installer variable | Fresh-install default | Scope |
|---|---|---|
| `OCTOP_CODEX_EXTRACTION` | `server` | With a writable token, `server` uses server extraction, `codex` uses the current chat model for review, and `octop` delegates review to the Octop-selected model. A setup prompt can select a mode explicitly. A same-URL upgrade defaults to the installed mode. |
| `OCTOP_CODEX_PANEL_SYNC` | `0` | Install with `1` and a writable token to follow the mode published for that terminal credential. A subsequent Stop hook checks the published selection. A same-credential upgrade preserves enabled sync unless overridden. |
| `OCTOP_CODEX_REVIEW_URL` | Unset | Required for writable delegated review or panel sync. Use the Octop `/api/memory-mcp/codex-review` endpoint over HTTPS or loopback HTTP. |

The panel's **Apply to terminal** action publishes the extraction selection. The recall threshold is loaded by
the memory service. See the [Codex integration guide](../integrations.md) and [installer](../../plugins/harness/octopmemory_harness/installer.py).

## Repository integration map

The repositories are [octop-memory](https://github.com/TencentCloud/octop-memory),
[octop-harness](https://github.com/TencentCloud/octop-harness), and [Octop](https://github.com/TencentCloud/Octop).
Checkout directory names are not an interface; paths below belong to their named repository,
without requiring fixed adjacent clone locations. This library offers runtime APIs, CLI, and bridge;
Harness is the agent runtime library and Octop the application host.
They release independently: changing a local library does not update installed applications automatically.

### Chat and management paths

```text
Chat execution:
Octop AgentManager._build_harness_config()
  → HarnessAgentConfig → HarnessAgent / octop_harness.memory.MemoryRuntime
  → MemoryMiddleware / memory tools → MemoryService
  → octop_memory MemoryRuntime or prompt pipeline → Memory → backend

Memory management:
Octop dashboard/src/pages/Agent/Memory/ → dashboard/src/api/modules/memoryDashboard.ts
  → api/routers/memory.py, agent_files.py → api/common/memory_client.py / AgentManager
  → Bridge / MemoryService → library application/dashboard_data.py, Runtime, core/pipeline
```

`octop_memory.application.runtime.MemoryRuntime` orchestrates host-neutral memory behavior.
`octop_harness.memory.runtime.MemoryRuntime` constructs/reuses library instances, injects models/document providers,
binds tools/middleware, and manages resources. The classes are not interchangeable.
Octop management APIs can open memory or temporarily assemble Harness Runtime while the agent is stopped;
validating only a live chatting agent misses that path.

### Code ownership by responsibility

Memory/Harness Python paths in this table are relative to `src/octop_memory/` and `src/octop_harness/`.
Octop Python paths are relative to `src/octop/`; `dashboard/` starts at the Octop repository root.

| Responsibility | Repository | Entry points |
|---|---|---|
| Generic capture filtering, extraction orchestration/progress | memory | `application/runtime.py`, `domain/retention.py`, `pipeline/extractor/` |
| Facts, conflict candidates, ranking, pages, event semantics | memory | `core.py`, `pipeline/promotion/`, `pipeline/recall/`, `pipeline/page/`, `pipeline/episode/`, `operations/retention.py` |
| Schema, transactions, FTS, pools, vector indexes, checkpoint encoding/migration | memory | `storage/`, `application/checkpoint_maintenance.py`, `operations/migration/` |
| Generic LLM protocol and standalone bridge model client | memory | `ports/llm/`; not provider/credential selection for Octop agents |
| Management protocol/results and virtual paths | memory | `application/dashboard_data.py`, `application/path_projection.py`, `adapters/bridge/handlers.py`; Octop owns HTTP/frontend consumption |
| Agent switches, field serialization, Runtime assembly/reuse | Harness | `config/__init__.py`, `memory/runtime.py`, `memory/store.py` |
| Turn capture, recall injection/replay, extraction timers, background maintenance | Harness | `middleware/memory.py`, `middleware/memory_recall.py`; graph/session-end/checkpointer assembly in `agent.py` |
| Model-visible memory_search/get/save tools and result adaptation | Harness | `builtin/tools/memory_tools.py` delegates to Service and formats citations and coverage notes. The evaluation repository’s optional `evals/recall/tool_answers.py` exercises only the read-only search tool through a temporary agent graph. |
| Octop auxiliary models, provider calls, retries, timeouts | Harness | `memory/llm_client.py`; generic protocol and standalone bridge client belong to memory |
| USER.md/MEMORY.md session snapshots, runtime instructions, agent write protection | Harness | `agent.py`, `memory/policy.py`, `middleware/filesystem_guard.py`, `backends/workspace.py` |
| Product settings, capability detection, namespace/DB paths, Harness configuration mapping | Octop | `_memory_extract_settings` / `_build_harness_config` in `infra/agents/manager.py`, plus `infra/agents/memory/backend.py` |
| HTTP, owner permissions, manual editing, supplying current files for adoption | Octop | `api/routers/memory.py`, `api/routers/agent_files.py`, `api/common/memory_client.py`, `infra/agents/manager.py` |
| Memory/settings/conflict/profile/storage/migration interfaces | Octop | `dashboard/src/pages/Agent/Memory/`, `dashboard/src/api/modules/memoryDashboard.ts`, `dashboard/src/api/modules/memoryPortable.ts` |
| Agent stop/restore, backup/restore, online pause, thread/agent deletion, storage statistics | Octop | `infra/agents/memory/`, `infra/agents/manager.py`, `api/routers/memory_storage.py`, `api/routers/memory_portable.py` |
| Episode-based reminders, proactive-care and cron product scheduling | Octop | `infra/proactive/`, `infra/cron/`; distinct from generic prompt-recall ranking |

### Common coordination cases

- **Inaccurate search:** inspect memory sources/filtering/ranking first. Correct results missing from the next prompt indicate
  Harness injection/snapshot replay; correct API results rendered incorrectly indicate Octop. Do not treat all three as ranking fixes.
- **Extraction models/budgets:** memory defines algorithm protocols/budgets, Harness chooses/calls models and forwards configuration,
  and Octop accepts/persists/maps user settings. Trace a new setting through every affected layer; a successful UI save does not prove execution uses it.
- **Manual files conflicting with facts:** memory handles quotations, soft deactivation, candidates, and audit;
  Harness handles the provider, nonblocking scheduler, snapshots, and agent file policy;
  Octop handles owner-authorized file saving, explicit reconciliation, and candidate review.
  File editing, semantic governance, and the active session snapshot are distinct stages.
- **Database/checkpoint formats:** algorithms/migration belong to memory; saver selection/reuse to Harness;
  pause, restore, and user backup flows to Octop. Also inspect Octop's `infra/history/` reads/restoration.

Octop's existing `infra/agents/memory/sqlite_storage.py`, `postgres_storage.py`, and `thread_cleanup.py`
access memory tables directly. Audit those consumers when schema changes, even though algorithms belong to memory.
Prefer library APIs for new generic SQL/data semantics; keep product ownership, runtime locks, and stop coordination in the host.
This repository's `adapters/dashboard/` is a source diagnostic tool; edit Octop user memory pages in Octop's `dashboard/`.

## Data and writes

Lifecycle GC checks both `quote_event_id` and `raw_event_ids` on Episodes, Candidates and AtomCards
in the namespace before removing expired L0 rows. Deprecation unlinks the L2 tree leaf in the same
transaction as the audit and count updates. GC repairs old leaves pointing to missing or inactive
atoms in bounded batches. The CLI reports this repair pass as `stale_leaves_deleted` in JSON.

| Data | Purpose |
|---|---|
| L0 `RawEvent` | Original evidence, filtered by capture/privacy policy |
| L1 `Candidate` | Extracted/manually constructed candidate, evidence, review state |
| L2 `AtomCard` | Canonical fact, provenance, confidence, supersession |
| L2.5 `Episode` / digest | Event memory and periodic summaries |
| L3 `Entity` / `EntityPage` | Entity anchor, consolidated page, headline |
| L4 journal | Business decisions and selected lifecycle records, not every SQL mutation |

```text
capture → RawEvent → extraction → Candidate → promotion → AtomCard → dirty page → regeneration
              └──event extraction──→ Episode                 └────atom_id────→ tree leaf
```

Candidates may promote, merge, drop, or enter conflict/needs_review automatically; not every candidate needs a human.
`Memory.store()` needs no LLM and creates manual RawEvent/Candidate/AtomCard plus a leaf reference.
`Memory.store(kind=...)` and `MemoryService.save(kind=...)` preserve the caller's Fact/Preference/Decision/Task
as Candidate.candidate_type; omission remains Fact. The manual path does not infer a kind or call an LLM.
Topic/entity type remains independent. Non-Fact kinds on directory nodes and ConflictCandidate manual promotion
are rejected before writes; conflict candidates still require the existing review path. Evidence, transaction,
user provenance, and asynchronous review scheduling are preserved. Dashboard kind/filter/statistics already
read the linked candidate. This additive API is unreleased; Harness must load a supporting memory version
before sending typed saves. Existing stored facts are unchanged; Task storage is not reminder scheduling.
`root → branch → leaf` is an organization tree; leaf `atom_id` projects the canonical assertion without a second fact copy.
Manual correction creates a successor, supersedes an active old atom only, and journals `user_edit`, without fabricating conversation evidence.
Absolute event times use aware UTC.

### Extraction and durable progress

Hosts can check `MemoryService.supports_extraction_rules` before forwarding `extraction.keep_rules` and `extraction.skip_rules`. Candidate v3.1 (unreleased) and Episode v2.1 apply these preferences to new extraction calls. Empty rules add no instructions.

Candidate v3.1 checks each claim inside the batch prompt. It asks who spoke and who the
claim concerns, what confirms it, what changed, how it could help later, how long it applies
and which standalone assertion preserves the necessary conditions. This adds no per-claim
model call. The prompt pairs two languages in one batch and asks the model to
follow each supporting statement for the title, assertion, topics, search phrases
and promotion reason. Names and code can retain their original spelling.
The parser omits proposed, temporary and private items independently. Optional
`basis` values are `stated`, `verified` and `inferred`. Optional `retention` values are
`durable`, `dated` and `uncertain`. Inferred or uncertain claims, dated preferences
and dated changes defer to review. `_check_context` also checks the speaker and nearby
qualifiers. A valid dated Fact can describe an event without changing a standing preference.

`CandidateExtractor` in `pipeline/extractor/__init__.py` has no persistence side effects.
Defaults split at **100 events** and **20,000 estimated characters**: body length plus 200 characters per event,
not a strict serialized-prompt character/token limit. A single oversized event gets its own batch and is not truncated/dropped.
Constructor arguments can override the limits; they are not currently host JSON settings.
`ports/llm/budget.py` selects the completion budget for each Candidate and Episode batch.
Automatic mode starts at 2,048 for up to 2,048 event characters, adding 1,024 for each doubling
of the input range up to 6,144. Each live client holds at most 64 route/stage/size/reasoning buckets with
32 numeric observations per bucket. Four measured completions enable P95 × 1.25 with a floor
of 1,024. An explicit truncation in the last eight observations raises the target to at least
twice that attempted limit. Client disposal or process restart discards the samples. No text is stored.
A configured positive limit bypasses training and growth. Automatic requests are capped at 8,192
when output capacity is unknown, or 16,384 with known capacity. A model's smaller limit and the
estimated remaining context always take precedence when supplied. These bounds apply per request.

When all reported output tokens went to reasoning, the built-in handler stops without splitting. On other explicit length stops, a root batch can double its limit once if its retry budget allows.
Candidate JSON repair, field correction and growth share the same retry allowance.
If every returned item fails on a recognized role attached to a non-person entity
or an invalid or missing `recommended_action`, the extractor can spend one remaining
attempt on the same input batch. The follow-up prompt contains fixed guidance for the
failed fields and no rejected output. The response goes through the same validation
and must yield a candidate. Mark every candidate from this pass as `model_deferred`
to prevent automatic promotion. This last attempt cannot grow or split. Ordinary empty
selections, intentional exclusions, valid siblings, invalid evidence references and
conflicting legacy identities do not trigger field correction.

A host opting into
`supports_extraction_budget` receives the plan via `extraction_budget`, resolves each actual route,
calls `plan` with its constraints, reports `success` or `truncated` and charges growth against
its transport retry limit. Legacy clients receive ordinary integer `max_tokens`. Generic clients
may expose `last_usage.completion_tokens` for calibrated samples.
`pipeline/_length_recovery.py` splits after unresolved truncation or an input preflight failure.
The OpenAI-compatible transport raises `LLMOutputLimitError` before parsing a partial completion or retrying
a gateway length error. Adapters can raise this `LLMClientError` subclass directly. Legacy explicit length
signals are recognized, but a parse error alone does not identify truncation.
Regenerate inputs from ordered RawEvents, splitting on event boundaries first, then within a single text
of at least 256 characters. Keep the original ID and timestamp, and validate each response against its own inputs.
Each stage shares 15 split operations per extraction pass, up to depth four per initial batch. Each split
adds at most two child attempts, each with its usual parse policy. `CandidateExtractor(max_retries=0)` also
disables candidate growth and splitting. The Octop adapter disables both when host retries are zero.
Merge successful children in order, retaining warnings and call counts (including failed parents).
The Episode count cap also applies to the merged result of the original call. An
unresolved child discards that subtree and stops the pass with `failure_reason`. A valid `__cap_warning__`
is a model-reported candidate count cap and does not trigger recovery.

Runtime reads at most 10,000 session raw events per call, then excludes extracted IDs.
Backend meta persists `extracted_ids/v1/<session>`; the in-memory LRU holds at most 16 sessions.
Eviction or Runtime reconstruction reloads meta, so progress is not process-local only.
After all model batches succeed, candidates and cursor commit in one backend transaction, then update the in-memory set.
Candidate/strict-cursor write failures roll back together. Model failures do not advance the cursor either;
a later retry reruns this pass's input rather than persisting successful batches individually.

These cursor/transaction guarantees belong to Runtime/Service/Bridge `extract`.
Low-level `extract_session` returns no candidates and persists nothing on a failed pass. Backfill
counts actual extraction attempts and skips promotion of a failed session, leaving it eligible for a retry.
This helper has no incremental cursor. Backfill throttles session starts, not individual model calls.

Promotion, page regeneration, and Episode extraction follow the candidate/cursor commit, outside that transaction.
`pipeline/promotion/checks.py` loads cited events and verifies primary quote membership.
Candidate v3.1 asks the model to judge meaning, time scope and support against the full source.
Keep the standalone assertion separate from its continuous quote. `domain/evidence.py` checks the
citation and literal proposed value. A parser-generated span and digest can verify longer excerpts
while the preview stays within 200 characters. For one source, `domain/evidence_values.py` compares
a single explicit amount, date or quantity per dimension on each side. A failed check or model
deferral, including an extraction-time conflict or exception, holds the draft in `needs_review`
with an `evidence review:` reason. Fallback skips these drafts and rechecks older eligible rows.

`domain/proposals.py` validates optional `scope`, `aspect`, `value` and `relation` fields in the
Candidate payload. Older proposals remain readable without labels. Within one resolved entity,
prefer live Atoms with matching scope and aspect, then exact assertions, then similar text.
Both stores read property labels only while the Atom still matches its originating assertion.
The text fallback inspects up to 200 active Atoms. Exclude withdrawn targets before choosing.
In `pipeline/promotion/comparison.py`, distinct objects identified in both assertions
and quotations can justify coexistence. Changed values and directly opposed choices can
veto a merge even if the property labels drift. These checks cannot authorize retirement.
An identical assertion or a supported repeat can merge evidence. Without labels, merging a
paraphrase requires a second model verdict of `repeat`.

**Unreleased.** `domain/retention.py` exposes `preference_erratum` for a narrow
first-person correction. Both high-confidence v3.1 Preferences need independent,
literal, single-source support in the same host, user, session and thread. The user
must explicitly report a typo and restate what has always applied. Promotion rechecks
the unique prior value for that property under the writer lock. Only an automatically
promoted predecessor qualifies. The rule excludes manual and Codex sources. It records
a durable exclusion for the single original event and adds a separate preference.
The earlier management record remains available.

The optional light model can compare one eligible pair if identity resolution left the budget
unused. It can identify independent claims, repetition, a durable change, conflict or exception.
Unresolved similarity, unavailable review and abstention leave a `conflict`. Similarity alone
records no replacement target. Approval then adds a fact without retiring the old one. For new
worker decisions, replacement requires an explicit model change or conflict and a unique target
still matching the journal at approval. Preserve the approval path for older directly flagged
drafts without a worker decision and with one matching live Atom.
Promotion `llm_calls` includes attempted identity and pair checks, even on abstention
or handled failure. The extract total includes those attempts.
A hook invocation can wrap provider retries, so use provider records for billing.
The cursor certifies candidate extraction, not every downstream stage. Pending candidates can resume through promote.
Episodes use an independent prompt over eligible history. A fact-only instruction from a
restricted turn never supplies a diary entry. Episode failures are nonfatal enrichment failures.
The dedicated `Memory.list_episodes`, `Memory.get_episode` and `Memory.search_episodes` readers
serve diary workflows. General tools may retrieve the original messages under the raw policy.
`extract_run` overwrites `last_extract_run` meta only; it does not append journal rows, and the old heartbeat setting no longer controls writes.

### Manual document governance

MemoryService/Bridge → MemoryRuntime → operations.retention shares one implementation.
Hosts supply current USER.md/MEMORY.md and an optional freshness callback; hosts still own file I/O and session-snapshot loading.
`MemoryService.save()` stores and notifies the nonblocking callback registered with `set_manual_review_scheduler()`;
it does not reconcile synchronously. A host worker/maintenance tick calls synchronous `review_new_memory(max_atoms=20)`
and reads current files through the provider. Missing provider/empty files return `None`. Run model review outside the chat turn.
Explicit `reconcile_manual_documents()` defaults to 100 atoms; total document length is capped at 100,000 characters.

Only high-confidence mutually exclusive facts with explicit subject/scope and valid quotations can atomically
soft-deactivate old atoms and create replacement Candidates/journal entries. Adoption follows review.
Uncertainty/model failure does not force deactivation; partial work can continue.
`manual_documents/v1` stores versions, compared assertion hashes, unresolved work, and audit snapshots;
`manual_documents/recall/v1` stores a small suppression manifest. Full files are not bulk-imported into atoms/FTS.

The audit `uncertain` dictionary tracks inconclusive active assertion hashes; compared is not verified.
Without that dictionary in legacy records, checked progress is untrusted: status reads calculate pending work without mutation;
next reconciliation performs a bounded re-audit and writes the resumable new format.
An explicit empty dictionary is valid resolved state and does not restart review.
Recall deduplicates against the actual session's `manual_context` and suppresses conflicting old-atom raw fallback and stale pages awaiting regeneration.
Adoption checks the last reconciliation version; hosts should supply current `manual_documents` to catch changes not yet reconciled.

### Withdrawal and speaker provenance

**Unreleased.** With default capture settings, `application/short_reply.py` can admit
a brief answer to the immediately preceding visible question or enumerated proposal.
Check the conversation, author and speaker roles and a gap of at most one hour. A skipped
turn breaks adjacency within a delivery. The reply keeps its own text and ID. Extraction
may reuse the eligible question across a cursor as context. A uniquely identified field
can follow the reply for later withdrawal. Direct withdrawal requests need no question.
Explicit length, role and privacy settings still apply.

`domain/capture.py` and `domain/disclosure.py` limit recognized private content and
acknowledgements before indexing. Both stores commit opaque restrictions with capture.
`domain/retention.py` scopes them to host and user, or session and thread for anonymous
turns. A typed participant's scope also includes their name and conversation.
`domain/withdrawals.py` recognizes exact statements and selected object-and-field pairs.
An exact target can have up to 512 characters. Both SQL stores read a hint of up to
513 characters per cited user turn. Capture can also record restricted field keys for
longer messages. A cutoff blocks evidence through the control time. A later restatement
can qualify unless a persistent field stop applies. A stop filters new content before
indexing and requires explicit resumption. An ambiguous project request can put a field
on hold pending clarification.

`citation_controls` checks secondary sources and the parents of assistant replies.
Incremental extraction rechecks parents even across the cursor. A successful pass
advances the cursor over skipped turns as well.
On a mixed turn, only an independently grounded instruction may support a fact. The full
turn stays out of raw history results and Episodes. Automatic recall, tools, vector
projection and review recheck source eligibility. Retained exclusions continue to block
purged evidence. Agent path reads use the existing missing-path error for hidden sources.
Direct archive methods, management views, existing exports and host files retain their
own access policies. Historical controls without receipts receive no automatic backfill.

Candidate v3.1 and `domain/identity.py` separate the speaker, fact subject and namespace account.
A host can provide `payload.speaker` with a verified name, Person type and owner or participant role.
Capture applies privacy filters before prompt projection. `Candidate.subject_is_owner`, `Entity.is_owner`
and `Alias.is_owner` decode legacy User. The SQL and v1 boundary encodes owner Person as User for older
readers. Person queries include owners. Promotion, fallback, manual review, Codex preference reconciliation,
duplicate detection and merges check the role. Episode v2.1 omits known participants from the personal
diary. Page v1.2 describes the role. Historical event attribution is unchanged.

`domain/topics.py` normalizes names. `storage/backends/topics.py` and the SQL backends project
`atom_topics` with one initial backfill per namespace. Candidate tags seed links at Atom creation.
Topic edits keep the tree's first label synchronized. Runtime promotes only rows returned by
`Memory.add_candidates`. Rescanning already promoted evidence cannot restore cleared tags or retired facts. Only active facts count. The reserved unassigned
Fact anchor provides the required FK for subjectless saves. Automatic page, merge and naming flows
exclude it. Pure old manual topic anchors remain readable. `resolve_topics` scopes non-personal
queries after entity resolution. A thread can store a topic key separately from a person ID.
Lexical selection filters membership before limiting. Vector candidates recheck current links.
Version 1 backups include explicit Atom tags so an empty list survives a round trip. See ADR-064.

On automatic recall a singular personal pronoun requires a unique, explicit human focus in the same
thread. Topical hits cannot set that focus. Contact checks treat both roles as people, retaining
disambiguated names only on their own facts. Explicit memory search can still consult historical quotes
under raw policy. If a shared name is unresolved the displayed passage must mention it. See ADR-063.

### Runtime error isolation

Online capture, Candidate/Episode extraction, promotion, and raw prompt recall exclude errors by structured provenance only,
without intent/troubleshooting-value keyword lists. Agents choose when to call `memory_save`.
Background capture retains length and other policy filters; explicit saving does not inherit the short-message length limit.
Custom hosts synthesizing error replies mark `payload.octop_runtime_error=true`.
Harness owns `on_failure="error"`, checkpoint task errors, and team-turn exclusion;
this is not a promise that memory recognizes every error message by its wording.

`audit_runtime_errors()` previews by default. Apply mode deactivates automatic atoms/rejects unresolved candidates only when
all evidence is marked errors; provenance protects manual saves/approval/edits.
Legacy fixed error text only creates review hints. Missing/mixed provenance returns `review_atom_ids`/`review_candidate_ids`
without changing those records or raw evidence.

### Page regeneration

Dirty state triggers generation; not every write refreshes a page immediately. Regeneration preserves `## My Notes`.
`summary_version` advances on body generation/editing. Storage-managed `mutation_version` advances on body upsert,
dirty invalidation, manual editing, and successful generation. Regeneration ensures a dirty stub, then reads revision/atoms;
model calls hold no database transaction.

Success/failure writebacks compare the snapshot revision in the backend's conditional UPDATE.
A stale result returns `stale_snapshot` or its original failure reason and logs a failure journal,
without changing newer content, dirty state, or failure counts. A current-revision failure updates retry state only,
not mutation_version. Failed conditional writes never fall back to unconditional upsert.
Fact changes use the existing dirty chain; lower-level bypasses receive no additional governance.
SQLite/PG schema 2 adds default-zero revision columns automatically. SQLite checks/adds under `BEGIN IMMEDIATE`;
PG checks under the initialization advisory lock and ALTERs only if missing, avoiding no-op DDL exclusive locks.
Ordinary page apply retains legacy backend signatures; explicit version conditions require a custom backend's conditional parameters and atomic checks.

**Unreleased.** `pipeline/page/regenerator.py` filters sources before prompting and
rechecks the live inputs at conditional writeback. It records one bounded source list
per generated page. `eligible_entity_page` checks that list for headline retrieval and
agent path reads. Legacy summaries need a bounded scan of possible contributors. A dirty
legacy summary must be regenerated. Model-authored notes cannot become preserved user notes.
In `pipeline/episode/digest.py`, a daily summary with unverifiable sources forces the
roll-up to use eligible Episodes. A withdrawal during generation discards the model result.

`entity dream --review-conflicts` invokes `pipeline/lifecycle/conflict_review.py` to
inspect recent conflicts or repeated `--candidate-id` selections. It returns IDs and
fixed review codes, with a default limit of 20 and a maximum of 100. It makes no model
calls or review decisions. The default `entity dream` still journals entity findings.
`consolidate run` requires compatible author, subject and property evidence. Automatic
merges require matching normalized assertions and quotes. Paraphrases need an explicitly
configured hook within its call budget. Each pair in a group must qualify.

## Recall and reads

**Unreleased prompt selection.** The automatic path keeps its Atom-only default.
The following checks run inside the existing result, time and token budgets.

- `pipeline/recall/scope.py` checks the requested objects and qualifiers against
  visible assertions. A routing label, quote or search phrase alone cannot establish
  a requested value. `focus.py` narrows personal preferences, feedback and as-of queries.
  `permissions.py` can omit a disjoint action after one actor and action match.
  Opposing and qualified rules remain eligible. These checks confer no access rights.
- `router.py`, `employment.py` and `schedule.py` resolve supported questions using
  the requested local time. An approved, source-verified owner appointment can close the
  previous term on its effective day via `domain/role_versions.py`. Earlier lookups
  retain that term. Withdrawing the successor does not reopen it. A weekly exception
  applies only to the matching routine and week. Ambiguous changes can yield no answer.
  A narrow direct-save lookup accepts explicit first-person evidence on the unassigned
  anchor. It cannot turn that anchor into a person or infer an owner from a neighbor.
- `continuation.py` can follow a verified assignment to a requested detail for the
  same person and project. `coverage.py` can replace at most one result after the
  first two with an already ranked lexical Atom from an independent source for the same
  unique owner. It checks retained and incoming evidence and keeps the original cap.
- For a recognized request to publish, `domain/disclosure.py` restricts eligible
  assertions and their sources. A question about a prohibition can still retrieve the
  rule. The host remains responsible for recipients, authorization and the final answer.

`multi_source._admit_atoms` checks live revisions, scope, manual exclusions and evidence
eligibility before assigning compact vector ranks. At the default limit of five, a managed
search can inspect up to 60 neighbors and admit up to 20 semantic votes. A lexical match
keeps its own rank when its semantic vote falls outside this window. For eligible local
queries the optional contextual encoding mixes the focused topic and original request 9:1,
normalizes once and uses the same single nearest-neighbor search and cosine floor.
`OnnxEmbeddingProvider.embed_query_pair` batches compatible short inputs using right
padding and separate masks. Otherwise the encoder retains the two independent calls.
The pair classifier requires dynamic batch and sequence dimensions. A failed checkpoint
setup releases the managed projection and any backend opened by `Memory`.

With default weights and at least one eligible vector match, `rerank.refine_atoms` can score
the first ten Atom candidates against the query. It skips explicit identifiers, mixed tool
results and singleton lists. The router records explicit mentions before waiting on a model.
After inference it rechecks live evidence and subject resolution. If identity changed,
it can revoke its own pinned mention without overwriting a newer selection.
`diversify.select_for_prompt` favors independent citations. For non-aggregate questions,
a reranked lexical and vector match among the first
two visible items may support a different message from the same resolved owner and session.
On aggregate queries without named owners, repeated sessions incur a 0.30 penalty when
they add no visible query terms and 0.18 otherwise. If the owner cap allows one named
subject to fill the list, the final slot favors a second requested subject when eligible.
Mixed tool search uses independent lexical and
semantic ranks, refreshes eligible history and charges Atom and raw bodies to one allowance.

From slot three, a title can connect independent sessions of one subject. A highly ranked
lexical and semantic match for a named owner can reduce the repeat-session penalty, or a
distinct citation can earn a vote if it also survived the pre-model shortlist.
`scope.competing_target` and `fields.dates_instead_of_count` can suppress conflicting
hybrid results before topical focus changes. A cache hit revalidates field ownership.

`pipeline/recall/continuation.py` follows a visible link from an explicit subject to one
person. It can restore a missing link and read a detail with lexical Atom probes, each
limited to 15 ms within the shared budget. Additional facts need visible subject and topic
support, active sources, space under the owner cap and enough remaining tokens. Check
`continuation` and `continuation_timeout`. On empty first-person event lookups,
`multi_source._reported_event` can admit the first managed contextual neighbor for the
unique account owner if its relative date at record time matches the requested period.
Explicit history and tool searches retain their timestamp filters.

`pipeline/recall/names.py` resolves the longest known name or alias at each mention using one batched lookup. An ambiguous mention suppresses automatic atom injection unless the caller supplies exactly one matching participant ID. A contextual match restricts candidates to resolved owners. With a unique anchor, `multi_source._gather_atoms` searches the owner's atoms and normally also the global topic index. A full local window matching the scope can end a compact Han query early outside typed field lookups. A global hit owned elsewhere must explicitly mention the requested entity in its assertion or quotation. Reciprocal rank fusion combines both lists before existing reranking and budgeting. A topic without an anchor searches globally. Date restrictions apply before the backend candidate limit.

`pipeline/recall/fields.py` identifies supported combinations of subject and requested value from the residual query. It expands the existing lexical searches and requires a matching value in the assertion. Scoped cross-owner field hits require a reference to the target in the evidence for that value. Candidate v3.1 retains optional `search_phrases` in the candidate payload. Promotion copies bounded phrases into the atom index. Replacing an assertion discards its generated phrases.

For automatic recall, `scope.py` checks identifiers, named projects, explicit environment conflicts,
requested properties and cross-application conflicts in the displayed assertion. `multi_source.py`
tries literal identifiers first and can search an unresolved project name if common words filled the
window with unrelated hits. It removes redundant Han phrases from the index OR expression. The reranker
keeps full lexical terms. `relevance.py` shares bounded English variants across candidate retrieval and
scoring, including searches from `watch` to `watches` and back. Mixed identifiers stay literal.
SQLite removes absent expansions in the same FTS read. PostgreSQL evaluates
the Latin query once and scores Han substrings before discarding zero-score rows. Both retain the
active, time and namespace restrictions. No index migration is required.

The thread stack stores transient focus. `names.project_hint` and `parser` identify project switches,
local-only wording and field follow-ups. Ambiguity or an unknown switch clears focus. A timestamp
tie after a comparison cannot resolve a bare pronoun. `router` also carries normalized labels
for resolved names. `diversify` charges label tokens for multi-owner prompts. The prefix is added
only when rendering. These requests bypass the result cache. Single-owner cache hits recheck
live membership. `fields` checks supported attributes including ports, image tags, branches,
titles, roles and ownership. PostgreSQL retries missed digit-bearing identifiers next to
multibyte characters with a bounded literal pattern. `scope` checks marked workplace owners,
physical fields and address lookups across both prompt channels. A verb such as "address"
alone does not establish an address request.

`core.Memory.merge_entity` checks the destination before moving facts. The move, counts, dirty
markers and journal use the same SQL transaction. The managed Chroma callback runs after commit.
`storage/vector/managed.py` reconciles assertion fingerprints and owners, including rows from older
writers. Owner-only changes use metadata updates. Managed neighbor search now applies resolved
owner IDs before taking the nearest hits. SQL filtering remains authoritative. See
[ADR-060](DECISIONS.md#adr-060-preserve-owner-identity-through-follow-ups-and-derived-indexes-local-implementation).

For the explicit evidence corpus, `application/runtime.py` applies policy before calling
`pipeline/recall/evidence.py`. Up to 14 terms retrieve at most 32 raw hits each. A Han miss can inspect
a recent tail of 128 records once. Only eligible dialogue is ranked. Excerpts are at most 360 characters
with the source path, timestamp and speaker. The shared raw path projection accepts colon-separated
transcript keys. Other opaque external keys use one tilde-prefixed UTF-8 hex segment for round-trip
lookup by ID. These virtual paths never become host file reads. The tool performs no writes, model calls or prompt injection.
For explicit app lookups, `pipeline/recall/observations.py` detects an app introduction,
limits index probes to the first seven discriminating terms with at most 16 hits per term,
and checks visible product and navigation cues. It ranks accessibility excerpts only if there are
eligible `RootWebArea` observations. Historical speaker questions still use dialogue ranking.
`evidence_kind="page_observation"` identifies this source. Optional 1-based `from_line` and
`lines` apply to the rendered Markdown document. An image-free projection may lack an exact range.
`server/mcp.py` also screens its literal raw hits with `eligible_history` before returning paths.
See [ADR-059](DECISIONS.md#adr-059-separate-quotation-lookup-from-automatic-recall-local-implementation).

`pipeline/lifecycle/dreaming.py` audits a cursor-bounded page of active atoms. The idle worker, background `review_new_memory`, and CLI `entity dream` reuse it. Journal entries under `entity_review` identify the source atom, quote, owner and suggested matches. Inspect them with `journal list --action entity_review`. Name-only evidence cannot change ownership. Candidate approval accepts an explicit entity ID for reviewed ambiguities.

For optional tracing, pass a fresh `stage_timings_ms` dictionary to `MemoryService.recall`
(default `None`). The call clears it and records cumulative milliseconds from the stage timer
at checkpoints reached. Empty can indicate an early return or cache hit. A key ending in
`_timeout` identifies partial work. Partial results skip cache publication. The timer does
not replace end-to-end latency measurement. Callers should feature-detect
`supports_recall_stage_timings` when supporting older libraries.

Prompt recall follows parse → resolve → scoped cache check → source restrictions → gather → provenance and scope checks → rerank → select within budget → render.
`relevance.py` bounds lexical expansion, combines local concept coverage with independent lexical and vector votes,
and adds soft date and value cues. A single month supports ranking. Recognized day windows are half-open, based
on caller-local boundaries then converted to UTC. `scope.py` checks visible handles, product names and
environment conflicts. Duplicate or over-budget candidates consume no owner quota. Comparison and total
questions can favor complementary quote sessions. Generic overviews and explicit ranking weights preserve their priors.
Automatic recall rechecks active candidates after a vector read. The optional thread cache checks live sources
on hits and is bypassed for vector stores. SQL reads and vector reads use separate bounded workers.
Tool searches keep their multi-layer rules.
`recall_for_prompt(atom_only=True)` is the automatic-injection default, gathering atom and optional vector atom hits only.
By default an Atom miss returns empty. Hermes prefetch and CLI use this default.
An explicit `MemoryService.recall(include_evidence=True)` can request a single historical
quote under `MemoryRuntime.prompt_evidence_policy`. `pipeline/recall/evidence.py` applies
session, role, privacy, provenance, scope, duplicate and budget checks after Atom selection.
The last slot accepts a raw excerpt only on success. After history lookup, revalidate the selected
Atoms and discard any that cannot be verified within the remaining budget. Both built-in backends implement
`PromptEvidenceReader`. GC retains only a `prompt_excluded/v1/` key derived from each
surviving source ID of a retired Atom or rejected Candidate, removed with the source.
Before deleting a restricted parent turn, both backends transfer its exclusion to surviving direct
replies in the same conversation. Only assistant messages require a reply marker lookup.
Manual facts incur no additional receipt query. Withdrawal also blocks explicit history reads. A rejected draft
alone restricts prompt quotation. Removing the reply removes its marker in the same transaction.
Runtime `memory_search` explicitly passes `atom_only=False` for ordinary tools and preserves configurable raw fallback and host Markdown.
OpenClaw hybrid prefetch sends `atomOnly: true`; Runtime then skips non-atom sources and host files. The plugin also filters
host-prefetched/returned results and prompt rendering to canonical atom paths. Explicit tools keep existing sources.
The optional caller-owned pipeline cache distinguishes resolved entity IDs, the result limit, coverage floor, atom-only mode, raw policy, current session, and manual-document snapshots.
Runtime does not reuse complete results across calls. A leading local-only instruction bypasses new Atom-only recall.
Explicit mentions override pronouns. Strong dependent questions such as `its deployment port` need one most recent entity for automatic recall. Ties abstain. An unresolved explicit project or ambiguous alias invalidates only the current thread's active-entity stack via backend eviction with `keep=0`. An unfamiliar project hint needs visible name evidence and a journal citing it cannot take over as the thread subject.
For anchored questions, lexical and vector Atom candidates must support the requested project properties, including a labelled port number, a branch or merge target, an image tag, a title language, a budget or an owner. A compound question can admit separate facts for each requested property.
For automatic Atom evidence owned by an explicitly named entity, prefix the rendered fact with `[topic="…"]` using its normalized query spelling. Only word characters, spaces, periods and hyphens up to 64 characters qualify. Charge the prefix to the Atom budget, preserve matching facts for separate labelled owners during duplicate suppression, and leave stored assertions, snippets and tool paths intact. Explicit raw search with a resolved pronoun needs the name or alias in the evidence.
`parser.py` preserves an unspecified last-time window for bare follow-ups but removes the one-day cutoff when a subject is supplied. Explicit dates still apply.
`multi_source.py` probes ticket and release IDs before generic terms. Candidates including vector hits must contain a requested ID in the displayed text. A named project's raw evidence needs an explicit owner name or alias. Page headlines must match a residual topic or reference. They render as `page/<entity_id>.md` with layer `page` and keep the headline budget.
Ordinary raw search probes at most 16 terms, with spare slots for lower-weight English variants on sparse multiword queries. Han questions use up to 24 probes, covering short words across the input before overlapping long phrases. Identifier search probes up to 16 references including both version spellings. Each probe takes at most 32 events. Fuse by event ID using reciprocal rank weighted by the size of each returned list before the usual rerank. Each raw source pass compiles one weighted term pattern for all passages, with exact references still using their own spans. Duplicate suppression reuses token sets within one request. It skips intersections only when even a subset would fall below the threshold. Budgeting counts contiguous U+4E00–U+9FFF runs with the original two independently rounded buckets.
`multi_source.py` applies a soft speaker preference for first-person questions or references to previous assistant advice and discounts long turns before selection. `passage.py` chooses a contiguous window of up to 480 projected characters before admission, reranking, deduplication and budgeting. It favors nearby distinct terms, exact reference spans and a scoped name. A narrow class of personal questions requires related terms near one another in a sentence. These checks affect raw hits only. Source paths, automatic Atom-only injection and durable writes are unchanged.
`aggregate.py` detects explicit count, sum and comparison requests without overriding exact references. Exclude current-conversation and hidden raw records before computing coverage for these queries. Split Han subjects at count words and conjunctions. Discount generic terms and estimates, favor matching units and direct statements, and group spelling variants under one term. Greedily discount repeated terms within the first eight raw selections, with an extra discount for a repeated session. Different subjects can share a session. Standard reranking, suppression, budgets and fallback policy still follow. A port or version by itself does not support a measured total, including on automatic Atom lookup. Multi-source raw snippets expose a speaker derived from the event type only. Unknown roles retain `raw`.
Execution order is separate from fusion order. On aggregate queries, literal subjects precede common measurement terms. Long Han questions visit different clauses early so a preamble cannot monopolize the lookup. Explicit references keep their existing order. Spelling expansion and fusion use the original order to preserve completed reads.
`timeout.collect_raw` runs term probes sequentially in one bounded worker per request. Up to eight raw reads may be outstanding per process, independently of vector workers. Slot acquisition, owner lookup and probes share one raw deadline clamped by the remaining total budget. Adaptive search can use spare time from earlier stages. Each finished term publishes one batch. A late read retains its slot until it exits and cannot change a returned snapshot. `multi_source.py` ranks the resulting batches on the caller thread before admission, clipping and reranking. Partial and complete results use the same visibility, filtering and evidence rules.

For ordinary `adaptive` tool queries, `adaptive.py` locates indexed passages. In `multi_source.py`,
the first visible batch is published before any additional reads. When a passage leaves gaps or several
passages compete, probe up to four literal subject terms within the same deadline. Cycle through clauses
with missing terms first. Each probe reads up to eight events and the combined message list contributes
up to eight candidates. Fuse by raw event ID using reciprocal rank. The first supplemental match has
the weight of the third window. An event matched by both keeps its indexed passage. For a mixed
result, `passage.py` can elide leading context before a late match so the term fits in a 200-character
preview. Preserve screen headers and passages that need named or personal context. The existing
cross-layer ranking and allocation steps still apply. Exact references and aggregate questions keep
their specialized probes.
`recall_with_status` keeps a request-local stopwatch. A timed-out stage or exhausted budget before a source marks the lookup incomplete and prevents cache insertion. Explicit `MemoryRuntime.memory_search` forwards the incomplete status via `warning`, preserving an existing index hint. An empty result repeats that text in `empty_reason`. Automatic Atom-only requests and the public `RecallResult` structure do not expose diagnostic text.
With multi-source retrieval, raw fallback excludes raw when durable results exist rather than topping up the count;
current session/thread scope excludes that conversation's raw.
Both recall pipelines use the raw text projection for candidates and snippets. SQLite FTS5 and PostgreSQL GIN index
that projection before matching, ranking, and limiting. For contiguous Han literals of at least two characters, PostgreSQL checks the projected substring within the namespace and orders by newest timestamp then ID. Its simple dictionary can index an entire sentence as one lexeme. Image-only events contribute no search text, and SQLite excludes
them from BM25 statistics. Fresh stores install empty current indexes. `db upgrade-index` calls `Memory.upgrade_search_index()` for historical
rows. Explicit tool search checks SQLite version markers or the versioned PostgreSQL index's validity, skips
pending raw search and reports an upgrade hint alongside other hits. Low-level raw search raises
`SearchIndexUpgradeRequired` until maintenance commits. `Memory.search_raw()` returns
original records for matching captions. `memory_get` reads the original evidence through a virtual path.

## Storage and connections

SQLite isolates namespaces with table prefixes; PostgreSQL uses shared `octop_memory` schema and namespace-first keys.
Chroma and Qdrant are optional indexes. SQL owns facts and transactions. Managed Chroma has real integration coverage. Qdrant tests use a mock.
LangGraph checkpoints optionally persist execution state; `checkpoint_ns` differs from the memory namespace.
SQLite and PostgreSQL retention select checkpoints by count or age, then keep the ancestry and writes needed by each survivor.
The saver serializes planning and deletion in a single transaction per thread. Only a survivor that can restore
without its deleted parent loses that link. IDs, payloads and pending writes stay intact.
Offline migration honors its caller's explicit `protected_ids` before evaluating replay dependencies.
Harness uses scheduled SQLite cleanup with `skip_pending=True`, leaving checkpoints with pending head work intact.
For root-only threads Harness also supplies its messages reducer. A retained boundary with only a message
dependency can store a full DeltaChannel snapshot in the pruning transaction. The boundary keeps its ID,
metadata and writes. The planner keeps dependencies for other channels and unrecognized checkpoint formats.
PostgreSQL stores the message seed in the native versioned blob table and reserves existing checkpoint, blob
and write rows for the target thread with NOWAIT before replanning in the apply transaction. Other threads
can keep writing; preventing new target-thread inserts remains the host activity/offline contract. Consistent PG replay handles a reader that fetched the retained
boundary before it was detached. PostgreSQL releases blob versions only when every surviving checkpoint
in that namespace has stopped referencing them. Retained branches that can reuse an integer message
version keep their replay ancestry. PostgreSQL uses the native saver to generate branch-safe versions
for new writes. Its compatibility adapter normalizes legacy integer versions for LangGraph comparisons
while preserving their original stored blob keys.
The PostgreSQL dispatcher requires an explicit caller-verified thread ID and offline confirmation for writes.
Generic scheduled maintenance has no ownership source and still skips PG pruning. A host with verified thread IDs can
coordinate synchronous graph operations with `Memory.checkpoint_activity(thread_id)`, asynchronous operations
with `Memory.acheckpoint_activity(thread_id)`, and try-exclusive
`Memory.checkpoint_maintenance(thread_id)` across preview, thread-scoped backup, and apply. The storage implementation
lives in `postgres_checkpoint_coordination.py`; locks use the actual saver schema plus thread ID, independent of
memory namespace. Every writer must participate. Activity scopes share one separate session per process/configuration
while active, with no saver pool checkout across a turn; maintenance uses a separate short-lived session. Each
participating saver I/O takes a short shared transaction guard before validating the activity session, fencing
stale graph reads/writes after connection loss. Async saver workers settle before cancellation reaches the host.
Preview, thread-scoped backup and pruning reuse the exclusive maintenance connection in its owning context,
so connection failure aborts maintenance. Thread-scoped backup statements time out after 30 seconds. SQLite
coordinates the same activity and maintenance methods with `sqlite_checkpoint_coordination.py`: an in-process
gate, then a reference-counted sidecar file lock, then the saver connection. Maintenance never waits and never
upgrades a shared lease. Non-cooperating writers are outside this protocol. The backend-neutral
`storage/checkpoint_activity.py` token tracks accepted asynchronous saver workers on both backends. Scope exit
stops admission, drains its accepted workers and marks the token ended; inherited late child tasks fail closed.
Async generator pulls and close must share the owning execution context.
Opt-in subgraph removal preserves threads with stable or unrecognized namespaces and checks the reconstructed
root reply when the caller supplies a messages DeltaChannel. SQLite can snapshot that messages channel even when
completed task subgraphs will be removed. Other incremental channels keep their replay ancestors.

Each SQLite backend has one connection and a reentrant lock across complete SQL/results, transactions, maintenance, and close.
Failed standalone writes roll back; close waits for operations and never reopens. Different backends have independent locks;
checkpoints use a separate connection and transaction. See ADR-039.

PG shares business (8) and checkpoint/maintenance (4) pools by process, normalized DSN, and driver options, not namespace.
Ordinary cursors lease short transactions; explicit transactions hold one connection and backend lock, without reconnecting later writes
in a broken transaction. Pools use `min_size=0`, `max_idle=600`, liveness checks, at most 64 waiters, and a 30-second timeout.
Lease close is idempotent; only the last release closes the pool. Checkpoint DDL initializes once per pool under serialization;
failure releases the lease and permits retry. Maintenance shares the autocommit pool. See ADR-040.

## Host files and migration

`HostFilesIndex` is a separate SQLite file index even with PG memory.
When enabled, it scans MEMORY.md, USER.md, DREAMS.md, date-named `memory/*.md`, and default `topics/*.md`/`projects/*.md`
or an explicit allowlist, not the whole workspace. Only safe relative Markdown globs are accepted;
anchors, hidden paths, and `..` are rejected. Reads use indexed snapshots rather than rereading live files.
File indexing and semantic document governance are separate; a hit does not prove reconciliation occurred.

Portable agent discovery defaults to `~/.octop/agents/*/memory.sqlite` and `~/.octop-harness/*/memory.sqlite`.
Use `list_sources(extra_paths=...)` elsewhere; no data moves automatically.
JSONL export/import and `.hmpkg` handle cross-database/host migration. Checkpoint format maintenance supports SQLite only;
see [CONTRIBUTING](../../CONTRIBUTING.md#checkpoint-maintenance).
The unreleased exporter selects JSONL v2 when `operations/migration/protection.py`
finds supported retention records. Otherwise it keeps v1. Protected streams carry a
typed allowlist of opaque records including withdrawal controls, reply links, exclusions
and role end dates. Export derived tables with their required sources. Import checks
record counts, checksum, identities and footer in one transaction, preserving stricter
local restrictions. A protected portable package requires `host_rewrite=keep`.
For old-name configuration/path/schema migration, see the
[integration guide](../integrations.md#renaming-and-migrating-existing-installations).
