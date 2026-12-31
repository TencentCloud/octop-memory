# Changelog

English · [Chinese](CHANGELOG_CN.md)

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Community PRs and adopted issue reports are credited inline per release and collected in [ACKNOWLEDGMENTS.md](ACKNOWLEDGMENTS.md).

## [Unreleased]

### Added

- [#151](https://github.com/TencentCloud/octop-memory/pull/151) adds optional `recall.raw_policy="adaptive"` for explicit searches that rank passages, facts and page headlines within the existing result and token limits. When a passage covers only part of a question, search can look up missing terms in other messages and combine hits by event ID. Episode summaries stay in the separate diary and proactive care workflows. SQLite and PostgreSQL index overlapping windows of long events. Use `upgrade_search_index()` to backfill existing stores.

## [1.0.10] - 2026-12-30

### Added

- Discover all ten host adapters with `octop-memory adapters` and start setup with `octop-memory install <host>` (#152). CodeBuddy CLI and Wally now support automatic recall, turn capture and server-side extraction. Fresh Antigravity installs enable native hooks, while existing MCP-only registrations keep their settings.
- Hermes and OpenClaw can share an HTTP MCP space with `--url` and switch back with `--local`. Fresh installs default to local storage. Switching modes leaves existing history in place. OpenClaw still requires the matching npm plugin and bridge.
- [#148](https://github.com/TencentCloud/octop-memory/pull/148) adds read-only conflict triage with `entity dream --review-conflicts`. With managed embeddings enabled, opt in to `embedding.prompt_fallback_only` to query vectors only after a complete lexical miss within the automatic recall deadline. Explicit searches keep their existing behavior.
- Optional `embedding.contextual_query` and a local ONNX `embedding.reranker` for Atom-only search. Both reuse the existing projection and default to off (#141). Local ONNX models may also use `pooling="cls"` in a separate projection. Masked mean remains the default.
- Store independent topics across facts. People share one Person model with an account role. Upgrades retain legacy User inputs, IDs, evidence and v1 backups. Explicit participants stay out of owner diaries and ambiguous account writes enter review.
- Explicit `corpus="evidence"` search on Python, bridge and standalone MCP returns dialogue quotations with speaker roles and source paths.
- Optional local ONNX mean-pooled embeddings for the managed Chroma projection. Existing embedding providers and the disabled default are preserved.
- Optional `now`, `context_entity_ids` and `per_entity_cap` keywords on `MemoryService.recall` for local calendar boundaries, verified name disambiguation and per-owner allocation.

### Changed

- Back up the database before upgrading and upgrade all writers sharing it together. Schema v4 backfills topic links once. For participant-only lists, exclude people with `is_owner` set (#139). For capture-only Wally setups, set both `recall` and `extract` to `false` before upgrading (#152).
- Candidate v3.1 evaluates each claim in one extraction pass and links eligible short replies to their questions. Recall checks the speaker, object and effective date before selecting complementary evidence within the existing budget.
- Exports with supported retention controls use JSONL v2 to preserve restrictions on import. Other exports keep v1. Check that the importer supports v2. Protected portable packages require `host_rewrite=keep`.
- Candidate v3.0 uses a shorter prompt for evidence, meaning and duration. Optional scope, aspect, value and relation fields preserve older records. Promotion checks quotations and comparable values, with at most one model comparison per candidate. This partially addresses false conflict reports in Chinese (#109, #140, reported by @vincentyang2026).
- Codex `host-facts/v2` changes now require human approval before replacement. Similar wording alone cannot select an Atom to retire. MCP review and proposal retries exclude withdrawn sources, including citations added by a repeat.
- Authorized callers can request a single untrusted historical quote with `MemoryService.recall(include_evidence=True)`. Default prefetch stays Atom-only. SQLite and PostgreSQL retain exclusion markers for surviving sources when rejected drafts and retired facts are purged.
- Hybrid retrieval checks live scope and provenance before spending the semantic quota and favors independent evidence. Mixed tool results share a single Atom/raw allowance. A late semantic hit no longer repeats an already selected raw citation.
- Automatic recall can follow a single visible person link for two-part questions. Hybrid selection protects the first pair while adding later supporting facts, rejects selected conflicts and checks field ownership on cache hits. Compatible local query views share one inference.
- Look up separate subjects early in explicit history searches for totals and long Chinese questions. Preserve complete rankings and flag interrupted results.
- Include inconclusive alias lookups and handled client errors in promotion and extraction `llm_calls`. This corrects reporting without adding requests or changing promotion decisions.
- Match regular English `-es` variants such as `switch` and `switches` in both directions.
- Track project switches and field follow-ups within a thread. Attribute facts from multiple named owners in the prompt, including equal values. Respect explicit current-message-only wording.
- For explicit history checks, locate nearby controls in archived accessibility snapshots and return a line range when available. Literal MCP raw search also checks withdrawn sources.
- Recheck withdrawn Atom and raw sources in tool searches and older links, including assistant-only citations. Improve handling of project switches and missing fields.
- Report optional per-call stage timings and skip caching timed-out results. Allow shorter ONNX queries and break equal-distance ties within returned Chroma hits by ID.
- Filter managed vector neighbors by resolved owner before truncation. Share the local CPU graph across live providers with the same model file, revision and thread count.
- Distinguish calendar and rolling dates. Check project scope, environments and requested fields for prompt hits, look up exact identifiers early, and reduce lexical ranking work for common English and Chinese terms on both SQL backends (#85, #139).
- Combine lexical, temporal and optional semantic evidence for automatic Atom recall. Apply entity limits after duplicate suppression and budget checks. Keep exact identifiers distinct and limit background reads after timeouts.
- Filter explicit user withdrawals during extraction, prompt recall and indexing. New exact-statement cutoffs use namespace metadata without deleting raw history. Structured speaker metadata can disambiguate a quoted speaker during extraction.
- Update bilingual contribution and terminal setup guides (#96). Add an explicit release merge confirmation and split the agent guide by task (#137, #147, by @liukewia).

### Fixed

- Ask the candidate extractor to keep each fact and its search phrases in the language of the supporting statement, including batches with multiple languages. Existing memories stay unchanged (#154).
- Candidate extraction can retry a batch once when every item has an incompatible subject role or a missing or invalid recommended action. Recovered candidates require review. An unsuccessful retry leaves the extraction cursor unchanged (#153).
- Preserve valid JSON containing nested code fences and keep failed extraction batches retryable. Recheck withdrawn or restricted evidence during approval, consolidation, page regeneration and cleanup.
- Keep account writes and duplicate detection scoped to one owner. Conflicting transcript speakers, ambiguous accounts and unsafe preference changes stay in review. Personal follow-ups and contact lookups check the resolved person.
- Explicit history lookup keeps evidence from completed terms when another term times out. Search warns about incomplete results, including when there are no hits.
- Aggregate questions give distinct supporting records priority. A deployment port alone no longer answers a request for elapsed minutes. Explicit raw search identifies known speakers in `role_hint`. Try `/history` and `/open 1` in [octop-memory-eval](https://github.com/Bosheng0422/octop-memory-eval). The general recall benchmarks and trial now live there.
- Explicit search can return a passage from a long raw turn that would exceed the result budget. It prioritizes the requested speaker and checks nearby evidence for supported personal questions. Read the source by its original path. The interactive trial keeps project focus for `/search`.
- Recall checks ticket numbers and release identifiers in the displayed fact, and topical requests about the last conversation can reach older decisions. PostgreSQL can find Chinese phrases inside longer archived sentences. Tool search combines terms across archived turns, refreshes after edits, and returns readable `page/<entity_id>.md` paths for matching headlines.
- Preserve externally assigned dialogue IDs when a search hit is opened with `memory_get`.
- Roll back entity merges on journal failure, update both owner counts and refresh derived owner metadata after commit. Recheck cached ownership before returning a hit.

## [1.0.9] - 2026-12-16

### Added

- Antigravity can search memory over MCP and open matching Atoms by path. The terminal installer supports global and project registration (#112).
- Python, the CLI, and the standalone MCP server support optional semantic Atom search with OpenAI-compatible embeddings and persistent Chroma. Run `db sync-embeddings` to index existing SQLite or PostgreSQL Atoms (#112).
- The CLI accepts `--json` before or after `atom list` and `recall` (#84, #94, by @Iamgs05).
- Try the [HTTP MCP quickstart](examples/mcp_server_quickstart.py) to save, search, and read a fact (#83, #97, by @sofar-3rd). The [SQLite walkthrough](examples/decision_conflict_walkthrough.py) shows how to replace a decision and trace its evidence and edit history (#82, #98, by @mig-builds).
- Added 18 English and Chinese recall evaluation cases. Two known false recalls remain tracked in #85 (#95, by @Yusyer174).

### Fixed

- The MCP server logs SQLite usage-counter write failures and continues serving authenticated requests. Invalid or revoked tokens still receive HTTP 401 (#105, #106, reported and fixed by @Juanjuanoio).
- SQLite can snapshot the latest root messages before pruning older ancestors and completed task subgraphs. It keeps persistent and unrecognized subgraphs. Both backends recognize final replies in DeltaChannel snapshots. `read_checkpoint_messages` raises `CheckpointMessageError` on broken or cyclic ancestry or decoding errors. `CHECKPOINT_RETENTION_CAPABILITY` is now 2 (#119).
- PostgreSQL checkpoint forks use native versions to avoid collisions between message and file data. Backup, checks, and VACUUM use the saver's connection settings to locate tables (#119).

### Changed

- Candidate and Episode extraction adapt output budgets to input size and recent usage when `extraction.max_tokens` is unset or `"auto"`. Explicit caps still apply. Compatible clients support per-stage `extraction.reasoning`. The built-in client stops retrying a truncated batch if reasoning consumed all reported output tokens (#127).
- Explicitly truncated batches can retry in smaller parts with bounded retries, preserving source IDs and output caps. Failed Candidate batches leave the cursor unchanged. CLI extraction and backfill avoid partial session writes (#126).
- Hosts can coordinate checkpoint access with `Memory.checkpoint_activity`, `acheckpoint_activity`, and `checkpoint_maintenance`. Maintenance skips busy threads using PostgreSQL advisory locks or SQLite process and file locks. Async cancellation drains accepted writes and rejects late writes. `backup_postgres_checkpoints(..., thread_id=...)` can export one verified thread (#119).

## [1.0.8] - 2026-12-02

### Added

- PostgreSQL now supports the same namespace-scoped, batched cleanup as SQLite for rejected candidates, deprecated atoms, and unreferenced raw events (#69, @fancyboi999).

### Fixed

- SQLite and PostgreSQL now deduplicate capture retries by source key and return the original evidence ID, even after long sessions. Codex identifies tool results by event type and skips extraction for tool-only batches by default (#73).
- `memory_candidates` now limits results to the requested `session_id` (#74, #75, @HankGuo).
- Deprecating an atom removes its tree leaf. Garbage collection repairs stale leaves, preserves raw evidence referenced by episodes in the same namespace, and reaches old records even when newer records exceed the batch limit (#69, #70, #71, #77, thanks to @fancyboi999).
- `octop-memory serve` now suggests installing `octop-memory[server]` when server dependencies are missing (#87, #91, @sravan793).

### Changed

- Updated the English and Chinese READMEs, issue templates, contributor acknowledgments, and community feedback guidance (#78).

## [1.0.7] - 2026-11-26

### Added

- Install `octop-memory[server]` to run a standalone HTTP MCP service. Data is isolated by memory space, and each terminal can receive, rotate, and revoke its own credentials (#59, by @ArvinQi).
- The Codex terminal hook can ask the current chat model or a companion Octop service to review memory. When dashboard sync is enabled, terminals can retrieve and acknowledge published extraction settings. Each submitted fact includes a verbatim piece of evidence. Duplicate facts combine their evidence, and explicit changes can update an existing memory.
- Hosts can use `extraction.keep_rules` and `extraction.skip_rules` to specify what extraction should retain or skip.
- `memory_search` and `MemoryService.recall()` accept a minimum term coverage via `recall.min_token_coverage`. The default `0.0` disables filtering. When enabled, a query may return fewer results than requested, including none (#56, by @ArvinQi).

### Fixed

- Candidates below the coverage threshold no longer consume a project's result quota, suppress similar results, or block raw fallback. Recognized project names and aliases can match project facts, and standalone numbers such as ports count toward coverage.
- Repeated queries on the same thread respect changes to the requested result limit.

## [1.0.6] - 2026-11-25

### Added

- Distributions include `py.typed`, making type annotations for `Memory`, `MemoryService`, and other public interfaces available to type checkers.

### Fixed

- Explicit memory search indexes and ranks image captions as text. Image-only entries no longer consume result slots. Reading a raw record by path still returns the original evidence.
- Entity review matches name prefixes literally across SQLite and PostgreSQL. Boundary names such as `Hermes2` now match under collations such as `en_US.UTF-8`.
- Entities with the same name are resolved by type and an unambiguous name or alias. Ambiguous extraction candidates enter review. Recall without vectors combines facts from the entity with database-wide topic matches, including facts from other entities that explicitly name the target. Background audits can check historical assignments in batches while preserving raw evidence.

### Changed

- Legacy raw-search indexes must be rebuilt during maintenance with `octop-memory db upgrade-index`. Explicit search prompts for the upgrade when needed. Conversation history, long-term recall, and reads by path remain available.
- Recall without vectors expands common field queries such as phone numbers, attachment sizes, and log retention periods, then checks that the fact supplies a value. Extraction can add up to three synonymous search terms in the same model call. Prompts still receive the original fact.
- The integration guide now covers terminal installation for Claude Code, Codex, Cursor, Kiro, and DSH.

## [1.0.5] - 2026-11-17

### Added

- Claude Code, Codex, Cursor, Kiro, and DSH can connect to the memory MCP service with one command. Conversations can be captured and recalled the next time the tool opens. Tokens stay on the local machine.

### Changed

- Added `plugins/harness` (package `octop-memory-harness`) to install recall and capture hooks for Claude Code, Codex, Cursor, Kiro, and DSH. Credentials are supplied at runtime and written to `config.json` under the user's directory with mode `0600`. The client parses transcripts locally and sends `memory_capture(events=...)`. DSH uses its native `dsh-octop-memory` plugin. At the time of release the installer was on `develop` and had yet to reach `main` (#47, by @ArvinQi).
- PostgreSQL checkpoint pruning requires verified thread ownership. Pause execution, resume, and forks for that thread on every host before pruning. Scheduled maintenance skips shared PostgreSQL checkpoint tables. Offline maintenance can preview and prune by count, date, and recovery dependencies. Completed task subgraphs can be pruned after restoring the final reply from DeltaChannel. Persistent subgraphs and their parents are retained. Only candidate blob versions left unreferenced after deletion are reclaimed.
- SQLite checkpoint pruning supports host-provided `messages` DeltaChannels. For root graphs that depend only on message deltas, it writes a full snapshot at the retention boundary before removing older parents and writes. Checkpoint IDs and recovery state within the retained window are preserved.
- Per-thread pruning can reclaim old snapshots that accumulate on every turn of a long conversation. It keeps checkpoints needed for recovery and replay, active tasks, and subgraphs still in use.

### Fixed

- PostgreSQL can recover long-term memories written before the 1.0 rename. Migration is automatic when the current store is empty. Stores with new data are left for explicit reconciliation.

## [1.0.4] - 2026-11-10

### Fixed

- SQLite pruning preserves the snapshots, writes, and original IDs each recovery point depends on. Offline maintenance can also protect snapshots explicitly named by the caller.
- `Memory.store()` and `MemoryService.save()` accept an explicit `kind` for Fact, Preference, Decision, and Task. The caller selects the kind without an extra classifier call. The default remains Fact. Invalid kinds and direct promotion of ConflictCandidate are rejected. Raw evidence, transactions, user provenance, and background review scheduling are preserved, with no schema additions or historical reclassification.

### Changed

- Per-turn automatic recall searches atoms, including optional vector matches, and returns an empty result if none match. Explicit tool searches retain their multi-source and raw policies. OpenClaw hybrid prefetch and Hermes use the same rule. Separate caches isolate automatic injection from multi-source search without extra model calls or deleting history.
- The README links to the English and Chinese wikis. Maintainer docs use English, and the integration guide is available in both languages.

## [1.0.3] - 2026-11-04

### Fixed

- Candidate extraction batches model calls by event count (default 100) and character budget (default 20,000). Previously, a long session backlog could exceed the model context in a single request, causing truncation or timeouts (#25, #29, reported by @leidake and implemented by @TrueFurina).
- The extraction cursor persists to `{ns}_meta` under `extracted_ids/v1/<session>` and is restored after restart (#25, #29, by @TrueFurina). Incremental extraction uses `strict=True`. A failed cursor write rolls back the transaction, including candidate writes, leaving events available for retry. Non-strict persistence failures still log a warning.
- Legacy manual-document audit records without `uncertain` no longer trust previously recorded comparison progress. Read-only status marks active facts as pending, and a later pass rechecks them once within the existing batch limit. New-format records with an empty unresolved set retain their progress and avoid repeated model calls (#33, by @TrueFurina, with thanks to @adogshz for the related report in #28).
- EntityPage regeneration checks the page revision before writing. Late results cannot overwrite user edits, a fact's dirty flag, or a newer generation. A late failure cannot mark a successfully refreshed page dirty again. SQLite and PostgreSQL schema 2 add the revision column automatically. Concurrent first-time SQLite migrations use short write transactions. Existing `summary_version` semantics and unconditional page API calls remain compatible (#24, by @66cmw).
- Windows host-file scanning ignores rooted or drive-prefixed allowlist globs that would raise on matching. Portable-source tests isolate the Windows user directory (#26, by @fengyue-xve).
- The Hermes adapter forwards `llm` and `extraction` from `$HERMES_HOME/octopmemory.json` through `_bridge_config()` into `MemoryRuntimeConfig` with the bridge parser's semantics. Non-object values use defaults without blocking startup, and `stats` still omits `api_key`. Previously Hermes always used `NoopLLMClient`, silently disabling model-assisted candidate and atom extraction (#9, #15, reported by @AceJY and fixed by @fengyue-xve).
- Added the public `MemoryService.review_new_memory(max_atoms=20)` entry point. Post-save and scheduled host maintenance can now run manual-document review, while saves still return without waiting for the model. CI and release checks exercise real octop-harness middleware against SQLite and PostgreSQL (TencentCloud/Octop#2358).
- An `uncertain` comparison advances the manual-document audit cursor while keeping the status unresolved. Unverified atoms are tracked by assertion hash. Later passes with nothing left to compare still report `uncertain` until comparison against a new document revision can restore `complete` (#33, by @TrueFurina).
- Manual-document audits compute the unresolved set, `remaining`, and read-only status from currently active atoms. Deactivated, deleted, or changed assertions drop out. Deactivating an atom can clear `uncertain` without editing the document. SQLite and PostgreSQL share regression coverage (#33, by @TrueFurina).

### Changed

- The Hermes installation instructions in `docs/integrations.md` and the provider README now use `hermes plugins install TencentCloud/octop-memory/plugins/hermes/octopmemory --ref <full 40-character SHA>` to install directly from this repository, and `hermes --print-runtime-command` to find the gateway interpreter. The standalone `octop-memory-hermes` plugin package is unpublished on PyPI, where the old command returned 404. `installer.py` is an in-repository end-to-end test tool (#10, #16, reported by @AceJY and fixed by @fengyue-xve).

## [1.0.2] - 2026-10-16

### Added

- Manual USER.md and MEMORY.md documents take precedence during reconciliation. A confirmed conflict deactivates the old atom, queues the replacement for review, and preserves the source audit trail. Duplicate recall is suppressed only in matching session contexts. `MemoryService` and Bridge share reconciliation and status APIs. Hosts can register a document reader for post-save and post-promotion checks. Semantic decisions must cite the document. Uncertain results, model failures, stale documents, and unfinished batches are reported explicitly. Both database backends were verified without schema changes.

### Fixed

- Each SQLite backend reuses one connection and serializes complete SQL operations and explicit transactions. This bounds connection growth across agents and long-lived workers. Closing waits for active operations, and independent failed writes roll back before raising (TencentCloud/Octop#2060).
- PostgreSQL shares bounded pools per process and connection configuration, with at most eight business connections and four for checkpoints and maintenance. Operations return connections. Explicit transactions retain one connection, and the last reference closes the pool. Checkpoint initialization is serialized and reused, with leases released immediately on failure. This fixes 69 active agents exceeding the server connection limit (TencentCloud/Octop#2060).
- Live PostgreSQL regressions cover capacity, queue limits, idle cleanup, reconnection, initialization failures, and reference closure. CI and release tests start a dedicated PostgreSQL instance. An explicitly configured test DSN that cannot be reached fails the test.
- Structured source markers isolate runtime errors from automatic capture, extraction, and fallback recall. Removed memory-intent and troubleshooting keywords and the short-message intent exception. Agents can call `memory_save` explicitly. Provenance protects manual saves and approvals. Historical preview/apply deactivates automatic records only when all evidence carries the error marker. Legacy error text and missing or mixed provenance go to review with their status, evidence, and audit trail intact. SQLite and PostgreSQL follow the same rules.

## [1.0.1] - 2026-10-09

### Fixed

- Discarded SQLite connections close when a thread identifier is reused. Short-lived threads no longer accumulate file descriptors until an unrecoverable disk I/O error occurs (#5, TencentCloud/Octop#1339, by @vicfei).
- PostgreSQL requests `idle_session_timeout` on connection setup where supported (14+) and also closes and redials locally at that threshold without waiting for the next statement. Checkpointer pools use `min_size=0` and release idle connections after `max_idle`. Long-lived agents no longer pin one or two connections indefinitely (#7, TencentCloud/Octop#1795, by @fengyue-xve). Hourly pruning rejects an idle PostgreSQL backend before opening its pool.
- The checkpointer pool tests connection liveness on checkout and replaces connections closed by the server (#3, TencentCloud/Octop#1172, by @vicfei).
- Extraction completions default to a `max_tokens` budget of 2048, including when callers pass `None`. This prevents reasoning models from consuming the full context and exceeding the read timeout (#6, TencentCloud/Octop#1360, by @haiyu614).
- SQLite incremental vacuum reclaims more pages after deletions and during idle maintenance, so a large deletion can catch up beyond the old hourly 300-page budget. Compact statistics include SQLite database, WAL, and shm file sizes. PostgreSQL reports database size and bytes reclaimed.

### Changed

- Release checks now synchronize the version across multilingual READMEs.

## [1.0.0] - 2026-09-24

### Added

- Published the first stable 1.0.0 release to PyPI.

- Added host-coordinated online SQLite/WAL checkpoint slimming with consistent backups, concurrency-safe batched deduplication, and explicit space-reclamation results. History and shared payloads are retained. `scripts/memory-slim --online AGENT` asks a running, updated Octop host to display maintenance status and coordinate pause/resume. Older readers are incompatible.

- Added `db slim FILE` for checkpoint slimming. The default is a read-only preview. `--apply --offline` backs up the file, reuses duplicate checkpoint fields, and reclaims space while retaining history. Local source checkouts can use `scripts/memory-slim`.

- SQLite checkpoints reuse versions of repeated `skills_metadata` and `workspace_file_contents` payloads by default. The underlying DeepAgents field for workspace file content is `memory_contents`. Legacy inline snapshots remain readable. Set `OCTOP_MEMORY_CHECKPOINT_DEDUP=0` to disable new references. `db checkpoints` supports read-only preview, offline batch migration, conservative pruning, compaction, and format rollback with `--expand`. The new format requires a compatible reader before reverting to an older binary. See [Checkpoint maintenance](CONTRIBUTING.md#checkpoint-maintenance).

### Changed

- Aligned with Octop's `develop` integration workflow. Changes to `main` and `develop` go through pull requests. `sync-main-to-develop.yml` synchronizes after release, and the `/publish` skill updates the changelog and READMEs.

- Rename the project and distribution to `octop-memory`, the Python package to `octop_memory`, and host plugin IDs to `octopmemory`.
- Rename CLI entry points, environment variables, default paths, and the PostgreSQL shared schema. Existing installations require explicit migration; see [the migration guide](docs/integrations.md#renaming-and-migrating-existing-installations).
- Update host adapters, build metadata, examples, documentation, and the README banner. SQLite checkpoint and portable package formats remain unchanged.
- Raised the minimum Python version to 3.12 to match Octop. Core and Hermes package declarations, development environments, and CI were updated together. Python 3.11 support ended.

### Documentation

- The README banner uses a repository-relative path. The README maps the code and memory data flow, including automatic candidate processing, trigger-based EntityPage regeneration, and the separate Episode extraction process.
- Removed personal tool configuration, duplicate release skills, and private database diagnostics. The basic and tree examples were combined into a public API demo using a temporary database. The synthetic recall evaluation documents its metrics and coverage limits.
- Consolidated OpenClaw and Hermes installation, configuration, and troubleshooting in `docs/integrations.md`. Contribution guidance lives in CONTRIBUTING and agent rules in AGENTS. `docs/agent/` retains a concise, sanitized workflow for Harness clarifications, decisions, and handoffs.

### Fixed

- SQLite checkpoint decoders can use dedicated instances and caches for independent read-only connections during host-side history backfill. Offline pruning releases payloads one record at a time to bound memory use. Regression tests verify that SQLite and live PostgreSQL can resume approvals after reopening without repeating completed steps.

- Episode timestamps use UTC throughout. Timezone-free `occurred_at` values from the LLM are normalized before storage. SQLite and PostgreSQL normalize writes and query bounds, and SQLite converts legacy naive timestamps on read. Both dashboard Episode sort paths handle mixed historical timestamps, avoiding `TypeError: can't compare offset-naive and offset-aware datetimes` and an empty mood diary.

## [0.9.9] - 2026-09-04

### Fixed

- Long-lived PostgreSQL dashboard connections could stay `idle in transaction`, holding an `AccessShareLock` and blocking another instance's FTS `DROP INDEX` indefinitely. Outside explicit transactions and schema bootstrap, `PostgresMemoryBackend._cursor()` opens and completes a short transaction per public operation, returning the connection to `IDLE` after reads. Explicit `backend.transaction()` blocks retain multi-operation atomicity.
- Schema bootstrap commits after `SET search_path`, releasing the implicit transaction. DDL uses `lock_timeout=5s` to surface long waits. When `pg_indexes` already reports the expected FTS index, bootstrap skips extension checks and DDL.
- The dashboard now accepts user approval of `conflict` and `needs_review` candidates. Previously `promote_candidate` only accepted `pending`, and rerunning the five-check worker would return a conflict to the same state. SQLite and PostgreSQL now record the approved atom, supersede a contradictory predecessor, and recall the selected fact.

### Changed

- Fixed mypy control-flow typing in `PromotionWorker._approve_one()` by declaring the shared `entity_id` as `str | None` and narrowing it through the branches without `cast` or `type: ignore`. Exact duplicates still merge, contradictory atoms are superseded, and candidate/journal decisions record `user` as the source.
- Restored `chore: exclude node_modules from the published sdist`. Hatchling reads the root `.gitignore` when collecting the distribution. Without a `node_modules/` rule it included `plugins/openclaw/octopmemory/node_modules` (about 373 MB and 17,000 files).
- Archived the entries already shipped in `0.9.8` under `## [0.9.8]` and cleared `## [Unreleased]`.

## [0.9.8] - 2026-09-02

### Added

- **Manual atom writes**: `Memory.create_atom()` creates a canonical atom (and optionally its entity) through the same RawEvent → Candidate → AtomCard → entity-branch leaf path as promotion. `Memory.replace_atom()` creates an append-only successor without fabricating a new RawEvent/Candidate, records the before/after correction in `user_edit`, and atomically supersedes only an active predecessor (ADR-010/ADR-034). Dashboard RPCs: `create_atom`, `replace_atom`.

- **Idle DB maintenance**: `run_idle_maintenance()` runs prune → GC → `nudge_vacuum` in one fail-soft pass for host idle timers. New SQLite files open with `auto_vacuum=INCREMENTAL` so nudge can reclaim without a prior compact.
- **Legacy SQLite bootstrap**: `maybe_bootstrap_incremental()` runs one idle/startup `compact_vacuum` to enable `INCREMENTAL` on existing NONE databases (≤200MB on short idle; no size cap on quiet startup / long idle). Skips with `insufficient_disk` when free space is below file+WAL + 64MB (retryable).
- **Idle WAL truncate**: `maybe_truncate_wal()` runs `wal_checkpoint(TRUNCATE)` when `-wal` is at least 2MB, only from a confirmed idle window.

### Changed

- **Checkpoint retention (ADR-029)**: default `keep_last` is **1** (latest **sealed** parent snapshot per thread). Before deleting ancestors, `prune_checkpoints` inlines delta-omitted `messages` onto a new root parent. If replay fails, that thread's parent ancestors are skipped. `drop_subgraph_streams=True` still deletes finished `tools:*` / subgraph streams after the parent is sealed. CLI unchanged.
- **Startup slim is cheaper and visible**: orphan-raw GC selects ids only (no full-row hydrate). Hosts can skip that pass via `run_idle_maintenance(include_orphan_raw=False)`. SQLite connections set `busy_timeout=30s`.
- **Journal retention (ADR-028)**: `run_gc` expires `extract_run` / `gc_*` / `page_regen*` / `consolidate` rows older than 14 days. Decision rows (promote/reject/…) are kept. Cleanup does not write journal. Extract passes overwrite `last_extract_run` in meta instead of appending journal; `stats_counts` exposes that summary.
- **`recall_for_prompt` auto-inject is stricter about raw**: default `raw_policy=fallback` keeps raw transcript only when no atom / page / episode candidate exists (no topping up to `limit`). Raw whose `session_id` or `thread_id` intersects the current session scope (`session_id` falling back to `thread_id`) is dropped, including sibling threads in the same session. `memory_search` still passes its configured `raw_policy` through, so `always` can mix raw with atoms. The eval baseline `recall_multi_source` is unchanged.
- **Postgres test suite is no longer skipped by default**: `psycopg` was not a dev dependency, so every test in `tests/test_postgres.py` skipped silently and the Postgres backend shipped unexercised. It is now in the `dev` group, and `mypy` tolerates it missing via an override rather than a per-import `type: ignore[import-not-found]` — the latter flips to "unused ignore" under `--strict` the moment the package *is* installed. The suite still skips (rather than fails) when no server is reachable.
- **Postgres checkpointer is no longer shipped unexercised**: `langgraph-checkpoint-postgres` (and its `psycopg_pool`) was missing from the `dev` group, so `_create_postgres_checkpointer` could only reach its `ImportError` branch and return `None`. The existing test monkeypatched the builder, so it proved the caching contract while never building a real pool. The dep is now declared and a suite builds a genuine Postgres-backed `Memory`: no pool before first use, a real `PostgresSaver` after it, and a checkpoint round-tripped through the database (skipping when no server is reachable). Making the real types visible also surfaced one mismatch — a bare `ConnectionPool` yields tuple rows while `PostgresSaver` requires dict rows; `row_factory=dict_row` already made that true at runtime, and the annotation now says so. The three `mypy --strict` errors this exposed on `main` are fixed too.
- **Idle GC is quieter**: the reason a GC pass is skipped is logged at `debug` instead of `info`, so an hourly idle maintenance timer no longer chats on every skip.

### Fixed

- **Lifecycle GC no longer corrupts a Postgres session**: the SQLite-only guard duck-typed on `_conn` / `_ns`, which `PostgresMemoryBackend` also exposes, so GC ran SQLite statements (`{ns}_atoms`, `?` placeholders) against Postgres. The resulting `UndefinedTable` aborted the shared transaction and every later write failed with `InFailedSqlTransaction`, silently disabling memory capture and extract for the rest of the process. `run_gc` now refuses on backend type up front, before any statement reaches the connection, and returns empty stats (rather than raising) so an hourly maintenance timer keeps ticking.
- **`memory export` no longer poisons a PostgreSQL connection**: `_iter_active_entities` duck-typed the same way, so it ran the SQLite statement (`{ns}_thread_active_entities`) against psycopg. The `UndefinedTable` was swallowed by a bare `except`, with no rollback, leaving the connection aborted — so **every later memory write in that process failed with `InFailedSqlTransaction`**. The exporter now dispatches on backend type. `thread_active_entities` is also genuinely exported on Postgres now instead of silently dropped from the dump.
- **A dropped connection is redialled instead of staying dead**: `_reset_if_aborted` only revives a *live* connection whose transaction is poisoned. A server restart, a network blip or an idle timeout is a different failure — `closed` is 1 and `transaction_status` reports `UNKNOWN`, where `rollback()` is a no-op — and nothing reopened the connection, so memory writes failed with `OperationalError: the connection is closed` until the process restarted. `_cursor()` now reconnects first and re-applies `search_path` (a session setting, not a database one; without it every unqualified table name resolves against `public`). Three exemptions: after an explicit `close()`, inside a `transaction()` block whose earlier writes died with the old connection, and during schema bootstrap. Redial attempts are spaced by a 2s cooldown so a genuinely down server does not cost every call a connect timeout.
- **A failed statement no longer disables Postgres memory for the whole process**: psycopg refuses *every* command — reads included — on a connection left in `INERROR`, but only `transaction()` and `save_raw_batch` recovered, leaving 27 of 29 write methods and all reads unable to come back. Every data-access method now opens its cursor through a `_cursor()` chokepoint that clears an aborted transaction first. Schema bootstrap and explicit `transaction()` blocks stay exempt: they own their own rollback, and an automatic one would undo half-built DDL or hide a failure the caller must see.

  Note for PostgreSQL installs: `run_gc` still no-ops and `prune_checkpoints` still refuses (both SQLite-only, D46-C / M6), so retention has to be handled outside octop-memory for now.

## [0.9.1] - 2026-07-13

### Fixed

- **OpenClaw npm plugin**: bump package version to 0.9.1 in sync with Python package.

## [0.9.0] - 2026-07-13

### Added

- **portable adopt/doctor**: auto-resolve openclaw namespace from `~/.openclaw/openclaw.json`
  (`plugins.entries.octopmemory.config.namespace`), so migrated memory lands in the
  namespace the plugin actually opens — no more silent mismatch.
- **OpenClaw TS plugin**: new `/octopmemory` chat slash command (`status / search / show / reindex`)
  dispatched via `api.registerCommand` (same surface as memory-core's `/dreaming`).
- **OpenClaw TS plugin**: `sdk-shim.ts` extended with `ChatCommandContext`, `ChatCommandReply`,
  `RegisterChatCommandOptions` interfaces; `registerCommand?` added to `OpenClawPluginApi`
  (feature-tested at runtime for older hosts).

### Fixed

- **OpenClaw setup**: always write `hooks.allowConversationAccess: true` into the plugin entry.
  OpenClaw ≥2026.4.29 gates `agent_end` / `llm_input` / `llm_output` hooks behind this explicit
  opt-in; without it, auto-capture silently stores nothing while doctor/status look healthy.
- **OpenClaw setup**: always write `namespace` explicitly (`openclaw__default`) so the plugin
  never derives a divergent name at runtime.
- **OpenClaw doctor**: check `hooks.allowConversationAccess` and exit 1 with a clear remediation
  hint when the field is absent.
- **OpenClaw doctor**: also search npm-managed plugin path
  (`~/.openclaw/npm/projects/*/node_modules/@octop-memory/openclaw`) so `openclaw plugins install`
  layout is accepted.
- **OpenClaw TS plugin**: fix npm package name (`@octopmemory/openclaw-plugin` →
  `@octop-memory/openclaw`).
- **OpenClaw TS plugin**: remove invalid `kind: runtime-slash` from `commandAliases` entry
  (caused plugin load warning on newer hosts).

## [0.2.0] - 2026-06-18

### Added

#### L0–L4 Memory Pipeline
- **L0 Raw Events** — `RawEvent` dataclass + SQLite table with FTS5 index. Immutable, append-only source of truth for all higher layers.
- **Async writer** (`io/`) — background thread with batch commit (50 events / 200 ms), 3-retry exponential backoff, dead-letter table, WAL-mode isolation.
- **L1 Candidates** — `CandidateExtractor` (prompt v2.1, anti-dilution rules, JSON parser with referential-integrity validation). `extract_session()` glue function.
- **L1→L2 Promotion worker** — 5-check pipeline (value → evidence → entity → duplicate → conflict). Pure-rule path + optional LLM escalation hook for grey-zone disambiguation. 7-day fallback rules. `PromotionResult` telemetry.
- **L2 AtomCard** — append-only structured facts with `superseded_by` deprecation chain. FTS5 index over `assertion + verbatim_quote + search_terms`.
- **L3 Entity + Alias** — entity anchor for atoms; alias table for name normalization and co-reference resolution.
- **L3 EntityPage** — long-form markdown summary per entity; `dirty` flag + async cron regen; `headline` hot field; `## My Notes` section preserved verbatim on regen.
- **L4 Journal** — append-only audit log of every promote / merge / conflict / deprecate / gc action.

#### Recall Pipeline (M4)
- **`recall_for_prompt_v2`** — 8-stage pipeline: query parser → router → multi-source gather → rerank (5-factor BM25+importance+confidence+recency+layer\_prior) → diversify → suppress → token budget → cache.
- **Active-entity LRU stack** — per-thread co-reference resolution ("that project") via `ActiveEntity` table and `thread_state` helpers.
- **Source layers**: `atom` (primary), `page_headline`, `tree` (MemoryNode), `raw` (fallback). Router selects based on query shape; time-bounded queries exclude tree.
- **`recall_for_prompt`** — simpler M2.9 baseline (atom + raw, no rerank).

#### MemoryNode Tree ↔ Pipeline Bridge
- **Write-side**: `PromotionWorker._sync_atom_to_tree()` — on every successful promote, auto-mirrors the AtomCard as a MemoryNode leaf under an entity branch node. Nodes tagged `metadata["mirror"]="auto"` to distinguish from hand-authored entries. Best-effort (tree failure does not abort promotion).
- **Read-side**: `"tree"` added as a recall source in `gather_candidates()` and `recall_for_prompt_v2`. Layer prior = 0.70 (between atom and raw). Token budget bucket = 30% of total.

#### Host Integrations
- **OpenClaw plugin** (`plugins/openclaw/octopmemory/`) — TypeScript shell spawning the Python bridge; registers `registerMemoryCapability` (D3 path); `setup / doctor / uninstall / print-config` CLI subcommands.
- **Hermes adapter** (`plugins/hermes/octopmemory/`) — Python `MemoryProvider` adapter; `install / doctor` CLI subcommands; runtime policy config.
- **Python bridge** (`bridge/`) — JSON-RPC over stdio server; `host_files` 30-second poll watcher; path projection for cross-OS environments.

#### Migration & Lifecycle (M5)
- **Export / Import** — streaming JSONL dump with optional gzip; full namespace round-trip (raw\_events → candidates → atoms → entities → aliases → entity\_pages → journal → thread\_active\_entities).
- **Rename / Preview** — safe namespace rename with dry-run preview.
- **Backfill** — rebuild L1–L4 from L0 raw events for schema migrations.
- **GC** — `lifecycle/gc.py`: prune rejected candidates, deprecated atoms, orphan raw events. Configurable age thresholds.

#### CLI Commands
New command groups: `raw`, `candidate`, `atom`, `entity`, `journal`, `page`, `recall`, `thread`, `export`, `import`, `migrate`, `backfill`, `gc`, `openclaw`, `hermes`.

#### Dev / Testing
- `pytest-asyncio>=0.23` added to dev extras; `asyncio_mode = "auto"` configured — all 6 async checkpointer tests now pass.
- 763 tests total (13 skipped for missing PostgreSQL environment).

### Changed
- **BREAKING**: `save_conversation` is now an upsert keyed on `thread_id`. Subsequent calls for the same `thread_id` append messages rather than replacing the record. Existing databases need to be recreated.
- `ConversationRecord` and `ConversationSummary` gained a `title` field; `ConversationSummary` exposes `ended_at` and `message_count`.
- `MemoryNode.metadata` is now a free-form dict persisted as JSON (not indexed by FTS); upper layers use it to store `entity_id`, `atom_id`, `mirror` references.
- Router default sources changed from `("atom", "raw")` to `("atom", "tree", "raw")` for non-time-bounded queries.

### Fixed
- `migration/export.py` — mypy strict `[assignment]` error caused by reusing the `row` loop variable across branches of different types; renamed each branch variable to a type-specific name.
- `recall/multi_source.py` — `_gather_atoms`, `_per_token_atom_search`, `_per_token_raw_search`, `_per_token_tree_search` now have fully-typed return annotations (`list[AtomCard]`, `list[RawEvent]`, `list[MemoryNode]`).

## [0.1.1] - 2026-05-24

### Added
- `Memory` class — unified interface for memory storage and recall.
- `MemoryBackend` protocol — pluggable backend abstraction.
- `SqliteMemoryBackend` — default backend with FTS5 full-text search.
- Data types: `MemoryNode`, `ConversationRecord`, `Message`, `SearchResult`, `ConversationSummary`.
- Memory tree: hierarchical root → branch → leaf structure.
- Namespace isolation: multiple agents share one database safely.
- Backend factory: resolve `"sqlite"` / `"postgres"` / `"qdrant"` strings to implementations.

[Unreleased]: https://github.com/TencentCloud/octop-memory/compare/v1.0.8...HEAD
[0.2.0]: https://github.com/TencentCloud/octop-memory/compare/v0.1.3...v0.2.0
