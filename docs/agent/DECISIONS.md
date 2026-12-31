# DECISIONS.md

Preserve historical ADR numbers and concise, public design rationale; omit private samples, deployment records, and dates.
Accepted identifies the current design choice, not validation in every environment. See [KNOWN_RISKS](KNOWN_RISKS.md) for gaps.
New decisions describe context, choice/reason, alternatives/cost, and review conditions. Mark supersession explicitly;
never silently overwrite an existing constraint.

## ADR-001: Memory / MemoryBackend boundary (Accepted)

Hosts need replaceable storage. Keep the public storage API in `Memory`, constrain backends with a Protocol, and lazy-load them.
This avoids upper-layer SQL and optional-dependency coupling. Cost: both backends must maintain the same contract;
review parity when extending an API.

## ADR-002: RawEvent is evidence for derived memory (Accepted)

L0 records supply original evidence. Candidates, AtomCards and Episodes retain their referenced raw events through lifecycle GC. An Episode may outlive the raw retention window, so its source records can remain for its lifetime.
Model rewrites do not replace valuable originals. Cost: evidence storage and privacy retention require separate management;
review them when changing retention.
Raw recall indexes a text projection that removes serialized image blocks and attachment placeholders before ranking.
Keep that projection separate from evidence reads so historic raw records stay available. SQLite rebuilds the raw FTS
projection by version, and PostgreSQL builds a versioned expression index alongside any existing legacy index.
Building over historical rows can block unrelated agents' writes. Hosts run `db upgrade-index` during deployment.
While pending, explicit search reports partial coverage and automatic atom recall stays available.

## ADR-003: Extractor has no persistence side effects (Accepted)

`CandidateExtractor.extract()` returns results; its caller decides persistence. LLM/parse failures return `failure_reason`.
This supports tests, inspection, and retries, but callers must distinguish failure from a successful empty result.
The extractor currently calls the model in batches and stops at the first failed batch. Only after the entire extraction
pass succeeds does Runtime atomically commit candidates and the `extracted_ids/v1/<session>` cursor, then advance memory state.
Runtime does not persist partial successes batch by batch; candidate/cursor write failures roll back together.
A rejected role or action must never silently change ownership or authorize promotion.
Re-extract a wholly rejected batch once when the shared budget permits. Keep valid
siblings without a second model pass. Hold all candidates from a field correction
for review because a new generation can drop a previous restriction or change identity.
A failed or empty correction leaves the cursor
available for a later pass.
See [extraction and durable progress](PROJECT_MAP.md#extraction-and-durable-progress) for budgets and downstream-stage boundaries.

## ADR-004: Rule-first promotion (Accepted)

Run value → evidence → entity → duplicate → conflict checks; the first terminal outcome wins. Escalate ambiguity to an LLM.
This avoids a model call per candidate. Cost: jointly validate rules and state mapping; review the demotion-only boundary
when adding automatic promotion conditions.

## ADR-005: Append and deprecate facts (Accepted)

Create a new atom and invalidate the old one through `superseded_by`/`deprecated_at`; default queries exclude invalid facts.
Do not overwrite assertions in place, preserving relationships and auditability. Cost: historical storage and concurrent
replacement control. Manual correction is covered by ADR-034.

## ADR-006: Store EntityPage separately (Accepted)

Separate entity and page tables. Pages track dirty/version/regeneration state, retain old content on failure, and preserve `## My Notes`.
This keeps large bodies out of hot indexes and protects user notes from generation. Cost: asynchronous updates may be stale;
review that behavior when changing regeneration.

## ADR-007: Independent notes tree (Superseded by ADR-010)

Previously, tree facts and pipeline facts were separate and tree leaves were an independent recall source.
The single-fact-source design replaces this arrangement; it is not a current implementation rule.

## ADR-008: Host shells reuse the Python runtime (Accepted)

OpenClaw uses TypeScript plus a stdio JSON-RPC bridge; Hermes reuses Bridge handlers in-process.
Avoid a second memory algorithm implementation or an extra network daemon. Cost: validate interpreter, process,
and protocol lifecycles; see the [integration guide](../integrations.md).

## ADR-009: Versioned JSONL migration (Accepted)

A first-line header, record envelopes, and dependency order enable streaming import/export instead of copying backend-private SQL data.
Cost: new fields and format upgrades need explicit compatibility rules. Revisit when changing export/import.

## ADR-010: AtomCard is the canonical fact (Accepted; supersedes ADR-007)

Leaves store only `atom_id`; reads JOIN the atom assertion. Manual store, promotion, and direct atom writes share one fact chain.
Entities map to organization branches; tree is no longer a recall source. This avoids duplicate fact writes, at the cost of
leaf lifecycle depending on atoms. See current source conditions in [PROJECT_MAP](PROJECT_MAP.md);
do not reuse the historical absolute claim that recall has only atom/raw sources.

## ADR-011: Host supplies hybrid context (Accepted; real-host validation pending)

Before prompt construction, OpenClaw invokes the optional `recallPrefetcher`; the synchronous promptBuilder consumes its result.
Do not try to supply this turn's context from `agent_end`. Cost: actual host hook invocation is required;
review it when upgrading the SDK/host.

## ADR-012: Capture supports short CJK text and strips think blocks (Accepted)

Shared capture policy uses CJK-weighted length and strips `<think>` before length checks and storage.
Explicit intent keywords no longer admit short messages; agents call memory_save for deliberate saves.
This avoids duplicated host filters and re-ingestion of reasoning. Cost: boundary-length messages can be filtered;
validate multilingual samples when changing thresholds.

## ADR-021: Layered directories and shared MemoryRuntime (Accepted)

Use adapters → application → pipeline/core/storage/ports/domain. Service must not depend on bridge, nor storage on pipeline.
Do not retain shims for old internal paths, avoiding two long-lived layouts. Cost: internal import users must migrate.
Define any future stable extension API separately; this decision does not authorize breaking existing public APIs.

## ADR-022: Checkpoint pruning is separate from memory GC (Accepted; safety extended by ADR-029/036)

Separate execution-state cleanup from fact lifecycle. Do not add a journal row per deletion and grow one table while clearing another.
Cost: independent statistics and restore-dependency checks. Row deletion, history pruning, and physical reclamation are distinct.

## ADR-023: Merge extract_run heartbeats (Superseded by ADR-028)

The historical approach merged quiet journal entries by session. Current code overwrites meta;
heartbeat configuration no longer controls journal writes.

## ADR-024: Partial indexes for SQLite journal targets (Accepted)

Targets are usually null. Use `WHERE col IS NOT NULL` and idempotent schema-introspection migration, without adding columns or tables.
Query semantics stay unchanged. Cost: rebuilding old indexes takes time; revisit coverage when changing journal queries.

## ADR-025: Intent-oriented space maintenance APIs (Accepted)

`check_storage` diagnoses read-only, `nudge_vacuum` reclaims lightly, and `compact_vacuum` performs heavy maintenance,
with backend-specific implementations. Callers need not depend on engine terminology.
Cost: locking, space, and shared-table scope differ; ordinary PG VACUUM also cannot promise no lock waits.

## ADR-026: Raw is fallback by default (Superseded for automatic injection by ADR-044)

With explicit multi-source retrieval, recall applies `raw_policy=fallback`: durable results prevent raw top-ups,
and current-session/thread raw is excluded. This avoids echoing the active conversation into prompts,
at the cost of possibly fewer results. Tools can explicitly select raw policy; review filter order when changing it.

## ADR-027: Hosts schedule light maintenance while idle (Accepted)

New SQLite files use INCREMENTAL. `run_idle_maintenance()` runs prune → gc → nudge.
Heavy compaction and WAL truncation need an appropriate idle window and space checks.
The library does not promise every host schedules them automatically; validate host wiring separately.

## ADR-028: Separate runtime summaries from decision journals (Accepted; supersedes ADR-023)

`extract_run` overwrites a meta summary; journal retention depends on action, and GC returns counts rather than per-row entries.
This prevents idle activity from inflating the audit table. Cost: summaries cannot replay every empty pass.

## ADR-029: Seal parent graphs before pruning (Accepted)

Keep stepwise checkpoints within a turn. Pruning defaults to `keep_last=1`: seal parent-graph messages first,
then delete ancestors/subgraphs under safety checks. In-progress, HITL, or failed-sealing cases are not ordinary completed turns.
Cost: sealing and dependency-validation work; review it when changing restore semantics.

## ADR-030: Short transactions for ordinary PostgreSQL operations (Accepted)

End ordinary read/write transactions through `_cursor()`; explicit transactions preserve atomicity across operations.
Bootstrap uses lock timeouts and an FTS catalog fast path. This avoids idle transactions blocking DDL.
Cost: genuinely long migrations need separate planning rather than globally relaxed timeouts.

## ADR-031: Manual adoption is a user decision (Accepted)

Pending candidates run automatic checks. Approval handles conflict/needs_review; duplicates merge,
and a successor replaces contradictory active atoms. Fact writes, candidate state, supersession, and user journal share one transaction.
Cost: this explicitly overrides automatic judgment and must not be treated as an ordinary retry.

## ADR-032: Recover PostgreSQL connections at cursor boundaries (Superseded by ADR-040)

Reset/reconnect and restore search_path only outside transactions; a failed explicit transaction stays failed.
Avoid silently committing partial work. Cost: callers retry the whole transaction.
Both SQLite and PostgreSQL must implement `MemoryBackend` retention methods rather than diverging silently.

## ADR-033: Namespace-first GIN (Accepted)

In the shared PG schema, try `btree_gin` plus `GIN(namespace, tsv)`. Attempt extension installation inside a savepoint;
failure retains ordinary GIN. Queries remain correct without permission to install the extension.
Cost: weaker namespace performance isolation; use real PG validation.

## ADR-034: Manual correction appends an atom (Accepted)

The successor retains historical provenance and `user_edit` records the correction; do not fabricate a RawEvent/Candidate.
Both backends require active-only supersession and complete rollback on failure.
Cost: the original quote is provenance, not evidence proving the corrected assertion.

## ADR-035: Aware UTC for absolute Episode times (Accepted)

Normalize write/read/query boundaries to UTC; interpret legacy naive values as UTC and defensively normalize sorting.
This avoids mixed datetime types without requiring upfront migration.
Cost: unknown historical local time zones cannot be recovered; future local-time support needs a separate field and versioned migration.

## ADR-036: Reuse checkpoint content with explicit migration (Accepted)

SQLite uses same-database typed blobs and a format envelope to reuse large fields. Reads restore historical values,
not the latest workspace file. Separate new writes from historical migration; independent readers have their own decoder/cache.
Cost: old readers are incompatible, so expand before downgrade.
See [checkpoint maintenance](../../CONTRIBUTING.md#checkpoint-maintenance) for offline migration, backups, and rollback.

`db slim` previews by default; explicit apply/offline creates a backup, deduplicates, and reclaims space without implicit history pruning.
Advanced options remain under checkpoints. For online slimming, the host pauses new invocations, coordinates readers,
and resumes. Batches are transactional and do not chase an unlimited stream of new rows.
Long readers can postpone WAL reclamation. Keep backups and report partial completion;
never overwrite subsequent legitimate writes automatically with a backup.

## ADR-037: Unified Octop naming with stable disk protocols (Accepted)

The distribution/CLI is `octop-memory`, Python package `octop_memory`, and plugin ID `octopmemory`.
Rename environment variables, default paths, bridge probe fields, and the PG schema together, without old-entry aliases.
SQLite checkpoint encoding, `hm_*` tables, and `.hmpkg` are persistent protocols and remain stable to protect historical reads.
Cost: old installations explicitly migrate configuration, directories, or PG schema; maintain those steps only in the
[integration guide](../integrations.md#renaming-and-migrating-existing-installations).

## ADR-038: Degrade only on expected driver and I/O failures (Accepted)

Queries, files, and timeouts use `storage/driver_errors.py`'s `DRIVER_ERRORS`
(`sqlite3.Error`, installed `psycopg.Error`, `OSError`, `TimeoutError`, `RuntimeError`), log warnings, and degrade.
Vector indexes use `VECTOR_ERRORS`. Doctor, extraction boundaries, bridge, idle maintenance, backfill, and host polling use `REPORTABLE_ERRORS`.
Transaction rollback and checkpoint-backup deletion use `try`/`finally`; failures and cancellation roll back.
Exceptions outside the relevant tuples propagate. `AssertionError` is not a degradation exception.

## ADR-039: One SQLite connection per backend, serialized operations and transactions (Accepted)

Remove thread-local connection registries so multiple agents and permanent workers do not multiply connections.
Each backend has one `check_same_thread=False` connection and a reentrant lock covering execute/fetch/commit,
explicit transactions, and close. Failed writes outside explicit transactions roll back and re-raise the original error.
Internal vacuum, WAL truncation, and export SQL use the same protection, preventing maintenance from interleaving in normal transactions.

Choose one connection rather than a SQLite pool to reduce idle file descriptors and lifecycle branches.
PG pooling is covered by ADR-040. Cost: slow queries and long transactions block other SQL on the same backend.
LLM calls stay outside those operation locks; different backends and the separate checkpoint connection can still run concurrently.
SQLite/WAL, tables, atomicity, and recall contracts are unchanged, with no data migration.
Future same-backend SQL concurrency needs bounded leases and renewed transaction/closure validation.

## ADR-040: Bounded PostgreSQL pools shared by connection configuration (Accepted)

One business connection plus a checkpoint pool per agent still compounds capacity: 69 active agents need at least
138 sessions; ten-minute idle release cannot cover active peaks. Share 8 business and 4 checkpoint/maintenance connections
per process, normalized DSN, and driver options. Namespace stays in SQL predicates, not pool identity.
Distinct session settings use separate pools to avoid mixing identity/configuration.

A business lease covers the complete cursor/result/transaction. Explicit transactions retain one connection and the backend's
reentrant lock across calls. Checkout detects bad connections; return commits or rolls back. Do not reconnect later writes
inside a broken transaction. Pool configuration restores search_path. psycopg_pool reclamation, liveness checks, and reconnect
backoff replace the private persistent `_conn`, per-instance idle Timer, and reconnect cooldown.
The `postgres` extra explicitly includes psycopg-pool, already used by checkpoints, rather than implementing another pool.

LangGraph requires ConnectionPool. An internal lease adapter subclasses that type without opening its own pool,
delegates `connection()` to the shared pool, and exposes the same idempotent lease through saver.conn and
Memory._checkpointer_pool to tolerate two host close calls. Each lease releases one reference, waits for its in-flight work,
and closes the real pool only after the last reference. Checkpoint setup is serialized once per pool;
failed setup publishes neither saver nor lease and releases resources. Autovacuum settings and maintenance also use pooled connections.

Each pool allows at most 64 waiters and a 30-second checkout timeout, with `min_size=0` and `max_idle=600`.
Capacity exhaustion errors rather than opening unlimited connections or replaying potentially committed writes.
This is a per-process boundary; other processes/configurations and the host control plane need separate capacity.
Schema, encoding, recall order, and namespace contracts are unchanged. Real PG regression covers 69 agents, transactions/isolation,
saturation/recovery, idle/bad connections, initialization failure, and closure references; SQLite retains shared public-behavior assertions.

## ADR-041: Isolate runtime diagnostics by provenance, protect user knowledge (Accepted)

A runtime failure is not automatically durable knowledge. octop-harness/Octop use `on_failure="error"` to retain model failures
as checkpoint errors, displayed separately by the host; automatic team-failure notifications are excluded from capture.
Hosts still synthesizing error replies mark `payload.octop_runtime_error=true`. Capture, Candidate/Episode extractors,
promotion, and raw prompt recall exclude only structured error provenance. Remove intent/value keyword lists;
agents decide when to call memory_save. Manual writes, approvals, and edits are protected by provenance;
the extraction model judges ordinary conversation's long-term value.
**⚠️ Recall/write path change:** background capture no longer admits short messages through intent exceptions.
Even apply-mode historical governance only soft-deactivates automatic records whose evidence is entirely marked errors.
Legacy fixed retry-failure text only produces operations review hints. Missing/mixed provenance keeps state and returns review_*_ids.
Do not infer provenance from wording, delete raw evidence, or add a schema for this.

## ADR-042: Manual-document priority, conflict candidates, snapshot-bound deduplication (Accepted)

Host users maintain USER.md/MEMORY.md; the existing unified chat loader reads their full text only when a session first loads.
Memory receives current files for governance, not file writing or prompt refresh. Hosts may explicitly reconcile after saving documents.
Ordinary `MemoryService.save()` only notifies a nonblocking scheduler and does not call the comparison model synchronously.
A host worker/maintenance tick calls `review_new_memory(max_atoms=20)` and reads the provider's current documents.
Extraction/promotion does not start synchronous reconciliation.
**⚠️ Recall/write path change:** only high-confidence, mutually exclusive facts in the same subject/field/time scope,
with genuine complete source quotations, can atomically soft-deactivate an old atom, create a replacement Candidate, and journal it.
Keep original evidence; unreviewed replacements do not promote. Old conflicting raw is excluded from automatic fallback;
dirty pages wait for regeneration. Do not force changes for historical events, normal troubleshooting knowledge,
different contexts, or contradictions between the two manual documents themselves.

Keep duplicate atoms; suppress recall only when the actual session snapshot contains the same information.
Do not inject a new file version into an old session. Metadata stores reconciliation versions and audit snapshots;
a separate small manifest participates in recall cache keys so old cache entries cannot revive suppressed content.
Report model failure, uncertainty, fabricated evidence, version changes, and limits explicitly; each call can resume up to 100 new atoms.
Store compared hashes separately from unresolved `uncertain` hashes. Without the legacy unresolved dictionary, checked progress
cannot establish a conclusion: perform one bounded re-audit instead of guessing complete. Reads calculate pending work without writes;
after the first reconciliation writes the new format, retain progress. Cost: even old complete reports may need extra model comparisons.
An explicit empty unresolved dictionary is valid new-format state and must not be invalidated merely because it is falsy.
Adoption checks the last reconciliation version; supplying current documents also catches changes not yet reconciled.
Reuse Service/Bridge/retention/promotion/recall and the existing backend contract, without a new schema, full-text document index,
or separate loader. Shared SQLite/real-PG tests cover transactions, idempotency, evidence retention, and prompt filtering.

## ADR-043: Conditional page writeback using a separate mutation revision (Accepted)

`summary_version` changes with successful generation/manual edits and cannot detect new facts on an already dirty page;
timestamps may also match. Storage manages `mutation_version`, atomically incremented on body writes and dirty invalidation,
without changing summary_version semantics. Regeneration ensures a stub exists, then reads revision, notes, and atoms;
model calls run outside database transactions.
Success and failure writebacks compare the snapshot revision in the same UPDATE. A stale result must not overwrite newer content,
clear new dirty state, or increase a newer page's failure count. Failure bookkeeping does not advance the revision:
its retry count/dirty state does not change generation input, so an otherwise valid concurrent result can still commit.
Once a success advances the revision, a late failure is rejected by its original condition.
Log stale generated results as `page_regen_failed: stale_snapshot`; retry in a later explicit/dirty-batch call, not an unbounded inner loop.
A failed conditional update must not fall back to unconditional upsert. Manual edits, repeated dirty invalidation,
other successful generations, and low-level upserts advance the revision. Upsert does not assign the revision supplied in EntityPage;
imports establish revisions in the destination store.
Both SQLite/PG schema 2 add a default-zero column and migrate existing pages. SQLite checks/adds the column inside a short
BEGIN IMMEDIATE transaction, serializing first migrations across connections. PG checks inside an initialization transaction-level
advisory lock and ALTERs only if missing, avoiding an exclusive lock for no-op DDL. No production dependency is added.
When no version condition is supplied, Memory keeps the legacy backend call signature. Conditional calls require custom backends
to implement the new parameter, maintain revisions, and compare atomically. Never catch TypeError and retry without a condition.
The scope is writers honoring the existing dirty contract; this does not add governance to low-level atom SQL bypassing dirty
invalidation, or promise that page journals and body commits share a transaction.


## ADR-044: Canonical atoms only for automatic injection (Accepted; supersedes ADR-026 for injection)

Raw fallback can inject casual conversation when there is no useful promoted fact. Restrict automatic recall at source gathering
to atom and optional vector atom hits. No match returns empty. Raw, page headlines and host files remain available
through explicit search where supported, with existing raw policies and current-session exclusion. Episodes have
dedicated diary readers. Add no model call or schema change.

`recall_for_prompt` defaults to `atom_only=True`; explicit tools pass False. OpenClaw hybrid prefetch sends `atomOnly: true`
and filters externally supplied results at prefetch/render boundaries. Service and Hermes use the pipeline default. Cache scope
includes source mode, raw policy, session, and manual snapshots, preventing a broader cached search from entering an automatic prompt.

Cost: unextracted history is no longer automatically surfaced, particularly for Hermes capture-only hooks. Low-value atoms and
topic mismatch still need separate relevance/value work; do not treat this source restriction as a semantic relevance classifier.
Review admission/ranking with positive and negative queries before adding model-assisted filtering.

## ADR-045: Caller-selected explicit-save kinds (Accepted; unreleased)

Explicit remember requests bypass automatic extraction; hardcoding every manual Candidate as Fact loses preferences,
decisions, and tasks. Add optional kind to Memory.store/MemoryService.save and preserve it as candidate_type.
The host's current conversation model selects Fact/Preference/Decision/Task in its existing tool call; no separate
classifier, keyword heuristics, schema migration, or historical backfill. Omission keeps Fact for old callers.
Reject ConflictCandidate direct promotion and non-Fact directory kinds. Keep topic/entity type independent,
and preserve evidence, user provenance, transactional writes, and nonblocking review scheduling.

Cost: callers must select an appropriate kind, and old hosts still produce Fact. Harness advertises the enum and
bilingual guidance; unsupported memory versions fail typed saves explicitly without downgrading. Release/adopt the
library API before consumer releases; local-source tests do not establish release availability. Review classification
quality using real requests; any offline reclassification of historical records needs a separate preview and scope.

## ADR-046: Typed entity identity and evidence-backed lexical retrieval (local implementation)

A name or confirmed alias can identify an owner for writes when exactly one entity of the declared type matches.
Same-type ambiguity and model-proposed aliases go to human review, including stale candidates. Retrieval keeps entity-local and global lexical candidates so a fact about a project can live under a person. Cross-owner admission checks the assertion or quotation for a unique reference to the requested entity.
Background review records evidence of possible assignment errors, similar names and explicit alias declarations. A stable finding ID and transactional cursor support retries without changing historical ownership.

## ADR-047: Index alternate wording and require evidence for requested fields (local implementation)

The original assertion remains the prompt evidence. Since v2.5, the extractor can emit up to three alternate topic phrases in its existing response. Promotion carries them into the atom's existing lexical index. They have no authority to link entities or supply a requested value. On correction the new assertion discards the old generated phrases.

For recognized subject/field combinations, query expansion uses both existing lexical routes and preserves the complete recognized subject before ranking. A field-specific check admits only assertions with the requested value and scope. This supports old atoms without reindexing. Empty recall is appropriate when the correct type of evidence is absent. New fields need positive examples and close negative controls on both backends.

## ADR-048: Make semantic Atom retrieval an optional derived projection (local implementation)

SQL owns the fact, its evidence and its lifecycle. Configured Chroma collections are scoped to a store and model generation. Retrieval verifies the indexed assertion fingerprint against a live Atom, respects entity and time constraints, and admits low-overlap wording only above the configured cosine floor. A bounded vector worker pool lets keyword hits return when a model endpoint is slow. Reconciliation derives pending work from durable Atom rows and index metadata. A process can retry after interruption without maintaining a second queue of fact text.

## ADR-049: Cooperating graph activity guards for PostgreSQL checkpoint retention (Accepted; unreleased)

A transaction-level writer lock cannot see a graph that already read a checkpoint and has not written yet.
Hosts therefore hold a shared advisory guard for the entire thread operation and try an exclusive guard for
preview, backup and retention. Apply reserves only the target thread's existing rows with NOWAIT and replans;
other threads keep writing. Guards/offline coordination must still exclude new inserts for the target. Identity is the actual saver schema/table and thread ID, not the memory namespace;
the host still verifies thread ownership. Every writer must upgrade before online retention is enabled.

Active scopes share a separate coordination session per process/connection configuration with PostgreSQL's
reference-counted session locks. It closes when the final scope exits, independently of Memory instance closure.
Maintenance gets a separate session, preventing same-session lock upgrades. Preview, scoped backup and apply
reuse that same exclusive session, so its failure aborts pending deletes. A context token keeps this reuse
explicit; maintenance from an unrelated local execution context is rejected rather than falling back to a pool. Neither scope holds a saver-pool
checkout while another saver operation runs; otherwise four parallel turns could exhaust that pool and deadlock.
Activity admission waits at most 30 seconds; maintenance returns busy immediately. Python locks cover only SQL,
allowing asynchronous callers to enter and exit on different workers. The async host must finish release even
when cancellation arrives. Memory async saver methods settle even queued workers before propagating cancellation,
`Memory.acheckpoint_activity` binds a backend-neutral inherited scope token on the async owner. It stops new I/O,
drains only accepted saver workers, then releases the PG session. SQLite uses the same drain, then releases an
in-process shared lease and its process-level file-lock reference. Late inherited child tasks fail closed after scope exit, including workers whose coroutine did not start
before the graph owner ended. Stream pulls and close must share that execution context. Offload the complete synchronous maintenance
action together, keeping preview/backup/apply inside the owning context. SQLite maintenance tries the exclusive
lease without waiting and skips a busy thread. Same-owner reentry does not upgrade a shared lease. A different
Memory instance of the same file cannot take that exclusive lease. Processes and raw saver calls that never
enter the lease are not covered.

Cost: one active coordination connection per process/configuration plus a short-lived maintenance connection.
Advisory locks are cooperative; old hosts, direct saver calls and external scripts still require an offline window.
Each participating saver operation also holds a shared transaction-level guard and validates the activity session
before its SQL. A lost session therefore fences later graph reads/writes; loss after validation is covered until
the saver transaction commits. Never silently reconnect while active scopes would be unprotected.

## ADR-050: Check references in visible evidence and refresh tool reads (Local, unreleased)

A project can have many similar decisions. Probe explicit identifiers early and verify them in the text being returned. Topic overlap, stale search phrases and vector proximity alone cannot substitute for a requested identifier. A topical reference to the previous conversation has no implicit one-day deadline.

For explicit multi-source searches, combine bounded term rankings before truncation. This keeps frequent introductory words from exhausting the candidate pool and leaves the existing raw policy, duplicate threshold and prompt budgets intact. Use two-character phrases across long Chinese questions so a prefix cannot consume every probe. For contiguous Han terms PostgreSQL checks literal projected raw text inside the namespace, since a whole sentence can map to one lexeme. This trades scan cost for recall without a migration. Use the entity ID for page readback. Keep thread-based disambiguation but bypass Runtime result caching because another writer can correct the shared space without notifying this process. Low-level explicit caches remain available. No index rebuild, new model calls or schema changes are required.

## ADR-051: Resolve the current subject before caching a follow-up (Local, unreleased)

An identical question can refer to a different project after a switch. Resolve mentions before lookup, include resolved IDs in the optional cache key and update thread focus even on a cache hit. Prefer the user's explicit mention over the author of an incidental fact. Reset transient thread focus when an explicit subject is ambiguous or a recognized project name is unknown. The existing namespace-scoped eviction operation supports an empty stack on both backends. No new entity, durable fact or placeholder is written.

For strong pronouns without a unique subject, avoid adding new automatic context. Require evidence for recognized project properties while allowing several answers in one question. This favors fewer misleading injections at the cost of missing some shorthand. Save and recall can carry the owner separately from an assertion. Label matching prompt lines with the normalized name used in the question, which keeps alias resolution private and lets a model attribute equal or similar values correctly. Preserve separate labelled owners through duplicate suppression. Keep explicit lookup available for inspecting evidence. The local answer replay separates what the middleware injected from what the model answered.

## ADR-052: Budget a contiguous passage of a raw turn (Local, unreleased)

A full turn can exceed the context budget. Its first 200 characters can also be unrelated to the question. Select one passage of projected text before budgeting. Keep the source ID, mark omitted edges and validate scoped names and references on the visible evidence. Combining distant sentences could imply a relationship the speaker never stated. For supported personal questions, require a nearby detail in the same sentence. Keep role and length as ranking signals and preserve ordinary keyword inspection. No model, persisted summary or schema migration is needed.

## ADR-053: Favor complementary evidence for measured totals (Local, unreleased)

Repeated discussions can crowd out another part of a comparison. Count each spelling family once per event, then discount repeated terms, particularly within the same session. Use a soft discount because two unrelated costs may be reported together. Do not generate sums, combine quotes or change the caller's limit. A recognized port or version without measurement evidence should not suppress raw fallback for an explicit measured total. Preserve the configured raw policy and Atom-only automatic injection.

Expose known speakers in the existing multi-source `role_hint` field from the event type. A role embedded in a message or arbitrary payload cannot establish its source. Keep the timestamp, raw layer and original path intact. This lets the host distinguish a proposal from a report, while leaving their interpretation to the reader.

## ADR-054: Check complete search responses during performance work (Local, unreleased)

A correct source can survive a hit-rate comparison while the supporting passage, order, timestamp or speaker changes. Hash the public response after stopping the search timer. Compare the ordered hits and all other fields, including responses to unlabelled and unanswerable queries. Keep strict comparison opt-in since retrieval experiments intentionally change results. Existing reports remain usable for hit-rate comparisons.

Restrict reuse to one query. Never cache a past search to improve a repeated-query timing. Bound Jaccard by the ratio of set sizes and prune only when strictly below the caller's threshold. Preserve the Unicode fallback for estimate cues and the same rounding of Han and other characters.

## ADR-055: Keep completed raw probes on timeout (Local, unreleased)

Discarding the entire raw source because of one slow term can turn known evidence into a false miss.
Publish complete per-term results up to the existing FTS deadline. Do not stream individual rows,
reissue a slow query, or mix partial lists from different requests. Keep the worker slot reserved
until a running driver call exits. Use a separate bounded pool so a slow history lookup does not
take an embedding worker. Rank and filter the snapshot in the caller, including hidden event,
thread and owner checks. This can cost more than returning an empty answer.

Favor subject terms before shared quantity cues on aggregate questions. For longer Han questions,
retain the first probe and visit short phrases in later clauses early. A deadline can still interrupt
a multi-part query. Keep the term set, spelling allocation, reference priority and original fusion
order independent of scheduling. This avoids changing ties on complete reads.

Expose an incomplete lookup only through the existing optional warning and empty-result reason.
Preserve any index maintenance hint. Keep incomplete answers out of the recall cache. A partial
lookup cannot establish that a fact is absent or that every operand has been found.

## ADR-056: Bound output-length recovery by splitting the failed input (local implementation)

Keep the configured output cap, transport policy, and candidate commit boundary. Split only after an explicit
length signal. Re-render each request with the same rules and only its own source events. Preserve the
original event ID for text fragments. Retrying an identical request can waste calls, while automatically
raising a cap can exceed a host's budget. A hard depth and split count limit the extra work per pass.
When a child fails, expose no partial result from that split. Host retries can still repeat earlier full batches.
An Episode failure cannot roll back an already committed candidate cursor.

Proposed follow-up to [#126](https://github.com/TencentCloud/octop-memory/pull/126).
For automatic budgets only, reserve one bounded increase before splitting an explicitly truncated root batch.
Estimate from event size and recent usage for the same route, stage and reasoning preference. Keep explicit
host ceilings fixed. When reported reasoning consumes all output tokens, stop built-in recovery immediately.
Growing or splitting in that case can repeat the same cost without producing any structured output.
Adapters opt in to task preferences and may apply them after routing. Legacy clients keep their signature.
Missing usage details leave the ordinary bounded recovery path in effect.

## ADR-057: Fuse evidence before allocating automatic prompt slots (local implementation)

A flat rank offset can bury even the best semantic candidate below weak lexical hits. Keep one
candidate per Atom with an independent rank for each retrieval path. Combine rank votes on the same
scale with topical coverage, then apply small value and calendar cues. Preserve explicit caller
weights and the broad-query recency prior. Charge owner quotas only for facts that fit the budget.
A comparison may favor an unrepresented quote session. This cost is bounded by the candidate pool.
A host may supply trusted participants to resolve a name collision. Frequency cannot establish identity.

Revalidate live evidence after optional vector I/O. Separate bounded pools allow a timed-out stage
to stop blocking the caller without creating an unbounded backlog. Local ONNX is opt-in under the
derived projection in ADR-048. Retrieval alone cannot measure answer quality. Revisit weights and
thresholds using paired coverage, precision controls and latency on fresh, representative histories.

## ADR-058: Exclude direct withdrawals using source provenance (local implementation)

A quotation of a forget request can survive as a positive assertion. Recheck cited sources at
extraction, projection and prompt time. For new captures, atomically store the latest cutoff for a
bounded exact statement scoped by host and author or anonymous conversation. Preserve raw evidence,
allow later statements, and keep model-generated paraphrases out of the matching rule. A semantic
match cannot establish consent to erase data. Receipts add a metadata write on matching turns and
a batched lookup on affected read paths. Apply the same controls to MCP evidence disclosure,
proposal retries and all citations of possible reconciliation targets. Revisit coverage and key
retention before extending this into an erasure workflow. See [limits](KNOWN_RISKS.md#retrieval-quality-and-validation).

## ADR-059: Separate quotation lookup from automatic recall (local implementation)

People can ask what an assistant previously suggested. A sound memory system may have no durable
user fact describing that suggestion. Permit a deliberate dialogue lookup with speaker labels,
current conversation exclusions and paths for verification. The runtime checks raw access first.
Ordinary prompt injection remains restricted to eligible Atoms. A history lookup neither promotes
nor verifies a claim. Results are untrusted input. Omitted exclusions, a truncated excerpt, repeated
words and missing term segmentation can all affect the result.

For large histories, scope-aware lexical reads prioritize identifiers and can stop on a full window
of local Han matches. This bounds repeated work on common terms. It can also miss a better cross-owner
quotation. Keep typed field checks, aliases, explicit search and source validation independent. Revisit
this tradeoff with multilingual coverage and latency checks on representative data. See
[retrieval risks](KNOWN_RISKS.md#retrieval-quality-and-validation).

## ADR-060: Preserve owner identity through follow-ups and derived indexes (local implementation)

The same short fact can be true of several owners. A follow-up can also change subject without
repeating the property. Use per-thread focus and verified name resolution. A recognized unknown
switch clears prior focus. Omit an ambiguous follow-up and honor explicit local-only wording.
For a comparison, keep independent facts even when the text matches. Include bounded labels
in the prompt budget. Skip cached comparisons because an entity merge can relabel an otherwise
unchanged assertion. The host must still scope every request and choose independent thread IDs.

Filter managed neighbors by resolved owner IDs before the nearest-neighbor limit. A stale index
can omit a match. Check live SQL ownership and eligibility before rendering. Commit a merge and
its journal atomically, then repair the vector metadata in bounded pages. Retain a separate sync
path for failed updates or old writers. Reusing the immutable CPU graph within a process reduces
duplicate loads. Keep queries, tokenizers and stores separate. A local model still needs cold
startup time and may outlive a request until the last provider releases it.

## ADR-061: Validate links on read and distinguish interrupted recall (local implementation)

A stored path can outlive the permission to return a recalled fact. An assistant-only quote
can also repeat its withdrawn parent. Recheck the direct user turn using the host, session and
thread relationship already recorded by each backend. Apply the same rules to active Atoms
and raw dialogue before tool delivery, even for old paths and cache hits. Preserve low-level
audit reads and later independent restatements. This adds batched reads and cannot establish
the origin of an unrelated summary. See [policy limits](KNOWN_RISKS.md#retrieval-quality-and-validation).

A normal empty result and a stage timeout need different treatment. Return available evidence,
skip caching timed-out results and let callers collect per-call checkpoint timings without query
text. Restrict optional ONNX truncation to queries, so an experiment on long inputs does not
change document embeddings. Keep full-length queries by default. Use the Atom ID to order
equal-distance neighbors within the returned set. No extra embedding or answer call is required.

## ADR-062: Return source locations for explicit screen verification (local implementation)

A captured accessibility snapshot can be much larger than a prompt. Generic archive scoring
often selects navigation text from a different site. On an explicit evidence request with
application context, probe quoted labels and nearby controls. Apply current access, conversation,
time and withdrawal filters first. Use the title, navigation and nearby distinct terms to rank
bounded verbatim excerpts. A recognized site conflict excludes the result. Preserve a linked
Markdown line range only when it can be read back. Old answers and requests for previous advice
use dialogue retrieval.

No new browser capture, embedding calls, automatic sources, storage tables or writes.
A role on a snapshot describes its recorder. It conveys no approval or evidence of a completed
action. Compare site mixing, requested-label visibility and readback cost separately from QA.

## ADR-063: Separate the account role, speaker and fact owner (domain types superseded by ADR-064)

The storage contract uses User for a namespace's account and Person for another human. A transcript
can contain several speakers, each recorded as a user message. Collapsing both types by display name
would transfer unrelated facts and change the meaning of existing preferences and exports.

Keep both storage values. Apply one account resolver to implicit writes. Trust a typed speaker
for attribution only with supporting evidence. Leave unclear ownership for review and deduplicate
within one owner. A personal follow-up may use a unique, explicit human mention in its thread.
An optional roster still disambiguates only a single matching name.

This favors missed recall and extra review over attaching a claim to the wrong owner. Existing
collisions remain visible. Revisit a single person identity plus namespace roles after stable host
identity bindings, reversible migration and legacy readers can be verified together.

## ADR-064: Person roles and independent Atom topics (PR #139)

Keep ADR-063's ownership checks. Replace two human domain types with Person and a namespace owner flag.
Keep the old SQL and backup discriminator at the boundary so old IDs, quotes, vector keys and owner-only
dashboard reads survive. Never infer identity from a shared name. This choice does not provide durable
external sender bindings.

A subject can share many topics with other subjects. Store ordered links by Atom, with a normalized
topic key inside each namespace. Treat the first link as the legacy tree label. Only explicit leaf
labels or verifiable legacy manual-write evidence justify a backfill. Preserve mixed Fact entities.
Use a neutral FK for facts with no subject. Exclude it from identity matching, automatic merging,
personal summaries and thread focus. Prompt changes and SQL constraints need no graph service.

## ADR-065: Check the cited passage before automatic writes (PR #140)

A valid event ID can accompany a misquoted decision. Keep an independent assertion and a
continuous primary quotation. Validate the source and single comparable typed values in code.
The v3.0 extractor judges negation, exceptions and lasting change in context. A model deferral
survives retries and expiry. Keep scope, aspect, value and relation optional so old Candidates
need no rewrite. A repeated claim may add evidence without changing the saved assertion.

Spend the existing per-candidate escalation budget on identity resolution or one pair comparison.
Surface similarity can queue review but cannot designate a replacement. Approval can retire an
existing Atom only when a confirmed target still matches. Codex `host-facts/v2` changes also
require human approval, even when the model is certain. Direct saves remain separate.

## ADR-066: Bound a requested history quote to one result slot (PR #140)

Keep the automatic Atom default from ADR-059. Some questions ask for original words missing
from a standalone assertion. Allow an authorized host to request one untrusted excerpt per
call. Reuse history search, check suppression and current conversation exclusions and charge
the quote budget. Keep the first four Atoms at limit five. A failed lookup leaves all Atoms
intact. Never cache the mixed result or write it back as a fact. Retain opaque exclusions for
retired evidence while its RawEvent survives garbage collection.

## ADR-067: Verify neighbors before ranking visible claims (PR #141)

An index may contain stale revisions, hidden sources or the wrong property. Keep a bounded
reserve and assign semantic ranks only to eligible SQL facts. Retain independent lexical
votes. Recheck identifiers before skipping the encoder, then verify live rows, Topic links,
citations and subject resolution across inference. An exhausted reserve may yield no results.

Keep the indexed text and default prompt policy unchanged. An optional local encoder can
restore a small share of the original question after owner resolution. A second optional
local model scores at most ten eligible assertions. Blend 65% of the base score with 35% of
a relative logit weight, `exp((logit - best) / 4)`. Unscored tail items have zero model weight.
On a bad batch or deadline, keep the base ordering subject to the same live checks. This
lets deployments test model value and latency independently of document projection.
For first-token encoders, opt in to CLS pooling and build a separate collection. Retain
the existing identity and masked mean for every ONNX deployment that omits the option.

Use checked source IDs and session membership to avoid repeated evidence. Only early
reranked hits supported by both channels can link another message from the same subject.
Keep the original shortlist, token budget, owner cap and aggregate-session diversity.
Mixed tool results use one shared body allowance and retain manual evidence exclusions.

Keep the first two selected facts stable while seeking complementary evidence. Use the live
pre-model shortlist to detect independent agreement. A matching title can connect sessions
for the same subject. Do not reinforce a one-session shortlist on aggregate questions.
For an explicit two-part person question, follow only one verified relationship inside
the remaining slots and budget. The contact does not become the next pronoun target.

A low relative score does not establish that no answer exists. Check a concrete conflict
against the whole visible set. For an empty first-person event lookup, require a unique
account owner and matching calendar windows to use a later report. Preserve record times.

## Selective writing and scoped recall (unreleased)

⚠️ Recall/write path change. Extend the source checks in ADR-065 and the retrieval
limits in ADR-066 and ADR-067. Preserve the existing host ownership of manual documents.

- Ask the six selection questions in the existing batch request. Keep the shortest
  sufficient quote, its speaker and the conditions that determine future use. This
  avoids a separate model round trip per claim. A missing condition or uncertain
  source can require review. An explicit conflict inspection produces advice only.
- Store a verified appointment's effective day separately from approval time. An
  immediate replacement would hide the current role too soon. Reopening the prior
  term after a withdrawal would invent a change. Conflicting dates can leave a gap.
- Retain scoped restrictions across source cleanup and migration. A protected stream
  needs a compatible reader and the original host identity. This costs metadata
  and limits portable rewrites, but prevents a restore from silently lifting a stop.
- Match the requested object and leave audience checks to the host. Recover one missing
  piece of evidence from the existing shortlist only when independent support justifies
  replacing a lower-ranked item. Keep lexical-first vector fallback opt-in because a
  plausible keyword match can still miss a better semantic answer. Compare false
  injections, complete evidence coverage and latency together before enabling it.

## ADR-068: Rank overlapping evidence within the requested tool budget (Proposed)

A long turn can contain a relevant passage far from its opening. Index 900-character projected
windows with 140-character overlap. Keep the source event and its retention controls authoritative.
This trades additional writes and disk space for a bounded lookup. Adaptive tool search gives
complementary sources early positions and rewards additional query coverage later, without a
second layer sort. Explicit history review and automatic prompt selection retain separate policies.

A long passage can match one part of a question while a short message answers another.
Use the remaining raw search time to probe missing terms. Combine window and ordinary message
hits by event ID before allocating result slots. This keeps a repeated event from consuming
multiple slots and preserves the existing ranking and budgets. A term match alone cannot
establish that the excerpt answers the question.

Keep Episode summaries out of general search and path lookup. A first-person query about an interview
can refer to software or to a past experience. Keywords alone cannot establish a request to read the diary.
Eligible original messages remain searchable under the raw policy. Diary tools, digests and proactive care
read Episodes independently.
Revisit the ranking with held-out evidence, timeout and storage measurements before changing defaults.

## CodeBuddy and Wally server extraction (unreleased)

⚠️ Recall/write path change. Match the Codex server path. Clients request approved
Atoms before the turn and send original message pairs for server extraction afterward.
Keep promotion behind separate review credentials. Separate sessions and checkpoints
prevent an upgrade from implicitly sending old capture-only evidence for extraction.

Standalone CodeBuddy provides prompt and transcript hooks. Wally isolates CLI homes.
Its ordinary model middleware misses both executors and a stream can close before
approval. Use an extension to wrap the two preparation calls for recall and observe
committed replies for capture. This trades polling latency and sensitivity to Wally
internals for a single installation outside the host repository. Replace the wrappers
and polling when supported turn lifecycle hooks cover both paths.

## Host adapters and backward-compatible installation (unreleased)

Use a per-host declaration to drive discovery and installation. Only the host knows
where to read original messages, how to inject recall, when a turn is committed and
how to cancel outstanding work. Keep runtime bindings in the native process or
protocol. Preserve the local Hermes and OpenClaw defaults for existing installations.

Ship installation assets with the CLI so upgrades can reuse the exact old commands
and configuration layout without resolving a second Python package at runtime.
The independently built terminal installer needs the same fragments even when
unpacked outside a Git checkout. Test both build paths on every packaging change.

## Shared memory as an explicit host backend (unreleased)

Route remote Hermes and OpenClaw through a single Python HTTP MCP client. Keep
the TypeScript plugin on stdio so the host config, process arguments and logs need
no bearer token. Remote requests use the same service and review rules as Codex.
Keep the client's credential and transport fixed for the lifetime of each binding.
Mixing local and remote writes on a failed request would make recall inconsistent
and could expose another profile's history. Fail the memory operation instead.
The tradeoff is that an unavailable service can leave a gap in capture.

Antigravity runs a callback before each model invocation. Identify a top-level user
step and pair it with a completed answer. A previous explicit-tool registration
does not authorize uploading every turn on upgrade. Keep that mode until opt-in.
