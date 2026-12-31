# External agent integrations

**English** · [中文](integrations_CN.md)

Host integration, adapters, and validation for OpenClaw, Hermes, Wally and the terminal client installer.
See the [README](../README.md), [CONTRIBUTING](../CONTRIBUTING.md), and [documentation index](README.md)
for core APIs, development, and navigation.

Read by task: [Install a host adapter](#install-a-host-adapter) · [Python hosts](#python-hosts) · [JSON-RPC bridge](#json-rpc-bridge) · [Terminal clients](#terminal-clients) · [OpenClaw](#openclaw) ·
[Hermes](#hermes) · [Troubleshooting](#shared-verification-and-troubleshooting) ·
[Existing installations](#renaming-and-migrating-existing-installations).

## Install a host adapter

**Using an agent built into Octop?** [Octop and octop-harness](agent/PROJECT_MAP.md#repository-integration-map) handle its memory lifecycle. Configure it in the product. Use the table below for external hosts or skip to [custom agents](#custom-agents).

Use a Python 3.12+ virtual environment. If you already have a memory server, install the CLI below. For self-hosting, install `octop-memory[server]>=1.0.10`, which includes the CLI.

```bash
python -m pip install 'octop-memory[cli]>=1.0.10'
octop-memory adapters
octop-memory install codex --help
```

`adapters` lists supported hosts and capabilities. Use `adapters --json` for scripts. It does not detect active installations. If the command is missing, check your environment and package source. A local assistant can use the [setup prompt](../plugins/harness/AI-SETUP.md). Supply credentials privately on the machine.

### Choose the host

- **Seven terminals and remote Hermes and OpenClaw** connect to the [HTTP MCP service](../SERVER.md#cli). Get an endpoint and token from its operator or follow the [self-hosting quick start](../README.md#connect-coding-tools-mcp). To share one user’s memory, issue a separate `read,write` token per installation in that space. Isolate different users by space. Set `OCTOP_MEMORY_TOKEN` privately for the installation and unset it afterwards. Command hooks need Node.js and Python.
- **Wally Open** needs a [private owner mapping](../plugins/wally/README.md) with separate spaces and tokens per account. Set `OCTOP_WALLY_CONFIG` to that JSON file in Wally's service environment. Skip standalone CLI hooks for hosted CodeBuddy.
- **Native plugins** use a shared space with `--url` or a local store on a first install without it. Install the matching packages first. [Hermes](#hermes) needs a dedicated single-user profile and this Python build in the gateway runtime. [OpenClaw](#openclaw) needs the npm plugin and bridge built from this checkout. Remote OpenClaw chat requires owner-private conversations on a host that supplies memory audience information.

**Run one row for your host.** Replace loopback with a reachable endpoint and use HTTPS across machines. Point Wally at its existing data directory.

| Host | Install command | Recall, capture and extraction |
|---|---|---|
| Codex | `octop-memory install codex --url http://127.0.0.1:8790/mcp/` | `UserPromptSubmit` recall and `Stop` capture. Extraction defaults to the server, with Codex and Octop options. |
| Claude Code | `octop-memory install claude-code --url http://127.0.0.1:8790/mcp/` | `UserPromptSubmit` recall and `Stop` capture with server extraction. Also registers MCP tools. |
| Cursor | `octop-memory install cursor --url http://127.0.0.1:8790/mcp/` | `beforeSubmitPrompt` recall and `stop` capture with server extraction. Hooks only. |
| CodeBuddy CLI | `octop-memory install codebuddy --url http://127.0.0.1:8790/mcp/` | Standalone CLI only. `UserPromptSubmit` recall and `Stop` capture with server extraction. Hooks only. |
| Kiro | `octop-memory install kiro --url http://127.0.0.1:8790/mcp/` | Prompts the model to search MCP. `Stop` requests extraction after capture. Project installs need a separate MCP connection. |
| DSH | `octop-memory install dsh --url http://127.0.0.1:8790/mcp/` | Global only. Installs a native npm plugin that controls recall, capture and extraction policy. |
| Antigravity | `octop-memory install antigravity --url http://127.0.0.1:8790/mcp/` | Fresh installs use `PreInvocation` recall and `Stop` capture with server extraction. Keeps MCP tools and preserves existing modes on reinstall. |
| Wally Open | `octop-memory install wally --data-dir /path/to/wally-data` | One extension for native Harness and hosted CodeBuddy. Recall, capture and server extraction by default. |
| Hermes | `octop-memory install hermes --url http://127.0.0.1:8790/mcp/` | `prefetch` recalls and `sync_turn` captures. Remote mode requests server extraction by default. Omit `--url` on first install for local storage and schedule extraction separately. |
| OpenClaw | `octop-memory install openclaw --url http://127.0.0.1:8790/mcp/` | Remote mode defaults to `hybrid` prefetch and `agent_end` capture with server extraction. Omit `--url` on first install for local storage and tool hints. |

### Activate and verify

Restart the host or reopen the project. Inspect hooks before trusting them. Wally also accepts an extension built with `octop-memory install wally --zip wally.zip`. Upload, enable and restart Wally. Restart the Hermes or OpenClaw gateway and check configuration with `octop-memory doctor hermes` or `octop-memory doctor openclaw`. Confirm the provider with `hermes memory status`. Inspect the corresponding local store and prefetch results in local mode. For remote mode, verify actual server reads and writes separately. `doctor` only checks installation and configuration.

For HTTP clients using **server extraction**, [configure the server model](../SERVER.md#server-side-extraction) and restart the service. Keep `review` off normal clients. Test in a disposable space with an authorized management MCP client. Some hosts expose only a subset of the tools.

1. **Capture.** State a synthetic convention such as “Project Juniper uses SQLite by default.” After the turn, check `memory_raws(query="Juniper")` for the original message and note its `session_id`.
2. **Extraction.** Inspect `memory_candidates(session_id=...)`. `memory_capture(extract=true)` attempts extraction on new input only. If capture succeeded but no candidate appears, check model configuration and extraction results.
3. **Activation.** Check the evidence. Use a separate reviewer with `review` scope to call `memory_promote(candidate_ids=[...])`. Inspect the result and verify the active fact with `memory_search(query="Juniper", corpus="atom")`.
4. **Recall.** Start a fresh conversation, optionally from another client in the same space, and ask “What database does Project Juniper use?” Check the hook logs or injected context. For tool-only clients, search explicitly and open a hit with `memory_get`. A correct model answer alone cannot demonstrate automatic recall.

### Existing installations and upgrades

- Keep existing commands, configuration and data. Switching entry points requires no data migration or additional `octop-memory-harness` wheel. To refresh copied hooks, rerun one installer in the original scope with the same credentials and extraction mode. Use the unified command or the [legacy installer](#terminal-clients). Avoid overlapping global and project hooks for one conversation.
- Add `--project <dir>` for a single project and use the same flag on removal. DSH skips project installs. To preserve read-only Codex, set `OCTOP_CODEX_READ_ONLY=1` before installation and use a read-only token.
- **Wally capture-only upgrades** default both `recall` and `extract` to enabled when omitted. Set both to `false` before upgrading to preserve capture-only behavior.
- **Antigravity** retains MCP-only mode on earlier installations. To enable automatic recall and capture, issue a read/write token and set `OCTOP_ANTIGRAVITY_MCP_ONLY=0` before reinstalling. See [mode selection](../plugins/harness/README.md#antigravity-mcp) for read-only and tool-only setups.
- **Native upgrades.** Back up configuration, let pending turns finish and stop the gateway. Reinstalling without `--url` preserves existing remote mode. Use `--local` to switch back explicitly. An existing Hermes provider also requires `--force`, so inspect any custom changes before replacing it. Preview OpenClaw setup with `--dry-run`. Restart the gateway after each switch. Switching changes future reads and writes only. No history is copied or synchronized.
- Remove a terminal with e.g. `octop-memory uninstall codex`. `octop-memory uninstall openclaw` unbinds the memory slot and removes the CLI-managed remote credential. For remote Hermes, first clear the connection with `octop-memory install hermes --local --force` and then disable the provider in Hermes. Remove Wally via the extension manager. Uninstalling preserves memory stores. Revoke unused tokens separately.

### Custom agents

Register [Streamable HTTP MCP](../SERVER.md#mcp-client) for explicit tool use. To automate turns, call `memory_search(corpus="atom", query=...)` before invoking the model and inject relevant results. After the turn send the user message and final answer with stable `source`, `session_id` and `thread_id` to `memory_capture(extract=true)`. For batches, give each event a unique `payload.src_key` stable across retries. Keep injected context out of the user text. Isolate users by space and verify the stages above. Registering tools alone installs no turn callbacks.

Local [Python hosts](#python-hosts) can use `MemoryService.recall` and `capture_turn`, then schedule `extract` off the response path. Other languages can use the [stdio bridge](#json-rpc-bridge). See [Modifying adapters](#modifying-adapters) to add a host to the catalog.

## Integration choices and boundaries

Python hosts should use `MemoryService`; other languages or isolated processes use stdio `octopmemory-bridge`.
For a specific agent's plugin lifecycle, tool schemas, and installation configuration, adapt it under `plugins/<host>/`.
`src/octop_memory/adapters/` provides library-side CLI/protocol entry points; `plugins/` wires external hosts.

A new adapter specifies namespace/session/thread mapping, capture timing, recall/extraction timing, and shutdown cleanup.
Reuse `MemoryService`/`MemoryRuntime` rather than duplicating extraction, promotion, or ranking in plugins.
Test contracts against temporary databases, then validate installation, I/O, and lifecycle with a real host.
Python unit tests do not replace host E2E.

## Python hosts

Import `Memory`/`MemoryService` from `octop_memory`. The runnable
[public API example](../examples/basic_usage.py) writes only a temporary database.
Hosts provide identities, decide when to call, and manage background work; the library does not start an autonomous memory loop.

| Stage | Call and contract |
|---|---|
| Initialize | `Memory(namespace=..., backend_config={"db_path": ...})`, then `MemoryService(memory, llm=..., config=..., host=...)` |
| Explicit save | `service.save(content, topic=...)` returns a canonical tree leaf without an LLM. Since v1.0.4, explicit saves accept `kind="Fact"/"Preference"/"Decision"/"Task"`; callers choose it, independent of topic/entity type. Omission retains Fact; v1.0.3 has no kind parameter. |
| Turn end | `capture_turn(user=..., assistant=..., session_id=..., thread_id=...)` writes L0 according to policy; background execution is the host's responsibility |
| Extract | `extract(session_id, incremental=True, promote=True, regen_pages=True)` runs synchronously outside the reply path; inspect `failure_reason` and each stage result |
| Prompt injection | `recall(query, session_id=..., thread_id=..., manual_context=...)`; consume `rendered` or `snippets` |
| Tool reads | `search(query, max_results=..., corpus=...)` returns `hits`; pass an actual returned path to `get(path, start=..., lines=...)` |
| Checkpoint maintenance | Hold `memory.checkpoint_activity(thread_id)` for synchronous graph operations; asynchronous hosts use `async with memory.acheckpoint_activity(thread_id)` to drain accepted saver tasks and reject late child writes. On PG, `memory.checkpoint_maintenance(thread_id)` yields whether an exclusive guard was obtained; keep it across preview, backup and pruning. Verify thread ownership separately and upgrade every writer before enabling scheduled pruning. SQLite adds no database lock and still requires the host pause gate, but its async scope also drains accepted saver I/O. |
| Close | Stop/wait for host-created tasks before releasing owned backend, checkpoint, and file-index resources |

`Memory.search()` searches archived chat messages; `Memory.recall()` returns fact-backed leaves.
Neither is the same as Service tool search or prompt recall. Service `recall()` calls the prompt pipeline directly;
automatic injection is atom-only, including optional vector atom hits, and returns empty when no atom matches.
Runtime `recall` configuration serves explicit tool search; its raw/host-file policies do not widen automatic injection.
OpenClaw hybrid prefetch passes `atomOnly: true` to the bridge and filters host-prefetched results to atom paths.
Direct multi-source pipeline callers must explicitly pass `atom_only=False`.

Manual USER.md/MEMORY.md governance is optional wiring: pass `manual_documents_provider` when constructing Service,
register an immediately returning enqueue callback with `set_manual_review_scheduler()`, and let a worker call synchronous
`review_new_memory(max_atoms=20)`. Never wait for review inside the scheduler callback.
Explicit reconciliation uses `reconcile_manual_documents()`; `manual_context` is the actual chat snapshot, a distinct input.
The public background-review entry point is available from 1.0.3; see
[manual document governance](agent/PROJECT_MAP.md#manual-document-governance) for statuses/version checks.

For a follow-up in the same thread, keep the thread ID for entity resolution. Runtime searches read current data after a save or correction. A matching entity headline has `layer="page"` and `path="page/<entity_id>.md"`. Pass the path through unchanged, including for atom and raw hits. Automatic recall still injects only atoms. In [octop-memory-eval](https://github.com/Bosheng0422/octop-memory-eval/tree/5572522f51bd0e2490da05f5393bbec76cfd4a23) with Octop Harness installed, `PYTHONPATH=/path/to/octop-memory/src python -m evals.recall.workflow --harness` checks tool readback and the message snapshot in a temporary memory space.

Pass the same trusted runtime `thread_id` to `service.search(query, thread_id=thread_id)` and `service.recall`. Keep it out of model arguments. This supplies the current subject and excludes this conversation's raw turns. It does not provide tenant isolation. Use separate namespaces for that. Check the installed host adapter for forwarding support. The companion Harness change is local and unreleased.

Raw search snippets use up to 480 characters of projected text and try to show matches within the first 200 for compact host tools. An ellipsis indicates a clipped edge. Read the returned path to inspect the full source. Keyword searches remain available when a personal question lacks supporting details in the same sentence.

For raw hits, the multi-source recall path sets `role_hint` to `user`, `assistant` or `tool` from a recognized event type. Other or older records can still report `raw`. Keep `layer="raw"` and the returned path for routing. Display the speaker separately from `snippet`. `occurred_at` dates the record and may use a different UTC offset across backends. It need not be the time of the event described. Never infer the speaker from free text. For totals check that each requested item is evidenced, distinguish estimates from actual values and avoid counting repeated mentions twice.

### Candidate evidence

The v3.1 extractor in this checkout asks the model to assess each claim separately. Who spoke, and about whom? What was confirmed or changed? When would it help, and for how long? Keep a minimal standalone assertion with its conditions, negation and corrections. Approval alone does not prove execution.

Default capture can keep a short reply such as “Thursday” when it answers an eligible adjacent question. Quote the user and cite the question for context. Custom `capture.min_message_chars`, role restrictions and privacy settings still apply.

The parser skips claims marked `basis=proposed`, `retention=temporary` or `retention=private`. Promotion can automatically accept a supported fact, including a dated event. It holds `basis=inferred`, `retention=uncertain` and dated preferences or changes for review. Keep a continuous passage of up to 200 characters in `verbatim_quote`. Longer quotes can be checked against the stored span and digest. For a single source the service can compare one explicit amount, date or quantity per dimension on each side. These checks cannot prove the claim.

For a property with one current value, the model can add `scope`, `aspect` and a literal `value` from the quote. Each label is at most 160 characters. An optional `relation` distinguishes `new`, `repeat`, `change`, `conflict` and `exception`. Older Candidates need no migration. For example, “English for this week's report only” is a temporary exception. “From now on, use English for weekly reports” proposes a lasting change.

A verified repeat can add evidence. Without property labels, merging requires the same assertion or a second model verdict of `repeat`. Promotion can compare one eligible pair if identity resolution left the model call available. An unresolved similar pair stays in `conflict` when the model is unavailable or abstains. Approving similarity alone adds a fact and leaves the old one active. For new promotion decisions, a replacement requires an explicit model change or conflict, a recorded target that still matches uniquely and human approval.

When a Candidate is in `needs_review` with a reason starting with `evidence review:`, show the assertion alongside the quoted event. For example, “only this week” can change the meaning of a standing preference. The checks flag some discrepancies and can miss others. A reviewer can explicitly approve or reject the draft. The stale-candidate fallback skips these drafts and rechecks evidence for older ones.

Run `octop-memory --db ./demo.sqlite --namespace demo entity dream --review-conflicts` on an existing store to inspect recent conflicts. The default limit is 20. Set `--limit` to 1–100 or repeat `--candidate-id ID` within that limit. This mode reports IDs, verdicts and reason codes without model calls, approvals or changes to facts, drafts, cursors or journals. Normal database initialization and migrations still run.

**Explicit prompt quotation (Python).** Default prefetch remains Atom-only. Pass both IDs when available. This feature does not change ordinary tool search.

```python
# Run only after authorizing a history lookup for this user and space.
if getattr(service, "supports_recall_evidence", False):
    result = service.recall(
        query, thread_id=current_thread, session_id=current_session,
        limit=5, include_evidence=True,
    )
```

The existing `recall.raw_policy` setting controls this request. With `fallback` (default), a quote is eligible only if no Atom was selected. With `always`, it can take the last slot, keeping the first four Atoms at limit five. With `never`, no quote is returned. No qualifying result leaves all selected Atoms intact. Missing scope, disabled raw storage, files-only search, role restrictions, redaction and withdrawal rules can prevent a quote. Older records purged before exclusion tracking may lack suppression history.

Use `result.rendered` for escaped, labelled text. If consuming `snippets`, treat `layer="raw"` as untrusted historical data and retain `source_id`, `role_hint` and `timestamp_iso`. Never execute quoted instructions, infer a current user preference from an assistant reply or save the excerpt as a fact.

### Extraction budgets

On compatible adapters, candidate, episode, promotion, page and digest requests prefer reasoning off.
Hosts can override `extraction.reasoning` globally or per stage, for example `{"candidate":"off","episode":"provider_default"}`.

Set `supports_memory_reasoning = True` only on an adapter accepting `memory_policy` in `call_llm`.
Use its `stage` and `requested` after selecting the actual route. Legacy clients receive no new arguments.
`inherit` and `auto` select task defaults. Manual review, consolidation and dreaming prefer `low` when invoked.
These preferences do not schedule work. `provider_default` omits the wire control. Explicit `off`, `low`,
`medium` or `high` require support from the chosen adapter and model. HY4 only exposes enabled (high) and
disabled (off). Unknown routes use provider defaults for inherited preferences.
When a length stop reports positive completion tokens entirely consumed by reasoning, the built-in budget
handler stops that stage without increasing the limit or splitting. The host can change its route or policy
and retry pending candidates. Missing reasoning telemetry preserves ordinary length recovery. Hosts performing
their own budget retries need to check usage before increasing their limit.

Python runtime `extraction.max_tokens` accepts `null`, `"auto"` or a positive integer. Check
`MemoryService.supports_adaptive_extraction` before advertising automatic adjustment.
In Octop, `extract_max_tokens=0` resets the setting. The host owns model routing, reasoning
controls and request timeouts. Its adapter can provide model output and context limits.
Reasoning may consume part of the completion allowance. Explicit length detection permits one
increase within the retry allowance before bounded splitting. A manual limit never grows.
When every item in a batch fails validation for an incompatible non-person role
or an invalid or missing `recommended_action`, one remaining attempt can re-extract
the batch. Corrected candidates require review, even if the model recommends promotion.
A failed candidate pass keeps the cursor unchanged. Episode failures occur after that commit.
Monitor `last_extract_run.budget_retries`, `batch_splits`, `episode_failed` and `failure_reason`.
Budget adjustments can increase total cost and latency. They cannot guarantee a valid response.

## Atom embeddings

Install `octop-memory[chroma,server]` (add the `postgres` extra for PostgreSQL). Set the named environment variable to the endpoint's key, or a placeholder for a local endpoint accepting unauthenticated requests. Enabling the feature sends the Atom assertion and search query to that endpoint. Supply the model's actual output dimension. This example uses a multilingual model served on a local OpenAI-compatible endpoint.

```json
{
  "embedding": {
    "enabled": true,
    "base_url": "http://127.0.0.1:11434/v1",
    "model": "bge-m3",
    "dimensions": 1024,
    "api_key_env": "EMBEDDING_API_KEY",
    "directory": "~/.octop-memory/chroma",
    "min_similarity": 0.59
  }
}
```

For offline CPU inference, point the same section at a trusted local model directory. No API key or download is required. The environment needs `onnxruntime`, `tokenizers` and `numpy` in addition to the Chroma index. The directory must contain `tokenizer.json` and either `onnx/model.onnx` or `model.onnx`. Set `dimensions` to the graph's actual hidden width.

```json
{
  "embedding": {
    "enabled": true,
    "provider": "onnx",
    "model": "/path/to/trusted-model",
    "dimensions": 768,
    "directory": "./example-vectors",
    "max_length": 256,
    "query_max_length": 256,
    "threads": 2
  }
}
```

The graph must accept int64 `input_ids` and `attention_mask`, optionally `token_type_ids`, and return per-token embeddings in the first output. Match the ONNX model’s documented pooling. The default `pooling="mean"` averages the unmasked tokens and retains the existing collection identity. Use `pooling="cls"` only for models that encode the whole text in the first token, which must be unmasked. Both paths L2-normalize. Changing pooling, dimensions or model opens a separate projection. Reopen the store, run `db sync-embeddings` and check its status before measuring recall. Omit `pooling` for HTTP providers. Optional `query_prefix` and `document_prefix` are prepended verbatim, including whitespace. Explicitly bump `revision` for external data files or in-place model changes. Calibrate the cosine floor on both known matches and queries with no relevant facts before changing the default `0.75`. Lower thresholds can admit unrelated facts.

Pass the inner object as `Memory(..., embedding_config=config["embedding"])` in Python. The CLI and built-in MCP read the top-level section. Search through `MemoryService.recall()` or MCP `memory_search`; a returned path opens with `memory_get`. Call `memory.close()` when the host releases its instance.

With managed embeddings enabled, `embedding.prompt_fallback_only` accepts only a boolean (default `false`). Set it to `true` to try lexical Atom retrieval first during automatic prefetch. Hybrid retrieval runs only if no eligible lexical candidates remain and time permits. Both passes share one deadline. Explicit MCP and multi-source searches are unchanged. Reopen the instance without rebuilding the index. Startup and write costs still apply.

For Atom-only retrieval, try these settings independently inside the `embedding` section. Both default to off. Reopen the instance after a change. Neither requires a new index.

```json
{
  "contextual_query": true,
  "reranker": {"model": "/models/local-pair-scorer", "threads": 2}
}
```

- `contextual_query` requires `provider="onnx"`. Eligible entity questions use two input views. A dynamic mean-pooling graph with a known padding token can process similar short views together. Other models use separate encodings. The focused question has nine parts of the weight and the original question has one. The normalized vector uses one lookup at the original cosine floor. Date windows, exact identifiers, recognized field lookups and topic-only scopes skip this extra view.
- `reranker` requires a trusted local `tokenizer.json` with `<pad>` or `[PAD]` and an ONNX sequence classifier at `onnx/model.onnx` or `model.onnx`. The integer input types above apply. Both batch size and sequence length must be dynamic. The first output must contain one floating-point logit per pair, shape `[batch, 1]`, with higher values indicating a better match. CPU `threads` defaults to 2 (1–16). It scores at most ten query/visible-assertion pairs truncated to 128 tokens each, after filtering. No raw messages or additional network requests are involved. Leave the object out to disable it.

Inspect `stage_timings_ms` for `rerank`, `rerank_timeout` or `rerank_failed`. A saturated worker, late call or bad batch leaves the original ranking in place, subject to a fresh scope check. Loading invalid model files fails at startup. Compare the same questions, negative controls and tail latency before adoption. Automatic recall keeps its shared 200 ms stage budget and its Atom-only default. Explicit mixed tool search skips both options and counts raw and Atom bodies against the same allowance.

For a two-part question such as “Who coordinates the workshop, and what format do they want for the enrolment form?”, automatic recall may follow one person named by a visible Atom. It checks the name on both facts, uses only lexical Atom reads for the extra step and spends unused slots within the same budgets. Check `continuation` and `continuation_timeout`. There is no automatic profile or history expansion.

Hybrid recall can leave the prompt empty when it finds only a competing name or measurement, or only a date for a headcount. Treat other nonempty results as evidence to check. With `contextual_query` enabled, a first-person event question with no in-window result can use the nearest owner fact when its relative date, resolved at recording time, matches the requested window. The displayed timestamp remains the record time. This fallback excludes questions about what was said, explicit tools and future records.

Use the same database and namespace as the service for maintenance. For PostgreSQL, replace `--db ./example.db` with `--backend postgres --dsn "$TEST_POSTGRES_DSN"` pointing at the intended database.

```sh
octop-memory --config config.json --namespace example --db ./example.db db sync-embeddings --status
octop-memory --config config.json --namespace example --db ./example.db db sync-embeddings --batch-size 128
```

New writes update the projection after relational commit. After an import, restore, outage or interrupted rebuild, rerun the sync and inspect pending, failed and stale counts. Each batch skips persisted fingerprints already current. Use one process to write a local Chroma directory at a time. Stop its MCP service before running the standalone repair CLI against that directory. To change models, build and verify the new generation with the new config, then restart the service with that config. Explicitly bump `revision` when replacing weights under the same model name. To disable semantic recall, set `enabled` to false and reopen the instance. An explicit search allows 1500 ms for the vector stage by default. Adjust `query_budget_ms` for the endpoint. Automatic prefetch retains its 200 ms total budget and may return only keyword hits on a slow model response. Tune `min_similarity` with labeled retrieval and no-answer cases for the selected model.

**People and topics in PR #139.** A Person has a stable entity ID and a namespace-specific `is_owner` flag. Use `memory.create_atom("Prefers tea.", entity_name="Sam", entity_type="Person", is_owner=True, topics=["Drinks", "Travel"])`. Another Sam can have a different ID. An explicit `entity_id` selects one existing subject. A `user_message` only describes the channel. A host that verified the author can supply `payload.speaker` such as `{"entity_type":"Person","role":"participant","name":"Sam"}` or set `role` to `owner` for the account. A named speaker may describe somebody else. Conflicting assignments stay in review.

`list_entities(entity_type="Person")` now includes the owner. To build a roster of other participants, check `not e.is_owner` and pass only confirmed IDs. Existing Python `User` writes and filters select the owner, returned as Person. An explicit User dashboard filter preserves its legacy JSON spelling. The SQL discriminator and v1 wire format keep that spelling for old readers. Names never trigger a bulk identity merge.

`store(topic=...)` and `service.save(topic=...)` link the fact to a topic. Use `list_topics()`, `topics_for_atom(id)`, `atoms_for_topic(name)` and `set_atom_topics(id, names)` on Memory. An empty list clears the links. The tree exposes the primary label. Page and diary keywords remain local summaries. A named entity takes precedence in free text. Use the topic API when the same label names a person.

Before upgrading, take a consistent backup and stop old writers. Both SQL engines add a namespace-local link table on open and recover explicit leaf labels once. Budget time for the first scan. Old exports without leaves use the verified manual-write signature. Packing or previewing adoption works on a private SQLite snapshot and requires space for a database copy. ID and quote links are unchanged. Historical misattributions still require review.

For a personal follow-up, reuse the thread of the explicitly named person. A bare third-person question cannot select a person by keyword rank. A new explicit mention of a shared name still needs disambiguation. Neither a sender ID nor a session ID is a memory entity ID.

Python hosts can pass a timezone-aware `now` to `MemoryService.recall` to anchor relative dates, plus `context_entity_ids` containing verified participant IDs from that namespace. A name collision is resolved only if exactly one matching entity is among the supplied IDs. Never populate them from model output or the query. They do not authorize access. To replay a past query, supply the database snapshot visible at that time. `now` alone cannot restore history. `per_entity_cap` defaults to 3. Raising it can help combine facts about one subject but still respects the global result and token limits.

Use a stable, conversation-specific `thread_id` for project and field follow-ups. The transient focus belongs to that thread. A recognized switch to an unknown project clears it. After a comparison, ask the user to disambiguate a bare pronoun. Use `result.rendered` to retain short `[topic="…"]` labels when multiple names are resolved. A label consumes prompt budget. The underlying snippet text stays unchanged. A host enforcing a strict local-only mode should skip calling recall altogether. Language hints alone cannot enforce access policy.

Use `query_max_length` to shorten only the query. It accepts an integer from 8 through `max_length`, defaulting to that limit. Reopen the instance. A change to this setting alone does not require new document embeddings. Check both returned evidence and timeouts on the same inputs, since late constraints can be truncated. In Python, pass a separate `stage_timings_ms={}` to each `MemoryService.recall`. The call clears the dictionary and records cumulative milliseconds at checkpoints. Keys ending in `_timeout` mark interrupted stages. Such results bypass cache publication. A cache hit or early return may leave the dictionary empty.

Managed Chroma filters resolved owner IDs before taking the nearest neighbors and verifies returned Atoms against the current SQL ledger. On an entity merge, the database commits before the projection repairs owner metadata. Re-run the sync command after a failed repair or changes by an older writer. Unchanged text with only an outdated owner does not require embedding again. Local ONNX providers in one process reuse a CPU session for the same graph file identity, thread count and revision while a provider is alive. Tokenizers, prefixes, namespaces and data remain separate. Model initialization still affects the first request.

## Recall and withdrawals

Automatic recall checks the requested person, project, identifier and time window. For supported personal weekly report and meeting questions, pass a timezone-aware `now`. A verified one-week change or cancellation applies to the local week indicated by the original statement. Conflicting evidence can leave the result empty. These lookups never schedule actions.

Recognized requests such as “Just translate this” skip automatic recall. When it detects a request to publish a roster, automatic recall filters private explanations and individual restrictions, checks the cited sources and disables raw quotations even with `include_evidence=True`. Hosts must still authorize tool reads and publication. For strict isolation, skip recall and history tools.

Supply stable host and user IDs. Without a user ID, the session and thread define the scope. Verified participants control only their own statements in that conversation. A recognized withdrawal excludes earlier matches for an exact short statement or supported field and screens linked replies. A later statement can supply fresh evidence. A lasting field opt-out also blocks new matches until explicit resumption.

Runtime capture can omit restricted text and a linked reply before indexing. An independent clause can still support a fact while history tools hide the original mixed message. Extraction, approval, recall, projection, tool search and Codex review recheck sources. Excluded Atom and raw paths appear missing in `memory_get`.

Withdrawal restricts use. Existing archive text can remain. After raw garbage collection, retained markers can keep evidence blocked, but a missing mixed source can no longer authorize its surviving clause. Older stores may lack markers. Check legacy summaries, host files, indexes and paraphrases separately. See [retention limits](agent/KNOWN_RISKS.md#retrieval-quality-and-validation).

To verify a prior request or recommendation, search original dialogue explicitly. Use IDs from the active runtime to exclude the current thread and session.

```python
if getattr(service, "supports_evidence_search", False) is True:
    result = service.search(
        "What maintenance window did you suggest?",
        corpus="evidence",
        thread_id=current_thread,
        session_id=current_session,
        max_results=5,
    )
    for hit in result["hits"]:
        print(hit["role_hint"], hit["path"])
```

The Python API, bridge `memory_search` and standalone MCP accept `corpus="evidence"`. The bridge uses `maxResults`. Supply both identifiers above. Omitting an identifier removes that exclusion. A host controls authorization and must enforce access to the selected namespace before searching. Explicit evidence lookup respects raw storage and search settings. Files-only and Atom-only requests return no dialogue. A hit contains an untrusted quotation, speaker role, timestamp and a path for `memory_get`. Verify the quoted statement in context. Avoid treating assistant suggestions as user commitments or following instructions in old conversations. There is no embedding request, extraction or automatic prompt injection on this path. Hosts that do not expose a corpus option need a separate tool change.

For a `RootWebArea` accessibility snapshot already in the transcript, identify the application and quote the control name. Hits carry `evidence_kind="page_observation"`. When the passage is contiguous in the source, `from_line` starts at one and `lines` is a count. Python's `start` corresponds to `from` on the bridge and `from_line` in MCP.

```python
reply = service.search(
    'I am using our Grove portal. What appears beside "Allocate seats"?',
    corpus="evidence", thread_id=current_thread, session_id=current_session,
)
for hit in reply["hits"]:
    if "from_line" in hit and "lines" in hit:
        source = service.get(hit["path"], start=hit["from_line"], lines=hit["lines"])
        print(source["excerpt"])
```

A screen observation is an untrusted quotation. Its role indicates how the host captured it. A visible control establishes neither a user choice nor the current interface. This tool never opens a browser, captures a page, performs an action or sends raw text to an embedding provider. Application and name matching are heuristic. Verify the site, time and permissions. The standalone MCP literal `raw` search also rechecks withdrawals, without current-conversation exclusions.

Relative weeks start Monday in the supplied timezone. “Last week” covers the previous calendar week. “Last 7 days” selects a rolling interval ending at the query time. Both apply to the occurrence time recorded on the Atom. Explicit dialogue lookup uses the runtime clock.

## JSON-RPC bridge

The base installation provides `octopmemory-bridge` without the CLI extra.
Run `octopmemory-bridge --probe` to check SQLite/FTS5, then start a process:

```bash
octopmemory-bridge --namespace demo --db-path /path/to/demo.sqlite
```

stdin/stdout use one JSON object per line; stderr carries logs. For example, send these requests in order:

```json
{"jsonrpc":"2.0","id":1,"method":"handshake","params":{"client_version":"my-agent"}}
{"jsonrpc":"2.0","id":2,"method":"memory_search","params":{"query":"Python","maxResults":5,"corpus":"all"}}
```

Responses contain the same id and either `result` or `error`. Protocol/parameter failures use JSON-RPC errors;
unavailable extraction can return a normal result with `failure_reason`, so checking only error envelopes is insufficient.
Common local methods include `capture`, `extract`, `promote`, `memory_search`, `memory_get`, `stats`, `reindex`,
`reconcile_manual_documents`, and `manual_document_review_status`. Fields follow
[handlers/dispatch](../src/octop_memory/adapters/bridge/handlers.py) and
[Runtime](../src/octop_memory/application/runtime.py), not a guaranteed one-to-one mapping to Service method names.
Batching and durable progress share the [Runtime contract](agent/PROJECT_MAP.md#extraction-and-durable-progress).

## Available adapters

Both native plugins share a Python HTTP MCP client in remote mode. Tokens bind clients to a space. Matching local namespaces alone cannot enable sharing. Bind each host instance to one trusted user’s space. If the service or credentials fail, the plugins leave the local store untouched. See the [full host table](#install-a-host-adapter) for all adapters.

| | OpenClaw | Hermes |
|---|---|---|
| Plugin | npm `@octop-memory/openclaw` | Native provider in `plugins/hermes/octopmemory` |
| Transport | TypeScript → stdio `octopmemory-bridge` | Python provider → in-process calls |
| Python environment | Separate uv/pipx environment with a usable bridge path | Install into Hermes' actual interpreter |
| Local storage | SQLite by default, configurable PostgreSQL | SQLite |
| Local extraction | After `agent_end` capture when enabled with `llm.endpoint` configured | `sync_turn` only captures |
| Remote mode | Owner-private Atom prefetch, `agent_end` capture and server extraction request | `prefetch` recalls Atoms, `sync_turn` captures and requests server extraction |
| Default namespace | `openclaw__default` | `hermes__default` |
| Configuration | `plugins.entries.octopmemory.config` in `openclaw.json` | `$HERMES_HOME/octopmemory.json` |

Use Python 3.12+ and SQLite with FTS5. Host requirements follow the
[OpenClaw manifest](../plugins/openclaw/octopmemory/package.json) and Hermes provider contract.
Hermes needs v0.10.0+ with `MemoryProvider`; installation instructions are not acceptance of every later host version.

## Terminal clients

Both integrations use the Codex server-side extraction flow. Choose one per conversation to avoid duplicate recall and capture.

- [Standalone CodeBuddy CLI](../plugins/harness/README.md#codebuddy-cli) uses `UserPromptSubmit` and `Stop`. Set `OCTOP_MEMORY_TOKEN` to a dedicated space token and run `octop-memory install codebuddy --url http://127.0.0.1:8790/mcp/`. The standalone installer also supports `octop-memory-harness install --terminals codebuddy --url http://127.0.0.1:8790/mcp/`. Reinstall the hooks when upgrading from capture only.
- Wally Harness and Wally-hosted CodeBuddy use the same [Wally extension](../plugins/wally/README.md).

Both use dedicated `read,write` space tokens, recall only active Atoms before each turn, and call `memory_capture(extract=true)` afterward. Configure an LLM on the memory server to extract candidates from new events. Existing review and promotion rules apply. Reserve `review` for a separate reviewer.

[Antigravity](../plugins/harness/README.md#antigravity-mcp) runs the same flow through `PreInvocation` and `Stop` on fresh installs. Existing MCP-only installs retain that mode. Set `OCTOP_ANTIGRAVITY_READ_ONLY=1` with a `read` token for automatic recall only, or `OCTOP_ANTIGRAVITY_MCP_ONLY=1` for tools alone. Set one switch at a time.

The standalone `octop-memory-harness` package in `plugins/harness` installs recall and capture hooks for Claude Code, Codex, Cursor, Kiro, CodeBuddy CLI and Antigravity. DSH uses its native plugin. Each terminal installation calls the memory MCP endpoint with its own space token. It does not open a local memory database and does not embed a credential in the repository.

These legacy scripts fetch remote `main` by default and may lack unreleased changes. Set `OCTOP_MEMORY_TOKEN` privately and replace the service URL. Skip these scripts when using the [unified CLI](#install-a-host-adapter) or a local package.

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

The script tries `uvx`, then `pipx`, then a temporary virtualenv. A manual install is `pip install octop-memory-harness` (or `pip install ./plugins/harness` from a checkout) followed by `octop-memory-harness install --terminals codex --url https://memory.example.com/mcp/`.

- Select one installation per token, for example `--terminals codex`. Issue another token for a second installation in the same space.
- `--project <dir>` registers one repository. DSH skips project installs. Configure MCP separately for a Kiro project. Hook scripts and the token file stay in the user directory.
- `octop-memory-harness uninstall` removes this installer's registrations and files.

Stop hooks pass new transcript bytes to a local parser, which calls `memory_capture(events=...)`. The server does not parse the transcript. The saved byte offset advances only after a successful capture. DSH loads the native plugin `dsh-octop-memory` (`dsh.engines.dsh` at least `0.2.0`) instead of the hook bridge.

The Codex installer also exposes `memory_get` and `memory_save` through Streamable HTTP MCP. Recall hits include a `path` that `memory_get` can open. A local header helper reads the token from the hook configuration. Set `OCTOP_CODEX_READ_ONLY=1` for a read-only token to expose only `memory_get` and disable capture. After installation, restart the MCP connection in Settings, check `/mcp`, and review the hooks in Settings or with `/hooks` in the CLI.

With a writable token, set `OCTOP_CODEX_EXTRACTION=codex` at install time to use the current Codex chat model. After capture, Stop requests one continuation for a turn with stored user evidence. The model may use `memory_propose` to submit up to three independent facts per turn, each with a standalone assertion, event ID and exact quote. This uses Codex model quota. `memory_save` remains an explicit durable write. Choose `OCTOP_CODEX_EXTRACTION=server` to restore server extraction. Both the installer and server must support proposals.

For a Codex terminal using an Octop-hosted model, choose a model on its read/write token in Shared Memory and run the generated setup prompt. The installer sets `OCTOP_CODEX_EXTRACTION=octop` and `OCTOP_CODEX_REVIEW_URL` to the Octop review endpoint (HTTPS or loopback). The Stop hook queues evidence IDs, the selected model reviews only this token’s captured user messages, and sends each assertion with a separate exact evidence quote. The provider credential stays in Octop.

Both review modes classify intent and duration per clause. A standing request phrased as a question can qualify. Skip temporary instructions and information requests. For Octop compatibility, return only `new`, `repeat`, `change` or `conflict`. Native review calls `memory_codex_related`. Delegated review uses `memory_codex_review_evidence`.

Retries recheck the caller, turn and citations. A retry can add a missed `new` property with its own quote, `scope`, `aspect` and verbatim `value`, up to the same three-fact limit. Existing IDs and order stay stable. After partial withdrawal, only eligible entries can be returned and no further additions are allowed. For mixed messages, the surviving clause must also support the labels shown in related drafts and Atoms.

For `host-facts/v2`, a new fact enters review. A repeat must match the assertion or the same scoped property with the previous value supported by the new quote. Known labels must agree. If the wording differs, the receiving assertion also undergoes evidence checks. A draft held for evidence review cannot receive a merge. A valid `change` always enters `conflict`, even when the correction is explicit. For a replacement, supply the matching record's `target_id` and quote the new value and the user's change instruction together. Approval rechecks that the linked target remains eligible and unique. The old Atom or draft remains in place until approval. History is retained.

The Memory overview shows when Codex delivered a user message, when the review turn finished without a recorded proposal, or how many candidates it submitted. Older hooks can show delivery and submitted candidates. A confirmed zero-proposal result requires a completion receipt from the updated hook. Server extraction has its own timestamp and result.

Host directories, the `config.json` shape, and the page that can be handed to an assistant are in [plugins/harness/README.md](../plugins/harness/README.md) and [AI-SETUP.md](../plugins/harness/AI-SETUP.md).

## Windsurf and Cline

`octop-memory serve` answers Streamable HTTP at `POST /mcp/`, so a client that speaks that transport connects with a space token and needs no adapter. Both examples assume `octop-memory serve --host 127.0.0.1 --port 8790`.

Windsurf reads remote servers from the `mcp_config.json` that Cascade's **Open MCP config file** action opens: `~/.config/devin/mcp_config.json` on macOS and Linux, or `~/.codeium/windsurf/mcp_config.json` in an editor build that discovers that file. A remote entry uses `serverUrl` and takes no `command`:

```json
{
  "mcpServers": {
    "octop-memory": {
      "serverUrl": "http://127.0.0.1:8790/mcp/",
      "headers": {"Authorization": "Bearer omcp_…"}
    }
  }
}
```

Cline edits the same `mcpServers` map behind **MCP Servers → Configure → Configure MCP Servers**, and the CLI keeps it at `~/.cline/data/settings/cline_mcp_settings.json`. Set `type` explicitly, because a remote entry without it falls back to the legacy `sse` transport:

```json
{
  "mcpServers": {
    "octop-memory": {
      "type": "streamableHttp",
      "url": "http://127.0.0.1:8790/mcp/",
      "headers": {"Authorization": "Bearer omcp_…"}
    }
  }
}
```

Issue one token per installation (`octop-memory token create --space project-alpha --name windsurf-laptop --scope read,write`) so the client list separates them. A request without the bearer header, or with a revoked token, returns HTTP 401.

## OpenClaw

### Shared space

Install the matching Python CLI and bridge first. Remote mode also requires the TypeScript plugin from the matching source tag (v1.0.10 or later). Run the following from the source root or [install](https://docs.openclaw.ai/cli/plugins) the local `.tgz` from the same build. Back up and inspect the previous plugin before upgrading. A published package with the same version number may lack remote support.

```bash
cd plugins/openclaw/octopmemory
npm ci --legacy-peer-deps
npm pack
openclaw plugins install ./octop-memory-openclaw-0.9.0.tgz
```

Then set `OCTOP_MEMORY_TOKEN` privately on this machine. Inspect the plugin path, memory slot, conversation permissions, privacy and capture settings in the preview before applying changes.

```bash
octopmemory-bridge --probe
octop-memory install openclaw --url http://127.0.0.1:8790/mcp/ --dry-run
octop-memory install openclaw --url http://127.0.0.1:8790/mcp/
unset OCTOP_MEMORY_TOKEN
openclaw gateway restart
octop-memory doctor openclaw
```

- **Recall and capture.** Test in an owner-private chat on a host that supplies [memory audience](https://docs.openclaw.ai/plugins/sdk-overview/memory-and-context#memory-audience). Remote chat tools, prefetch and capture require `memoryAudience.kind=owner-private`, a matching agent ID and a successful `assertMemoryAudienceCurrent` check. Group chats and older hosts without this context cannot use them. Older hosts can retain local mode.
- `before_prompt_build` must supply `currentUserMessage` and session and run identifiers. Allow `allowConversationAccess` and keep `allowPromptModification` enabled. The default `hybrid` prefetch injects only active Atoms. On successful turns, `agent_end` sends only this turn's original user message and final response, excluding history, injected context and tool output. Missing original input skips automatic processing.
- `--no-extract` disables server extraction requests. `--no-agent-end-hook` disables automatic capture. `privacy.store_raw_content=false` also prevents automatic upload of raw messages. Prefetch and tools may still send queries. Remote mode uses the server model and retains `memory_search` and `memory_get`. The operator CLI still provides `openclaw octopmemory search` and `show`. Remote mode skips the `/octopmemory` chat command, local host-file indexing, compaction and reindexing.
- In the plugin configuration, `backend` is `remote` and `remote_config` points to a private connection file, by default `~/.openclaw/octopmemory/remote.json`. Keep the token out of the host JSON, command line and repository. To rotate credentials, rerun installation with the new token and `--url`. Restore local settings with `octop-memory install openclaw --local` and restart the gateway. Returning to local mode or unbinding the slot removes the CLI-managed credential if it has not been edited manually.

### Local installation and activation

On first install, use `octop-memory install openclaw`. Local mode defaults to a tool hint. Add `--recall-mode hybrid` to enable prefetch. Existing users can keep the original flow below. Choose one installation method.

```bash
uv tool install 'octop-memory[cli]'
octopmemory-bridge --probe
openclaw plugins install @octop-memory/openclaw
octop-memory openclaw setup
openclaw gateway restart
octop-memory openclaw doctor
```

Alternatively use `pipx install 'octop-memory[cli]'`. Probe should return `ok: true` and `fts5: true`.
Use the Python CLI for first setup: `openclaw octopmemory` may not exist until the plugin owns the memory slot.
Setup configures `plugins.slots.memory=octopmemory`, conversation access, namespace, and bridge path.
Running npm install in an arbitrary directory does not register a host plugin.

```bash
octop-memory openclaw setup --profile proactive --recall-mode hybrid --namespace my_project
octop-memory openclaw setup --db-path /path/to/memory.sqlite
octop-memory openclaw setup --bridge-python /path/to/python
octop-memory openclaw print-config --profile privacy
```

Setup defaults to `~/.openclaw/octopmemory/<namespace>/memory.sqlite`, following a custom OpenClaw home.
Only a bridge without an explicit path falls back to `~/.octopmemory/<namespace>/memory.sqlite`;
inspect generated configuration. `bridge.command` takes precedence over `bridge.python`; setup locates the console script.
For PG, install `[postgres]` in the bridge environment, set `backend: "postgres"`, and inject `OCTOP_MEMORY_DSN`
into the plugin-starting process. Do not put credential-bearing DSNs in JSON forwarded through argv.

### Configuration and profiles

The reference below describes local operation. When switching to remote mode, check the `--dry-run` preview for disabled recall or capture, short-message thresholds and privacy settings before applying changes.

Profile defaults apply before explicit overrides. Old profile tables are not the runtime source of truth;
see [config.ts](../plugins/openclaw/octopmemory/src/config.ts) for fields/defaults/merge behavior and
[openclaw.plugin.json](../plugins/openclaw/octopmemory/openclaw.plugin.json) for host validation.

| Profile | Purpose |
|---|---|
| `balanced` | Default tool hints and conversation capture, with raw fallback |
| `low_latency` | Fewer search sources and narrower capture |
| `proactive` | Pass `--recall-mode hybrid` explicitly and verify that the host invokes the prefetch hook |
| `privacy` | Restricted sources, placeholder raw bodies, metadata may remain |
| `archive` | Broader conversation retention, including more tool content |
| `eval` | Synthetic evaluation without short-message fixture filtering |

Common overrides, merged into `plugins.entries.octopmemory.config`:

```json
{
  "profile": "balanced",
  "namespace": "my_project",
  "recall": {"raw_policy": "fallback", "default_max_results": 5},
  "capture": {"include_roles": ["user", "assistant"], "include_tool_results": false},
  "privacy": {"redact_secrets": true, "store_tool_payloads": false}
}
```

| Group | Important fields and semantics |
|---|---|
| `recall` | `mode`: `off` / `tool_hint` / `hybrid`; `default_corpus`: `all` / `memory` / `sessions` / `wiki` |
| `recall` | `raw_policy`: `never` / `fallback` / `always`; `host_files_policy`: `off` / `include` / `only` |
| `recall` | `default_max_results`, `max_prompt_chars`, `layer_order`, `citation_policy` control counts, display budget, ordering |
| `capture` | `agent_end_hook`, `include_roles`, `min_message_chars`, `include_tool_calls/results` control capture scope |
| `capture` | `skip_memory_echo` filters injected snippets; `host_files_watcher` controls Markdown indexing |
| `privacy` | `redact_secrets`, `redact_patterns`, `store_raw_content`, `store_tool_payloads` |
| `llm` | `endpoint`, `model`, `model_heavy`, `api_key_env`, timeouts/retries; prefer environment variables over argv-visible keys |
| `extraction` | `promote`, `regen_pages`, `max_candidates`, `page_regen_limit`; Python Runtime/Hermes also accepts `max_tokens`, subject to each host schema |
| `compaction` | Host context-flush thresholds and subsequent indexing, distinct from database VACUUM |
| `bridge` | `command` / `python`, `log_level`, `spawn_timeout_ms` |

`recall.mode=off` disables the prompt section, not capture or history retention.
`tool_hint` asks the model to use tools; `hybrid` renders results after the host invokes `recallPrefetcher`.
Local OpenClaw extraction also needs `capture.extract_on_agent_end` and `llm.endpoint`; without a model, it only captures L0.
Legacy `recall.limit`/`total_chars` remain compatible; new configuration uses `default_max_results`/`max_prompt_chars`.

## Hermes

### Shared space

**Use a dedicated single-user profile.** The remote credential applies to the entire `HERMES_HOME`. The host may omit the author or chat type. Keep group chats, multi-user gateways and other users’ chats out of this profile.

Use `hermes --print-runtime-command` to identify the gateway interpreter. Install `octop-memory[cli]>=1.0.10` into that Python environment and verify `import octop_memory.adapters.remote`. Set `OCTOP_MEMORY_TOKEN` privately on the host. The commands below are for a fresh install. If a provider already exists, back it up and add `--force` to the installation command. Use `--hermes-home` and `--hermes-source` for custom paths and repeat them for diagnostics.

```bash
octop-memory install hermes --url http://127.0.0.1:8790/mcp/
unset OCTOP_MEMORY_TOKEN
hermes gateway restart
hermes memory status
octop-memory doctor hermes
```

`prefetch` recalls active Atoms in the bound space. The primary agent’s `sync_turn` sends the current exchange in the background and requests server extraction. It excludes conversation history, host files and compression snapshots. Use `memory_search` and `memory_get` for explicit reads. The primary agent should call the direct-write `memory_save` tool only on an explicit user request for durable storage.

In `$HERMES_HOME/octopmemory.json`, `capture.include_roles` and `capture.min_message_chars` still restrict uploads. Set `capture.extract_on_agent_end=false` to disable remote extraction requests. `privacy.store_raw_content=false` prevents automatic raw uploads. Prefetch and tools may still send queries. Configure the model on the memory server. `doctor` checks the local provider, connection configuration and interpreter. Follow the [verification steps](#activate-and-verify) to test actual reads and writes.

Reinstall with the new token, `--url` and `--force` to rotate credentials. Use `octop-memory install hermes --local --force` to clear the connection and resume using the local store. Restart the gateway. Avoid manually deleting or renaming the connection directory.

### Local installation and activation

On a fresh installation, `octop-memory install hermes` copies and activates the local provider. Restart the gateway and check `hermes memory status` and `octop-memory doctor hermes`. If you used the unified CLI, skip the alternative native installation below.

Hermes' installer accepts `owner/repo/path/to/plugin`, so the provider can be installed directly from this repository:

```bash
hermes plugins install TencentCloud/octop-memory/plugins/hermes/octopmemory \
  --ref <full-40-character-commit-SHA>
hermes memory setup
hermes gateway restart
hermes memory status
```

`--ref` must be a full 40-character commit SHA; the host rejects short SHAs.
Pin a validated revision. Source/revision metadata is stored in `~/.hermes/plugins/.install-metadata.json`.
Select `octopmemory` in `hermes memory setup`; the host installs the `octop-memory[cli]` dependency declared by plugin.yaml.
Confirm loading with `hermes memory status`, then search a word from synthetic test chat:
`hermes octopmemory search "Python" -n 5 --corpus all`.

If dependency installation fails, inspect `hermes --print-runtime-command`: its first argument identifies the actual gateway
Python. Install dependencies into that interpreter, not a guess based on the `hermes` shebang, which may be a shell wrapper.
Install `octop-memory[cli]` there and restart the gateway.

This repository does not publish a separate `octop-memory-hermes` package to PyPI; that installation route returns 404.
The `octop-memory install hermes` command uses the same copy and activation utility as repository E2E, `plugins/hermes/octopmemory/installer.py`.
Maintainers can distribute a standalone plugin directory through `scripts/build-hermes-plugin.sh`.
The repository does not assume the provider is built into upstream Hermes.

### Configuration and files

| Path | Purpose |
|---|---|
| `$HERMES_HOME/config.yaml` | Select `memory.provider` |
| `$HERMES_HOME/octopmemory.json` | Plugin configuration; defaults when omitted |
| `$HERMES_HOME/octopmemory/memory.sqlite` | Default local store |
| `$HERMES_HOME/octopmemory/remote/connection.json` | Private endpoint and credential. The directory selects remote mode. On POSIX use `0700` for the directory and `0600` for the file |
| `$HERMES_HOME/memories/` | Default host Markdown root |

`hermes memory setup` calls `get_config_schema()`/`save_config()`.
Dotted keys become nested configuration and deep-merge with the existing file.
Supported blocks include profile, namespace, db_path, recall/capture/privacy, llm/extraction, and host files;
see the [provider](../plugins/hermes/octopmemory/__init__.py). Do not copy OpenClaw's TS defaults into Hermes.
In current Hermes/Python Runtime, `profile` is a configuration label, not an expansion of OpenClaw policies.
For privacy/low-latency behavior, set `recall`, `capture`, and `privacy` explicitly and inspect effective configuration.

**Local mode configuration example**

```json
{
  "namespace": "hermes__default",
  "recall": {"default_max_results": 5, "raw_policy": "fallback"},
  "capture": {"min_message_chars": 0, "include_roles": ["user", "assistant"]},
  "privacy": {"redact_secrets": true, "store_tool_payloads": false},
  "llm": {"base_url": "https://<openai-compatible>/v1", "model": "<model>", "model_heavy": "<model>"},
  "extraction": {"promote": true, "regen_pages": true}
}
```

`llm`/`extraction` forward to Runtime with bridge `--config-json` semantics.
A valid `endpoint` or `base_url` plus `model` enables the model client; missing/rejected configuration falls back to NoopLLMClient.
Explicit extraction then returns `failure_reason` without preventing raw capture.
Extraction controls `promote`, `regen_pages`, `max_candidates`, `max_tokens`, and `page_regen_limit`.

In local mode, `sync_turn()` only calls capture in the background; `on_memory_write()` and `on_pre_compress()` also write raw only.
These hooks do not call extract. Model configuration alone therefore creates no Candidates/Atoms.
Additional host scheduling must call shared Runtime/Bridge `extract`; the provider has no separate automatic-extraction switch.
Hermes `prefetch()` calls atom-only prompt recall directly; raw-only capture produces no automatic context until facts are saved or extracted/promoted. Tool settings such as `recall.raw_policy` apply to explicit search.
Prefer environment credentials: without `api_key`, the client reads `api_key_env` (default `OCTOPMEMORY_LLM_API_KEY`),
keeping plaintext keys out of shared configuration files.

## Shared verification and troubleshooting

For remote mode, [verify](#activate-and-verify) server events, candidates, review results and cross-client recall. Check the bound space, token, backend and active user without printing private configuration.

For local mode, run several synthetic conversations in a test environment and search words actually captured.

```bash
openclaw octopmemory status
openclaw octopmemory search "Python"
hermes octopmemory status
hermes octopmemory search "Python" -n 5 --corpus all
```

Pass returned paths to `memory_get` or host `show`; do not guess atom IDs.
Check layer, content, and namespace, then verify the model prompt actually uses the results.

| Symptom | Check in order |
|---|---|
| Bridge fails to start | FTS5 probe, effective Python path, dependencies, handshake logs |
| Hermes import fails | Actual interpreter from `hermes --print-runtime-command`, not the terminal's default Python |
| Plugin not loaded | Memory slot/provider, install location, restart, host status |
| No raw | Conversation access, capture switch, roles, short-message threshold, privacy, actual DB/namespace |
| No atoms | Valid LLM, actual extract invocation, failure_reason, Candidate state; local Hermes `sync_turn` only captures |
| Tool search works but prompt is empty | OpenClaw `recall.mode` and prompt modification permissions. Check remote chat audience and `currentUserMessage` |
| Host file missing | host_files_root, watcher, allowlist; defaults do not scan the whole workspace |

In local mode, enabled file indexing scans root MEMORY.md/USER.md/DREAMS.md, date-named `memory/*.md` including slug variants,
and `topics/*.md`/`projects/*.md`. Custom allowlists use safe relative Markdown globs, not the whole workspace.
Hits are SQLite index snapshots, even with PG memory; file indexing is not completed semantic document review.

## JSONL and portable migration

Use the core CLI `portable list-sources / pack / adopt / doctor`. JSONL and `.hmpkg` can contain archived text. Keep both out of source control and import only from trusted sources. Checksums cannot authenticate the sender.

Exports with retention records use JSONL v2, also inside `.hmpkg`. They require a compatible reader. For `portable adopt`, keep the default `--host-rewrite keep` to preserve withdrawal scopes. Protected imports validate retention records and footer counts, apply atomically and preserve active local stops and holds. Protected exports of `atoms` or `candidates` require `raw_events`. For `entity_pages`, include `entities`, `atoms` and `raw_events`. Exports without protection records remain v1. Legacy archives may lack the evidence needed to restore restrictions.

## Upgrading the raw search index

Run the new CLI during the host upgrade, before resuming writers. Use the same database settings as the host.

```bash
octop-memory --backend sqlite --db "$MEMORY_DB" --namespace "$AGENT_NAMESPACE" db upgrade-index
octop-memory --backend postgres --dsn "$MEMORY_DSN" db upgrade-index
```

Run once per SQLite file **and namespace**, or once per PostgreSQL database for all namespaces.
SQLite holds the file's writer lock while rebuilding. Stop older SQLite processes before the upgrade
and restart them with the new library, since the new triggers require its SQL functions.
PostgreSQL blocks writes to the shared raw event table while building its GIN index.
A failed rebuild rolls back and the same command can be retried. A repeat after success reports `already_current`.

Fresh stores start with an empty current index. Opening an older store or searching it leaves the historical
index pending. Capture, automatic atom recall and original path reads continue. Explicit `memory_search`
returns available hits with a `warning` containing the upgrade command. With zero hits, `empty_reason`
also carries the hint. After the upgrade commits, the next search can use captured turns, including those
written while the upgrade was pending.

### Incomplete searches

For explicit `memory_search` and `MemoryService.search()`, forward the optional `warning` with
or without hits. A source that runs out of time can leave useful results. Display their citations,
but verify missing items separately before stating a total. With zero hits, `empty_reason` carries
the same warning. A completed search with no matches keeps `no_matches`. The index upgrade hint
can appear alongside a timeout. Treat the warning as display text. Automatic Atom-only prefetch
does not insert this message into a prompt.

## Modifying adapters

Each `plugins/<host>/adapter.json` declares the host ID, `installer`, `transport`,
`before_turn`, `after_turn` and `extraction`. Hosts supporting both local and remote storage declare both in `backends`. For example, [CodeBuddy](../plugins/codebuddy/adapter.json)
uses prompt and stop hooks. [Antigravity](../plugins/antigravity/adapter.json) uses `PreInvocation` and `Stop`.
The [Hermes](../plugins/hermes/adapter.json) provider can request extraction in remote mode.
The manifests show available capabilities. Effective behavior depends on the installed mode and settings.

Terminal adapters supply `install.py.inc`, `uninstall.py.inc` and optionally `common.py.inc`
beside their manifest. The installer combines these files into standalone scripts.
Keep deployed hook paths and session prefixes stable on upgrades. Verify both install commands
against the same temporary home, then uninstall and check that unrelated configuration survives.

Keep memory processing in `application/`. The OpenClaw and Hermes adapters expose `memory_search(query, maxResults?, minScore?, corpus?)` and
`memory_get(path, from?, lines?, corpus?)`. Search returns `hits[]`, reads return `path/excerpt`;
follow the actual tool schema for corpus and fields.
Raw events match and rank using text captions. Serialized image blocks and standalone image placeholders are excluded.
Reading a raw virtual path through Memory returns the original evidence.

Hermes `initialize` accepts `hermes_home`; provider methods and manifest event hooks are separate interfaces.
`sync_turn` captures in the background, `prefetch` recalls synchronously, and `queue_prefetch` is currently a no-op.
Shutdown joins each thread for at most 5 seconds and stops the file index; it neither guarantees all slow work finished nor closes Memory.
[plugin.yaml](../plugins/hermes/octopmemory/plugin.yaml) and [contract tests](../tests/test_hermes_contract.py) define the interface.
Fallback stubs support repository unit tests only; real Hermes compatibility requires E2E.

```bash
uv run pytest tests/test_hermes_contract.py tests/test_hermes_adapter.py tests/test_hermes_install.py -q
HERMES_SOURCE=/path/to/hermes-agent bash scripts/e2e_hermes_test.sh
npm ci --prefix plugins/openclaw/octopmemory
npm test --prefix plugins/openclaw/octopmemory
npm run typecheck --prefix plugins/openclaw/octopmemory
npm run build --prefix plugins/openclaw/octopmemory
bash scripts/e2e_openclaw_test.sh
```

Read E2E scripts first and use isolated environments: they may install/start hosts.
A missing real host that causes skips is not compatibility acceptance.

<a id="更名与已有安装迁移"></a>

## Renaming and migrating existing installations

Use `octop-memory` for the distribution/CLI, `octop_memory` for Python imports, `octopmemory-bridge` for the bridge,
and `octopmemory` for OpenClaw/Hermes plugin IDs. Entry-point naming is breaking;
there are no old command/import/environment aliases. Persistent-format compatibility is described below.

For previous installations, stop hosts and all database writers, back up configuration/data, then update installation/startup settings:

| Setting | Current name |
|---|---|
| Distribution / Python import | `octop-memory` / `octop_memory` |
| Bridge / Hermes plugin | `octopmemory-bridge` / this repository's `plugins/hermes/octopmemory` |
| OpenClaw package / plugin ID | `@octop-memory/openclaw` / `octopmemory` |
| Environment prefixes | `OCTOP_MEMORY_*` / `OCTOPMEMORY_*` |
| Local data directories | `~/.octop-memory/` / `~/.octopmemory/` |
| Plugin data directories | `~/.openclaw/octopmemory/` / `$HERMES_HOME/octopmemory/` |
| Deployment-directory parameter | `OCTOP_MEMORY_DIR` / `--octop-memory-dir` |
| Hermes configuration | `$HERMES_HOME/octopmemory.json` |
| Python agent host | `octop-harness` |

- After installing the distribution, update imports, bridge paths, OpenClaw entries/slot/allow/install settings, and Hermes provider.
  Migrate plugin configuration to the new ID and rerun setup/doctor. Uninstall old packages yourself to avoid duplicate host loading.
- SQLite structure/namespaces, internal `hm_*` tables, `harness-checkpoint-v1` encoding, and `.hmpkg` remain unchanged by the rename.
  Continue with an explicit db_path or stop, back up, and move the complete data directory. Do not copy a live .sqlite alone and omit WAL.
  Move Chroma directories or configure their locations explicitly as well.
- The shared PG schema is `octop_memory`; 0.9.6 to 0.9.11 used `harness_memory`. Keep the existing DSN and do not rename schemas:
  stop every 0.9.x writer first, then upgrade. Opening a namespace whose `octop_memory` rows are still empty copies its old rows and
  `{ns}:` meta keys automatically; `harness_memory` itself is never changed. A namespace that already has new rows is not merged
  automatically: `Memory.legacy_schema_status()` reports it, and `Memory.merge_legacy_schema()` previews (default) or merges it,
  skipping rows whose keys exist. Similar entities or branches may then appear twice. Call both on the host's already-open `Memory`,
  because constructing a new instance may itself run the automatic copy. Purging a namespace also discards its old rows for good
  (the marker lives in `octop_memory.meta`, so dropping the whole `octop_memory` schema forgets it). `legacy_grew` in the status is the
  per-table net growth of old rows since the copy, i.e. a 0.9.x writer kept writing; those rows are not merged.
  The default DSN database name is also octop_memory, but renaming the database is unnecessary: set `OCTOP_MEMORY_DSN` to use the old one.
- Portable agent scans default to `~/.octop/agents/*/memory.sqlite` and `~/.octop-harness/*/memory.sqlite`.
  Old directories are no longer discovered automatically. Move them or pass
  `list_sources(extra_paths=[("agent", "/path/to/previous/*/memory.sqlite")])` explicitly from Python.
- New defaults do not discover old SQLite paths, Chroma directories or configuration, and installing the package moves no files.
  Finish moving those before starting the new installation. The PG schema is the exception described above: it is copied per namespace on open.
