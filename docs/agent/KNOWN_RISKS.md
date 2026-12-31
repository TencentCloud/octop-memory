# KNOWN_RISKS.md

Keep risks that still affect maintenance: triggers, effects, mitigations, and validation.
Remove obsolete descriptions after a fix, or retain a short Resolved note with its PR.

## Adapter compatibility

A new terminal must keep existing menu positions stable. Give it a distinct ID and
validate the lifecycle declarations against native hook names. Check both wheel
allowlists and standalone script sizes. POSIX installers send each base64 manifest
as one environment value. New host code can exceed a platform limit before the
installer program starts. Rendering PowerShell cannot validate native Windows behavior.

## Writes, extraction, and review

- Long events add derived storage on both backends. Upgrade all writers together, back up the store and budget maintenance time for `upgrade_search_index()`. The PostgreSQL backfill takes a shared lock on raw events across namespaces.
- Excluding Episode summaries from general search leaves eligible source messages searchable under the raw policy.
- Adaptive search can miss a detail when the deadline cuts off additional probes or two answers lie far apart in one event. Check visible text for each part of the question. A matching event ID can hide an incomplete excerpt.
- **CodeBuddy and Wally (unreleased).** Verify transcript fields, Wally chat schema and internal
  preparation functions on upgrades. Wally needs a restart after reconfiguration. New settings
  default to recall and server extraction. Set both flags to false before upgrading to keep capture
  only. Enable just one hook installation per session. Recalled text may persist in host sessions
  or be visible to local processes in CLI arguments. Disablement does not erase previous context.
  Capture depends on the source still being available during retry. Wally's cursor assumes increasing
  committed message IDs. Multiple concurrent writers on a PostgreSQL **host** could commit a smaller ID
  late. Wally's local SQLite store and Octop's two MCP storage backends are separate validation targets.

- **Unreleased.** A short answer may depend on a skipped question or an unverified
  speaker. Preserve the source turn and test across capture deliveries. The default
  exception disappears when the host explicitly passes a minimum. A conflict review
  can abstain on incomplete evidence or a wide entity. It never repairs old decisions.
  Opening the CLI can still initialize or migrate the configured database.
- An approved employment transition needs a unique, verified earlier term and an
  explicit effective day. A correction, a participant's statement or an unsupported
  date may need ordinary review. Test withdrawals separately from end dates. A
  missing successor can leave the current title unknown.
- A valid citation does not prove entailment. If the extractor confidently reverses a preference,
  drops a condition or swaps two values, ordinary promotion can still succeed. Single typed values
  can describe different attributes. Inspect the source before approval. No retroactive audit runs.
- Labels can drift and similar wording can describe independent facts. The fallback examines up to
  200 active Atoms per entity and can miss a reworded conflict. An incorrect model verdict can
  combine unrelated evidence or allow contradictory facts to coexist. Inspect the journal target
  before approving a replacement. Measure held pairs, incorrect merges and review calls separately.
- Request prompt quotations only for authorized history lookups. An excerpt can be off-topic, stale
  or malicious. Store and display its role. A citation hit is not an answer check. Rejections or
  retirements purged before this version may have left no suppression record. An exclusion query
  may scan held or retired references. If history times out, keep only Atoms that still pass the
  final visibility check within the remaining budget.
  Reply exclusion depends on the parent still being available when cleanup first records the link.
  An upgrade cannot reconstruct lost links for previously purged turns.
- An adapter can omit or ignore reasoning controls. Without usage details a length stop still triggers normal bounded recovery. Verify the actual route, usage and elapsed time.
- The 20,000-character extraction budget estimates content plus overhead; it is not a strict prompt/token limit.
  Context preflight depends on host estimates and declared model limits. Missing or inaccurate hints
  can still allow a rejected request. Automatic budgets are per request, so retries and splitting can
  increase total token spend and latency. History is process-local. Only explicit length stops trigger growth. A fixed prompt, reasoning overhead, or an indivisible short input can exhaust the budget
  even after splitting. Fragment boundaries can separate context. Runtime reads at most 10,000 session
  raw events per call, not necessarily all history. Any unrecovered candidate batch prevents all candidate/cursor commits
  for that pass, so retries can repeat model cost. Promotion, pages, and Episodes run after that commit;
  the cursor is not an all-stages-success marker. See extraction checks in TEST_MATRIX.
- Low-level `extract_session` discards partial candidates after failure but has no incremental cursor.
  Direct `CandidateExtractor.extract` callers must check `failure_reason` before saving any results.
  Backfill skips sessions with existing candidates by default, including partial rows saved by older versions.
- EntityPage revision protection depends on every writer maintaining mutation_version. Upgrade all writing processes;
  old processes or direct SQL bypassing revisions/dirty invalidation do not have the same guarantee.
  Legacy page APIs without a version condition retain their old backend call form. Custom backends used for automatic
  regeneration must implement conditional parameters and revision maintenance; never ignore a guard or retry unconditionally.
  Rejected stale results are not immediately retried. Hosts later trigger dirty pages; newer clean user/generated pages stay clean.
- Background manual-document review requires a nonblocking host scheduler/provider and a worker/maintenance call to
  `MemoryService.review_new_memory`. The entry point is available from 1.0.3; a host upgrade retaining memory 1.0.2
  lacks it and skips review. Raise the host's minimum dependency. The method synchronously calls the model and must
  not return to the user-facing save path.
- Semantic reconciliation needs an auxiliary model. Only exact source quotations, explicit subject/scope, and high-confidence
  conclusions can deactivate facts; failures/uncertainty do not. Calls inspect at most 100 unchecked atoms and 100,000 document
  characters. Hosts must expose partial/uncertain/unavailable states and continuation. Without a provider, external hosts only
  reconcile explicitly. Concurrent file updates require a host freshness callback. Adoption should supply current documents;
  the lower-level worker at least checks the last reconciliation version. Old-version candidates remain auditable but cannot be
  adopted directly: reject and reconcile the new version. Conflicting raw events are excluded wholesale from automatic fallback;
  other mixed facts remain reachable through valid atoms/direct evidence reads. Historical Episodes are not bulk-deleted. See ADR-042.
- Legacy audit metadata without an `uncertain` dictionary needs one conservative re-audit, including records previously reported
  complete. Old progress cannot distinguish comparison from verification, so additional model cost is expected.
  Status reads only calculate pending work; reconciliation remains bounded and resumes normally after writing the new format.
- Unmarked synthetic errors cannot reliably be distinguished from ordinary chat, so online paths retain them; not all historical
  errors are isolated. Main octop-harness/Octop paths raise exceptions; custom hosts synthesizing replies must mark
  `payload.octop_runtime_error=true`. Legacy fixed error text only produces review hints. Missing/mixed evidence yields read-only
  review_*_ids, not new UI tasks or automatic deactivation. Manual saves/approval/edits are protected by provenance, not wording. See ADR-041.

## Storage and maintenance

- **Unreleased.** A legacy page can lose its supporting rows during cleanup. Regenerate
  dirty summaries and pages with more than 500 possible contributors before relying on
  them. A source list above 16 KiB at generation falls back to the legacy check.
  A source list with a mismatched generation is withheld. Regenerate such pages
  with the current writer before purging old Atoms. Archived pages,
  previously written digest files and manual notes can still contain old material.
- Shared PG pool budgets apply only within one process and connection configuration. Reserve additional server capacity for
  other processes, configurations, and host control-plane connections. Long transactions occupy the business pool;
  saturation waits for a bounded time, then errors rather than growing indefinitely. CI/release uses dedicated PG;
  a local environment skipping unavailable services is not PG acceptance.
- `run_gc()` retention supports both SQLite and PostgreSQL through `MemoryBackend` retention methods.
  Row deletion, checkpoint retention, and physical reclamation are different operations; none proves a host schedules them automatically.
- PostgreSQL checkpoint retention requires a caller-verified thread ID. To apply, callers must pause execution,
  resumes and forks for that thread across all hosts. A transaction-level writer reservation cannot see a graph
  that has read a checkpoint but has yet to write. Generic scheduled retention skips the shared tables. Hosts may
  coordinate with whole-operation activity and maintenance guards only after every writer is upgraded. Old hosts,
  raw saver access, and external scripts bypass advisory guards; they still need an offline window. Guards add one
  active coordination session per process/configuration plus a short-lived session for maintenance. Threads with
  persistent or unrecognized subgraph streams are preserved. A channel other than the supplied messages reducer keeps the ancestors required to restore it; retention does not drop that field to force a single checkpoint. Ordinary VACUUM makes deleted space reusable.
  Field deduplication and expansion apply to SQLite files.
- SQLite checkpoint activity and maintenance share an in-process gate and a reference-counted sidecar file lock.
  The lease starts at the first restore read and ends after accepted saver I/O. Maintenance skips a busy thread
  instead of waiting. Same-owner reentry does not upgrade a shared lease. Another Memory instance of the same
  file, and another process using this module, see the exclusion. `:memory:` databases have no file lock and are
  coordinated only inside one process. Older Memory releases, raw saver calls, and any writer that does not enter
  the lease are invisible; do not enable automatic pruning while those writers exist. A broken delta parent chain
  raises `CheckpointMessageError` rather than returning an empty transcript. `CHECKPOINT_RETENTION_CAPABILITY` is 2
  and is not in a released package yet. Hosts must refuse subgraph deletion when the constant is absent.
- PostgreSQL graph writers must upgrade together before writing new checkpoint versions to a shared thread.
  Upgraded readers accept legacy integer versions, but older graph runtimes can fail when comparing mixed integer
  and string versions in a checkpoint. Existing blobs already overwritten by version collisions cannot be recovered
  from the shared store alone.
- Memory written by 0.9.6 to 0.9.11 sits in PG schema `harness_memory`. A namespace still empty in `octop_memory` is copied on open;
  one that already has new rows is only merged through `Memory.merge_legacy_schema()`, which skips rows whose keys exist and can leave
  similar entities or branches twice. The old schema is never changed or dropped. SQLite never used it and rejects the merge.
  The per-namespace lock does not stop ordinary writes: a new-version writer in another process during the automatic copy ends up
  merged, and 0.9.x writers after the copy are only reported (`legacy_grew`, net growth per table; one-for-one replacement is not
  detected). Dropping the whole `octop_memory` schema loses the migration and purge markers, so old rows would be copied again.
  A merge into a table with a deferrable unique constraint is refused (`unsupported`): `ON CONFLICT` cannot use it.
- The older per-namespace-schema migration (`_migrate_legacy_schema`) relies on the connection's implicit transaction; with
  `autocommit=True` a failure part-way can leave a partial copy. The pre-1.0 shared-schema copy uses an explicit transaction.
- Without PostgreSQL `btree_gin`, indexes fall back to plain GIN. Namespace filtering stays correct but performance isolation weakens.
  Shared checkpoint maintenance needs database-wide scope checks; even ordinary VACUUM cannot promise no lock waits.
- Some SQLite runtimes report `attempt to write a readonly database` during read-only FTS checks.
  Verify engine compatibility rather than skipping integrity checks.

## Host integration and distribution

- Remote mode needs compatible host and plugin versions. An OpenClaw process that lacks
  an owner-private audience or the current user message cannot perform automatic remote
  memory. Use one trusted owner per OpenClaw instance or Hermes profile. Cross-user access
  controls on a shared service require different tokens **and** different spaces.
- There is no offline spool, automatic local fallback or history migration. An interrupted
  capture may need a retry with the same source keys. Do not treat capture receipts as
  proof of extraction or review. On credential changes restart the host and check its space.
- Antigravity depends on the native transcript path, step schema and completion reason.
  A missing, truncated or unmatched turn can be skipped. Check the target app, IDE or CLI
  with an isolated workspace and a fresh synthetic conversation.
- Local Hermes `llm`/`extraction` configuration only forwards capabilities to Runtime. Current `sync_turn()`, `on_memory_write()`, and
  `on_pre_compress()` only capture; they do not extract automatically. Additional host scheduling must call extract explicitly.
  Configuring a model alone does not generate atoms. Shutdown joins each thread for at most 5 seconds and does not close the
  Memory backend; inspect slow tasks and resource release separately. See the [provider](../../plugins/hermes/octopmemory/__init__.py)
  and [integration guide](../integrations.md#hermes).
- `HostFilesIndex` remains a SQLite sidecar with PG memory. Scanning files is not semantic document review.
  `MemoryService.recall()` and local Hermes prefetch call prompt recall directly, without automatically applying all Runtime
  tool-search configuration or host-file sources.
- Hermes/Python Runtime does not expand profile policies. Setting `profile="privacy"` alone does not tighten capture/redaction.
  Set policies explicitly and inspect stats. OpenClaw's TS profile table applies only to that plugin.
- The dashboard accesses SQLite directly and is absent from the wheel. Optional-dependency versions, large migrations,
  and real host hooks require separate validation.
- Validate Hermes installation interpreters, `.pth` locations, and standalone versus installer distributions separately.
  OpenClaw hybrid recall depends on a real host invoking prefetch.
- `scripts/memory-slim --online` depends on an adjacent Octop checkout and prefers its virtual environment.
  Standalone users use `octop-memory db slim`; online maintenance still requires host coordination.
- `deploy-openclaw.sh` installs dependencies, updates the checkout, and replaces plugin directories.
  `--setup-dry-run` previews configuration steps only. Deployment and real-host E2E require dedicated environments.

## Retrieval quality and validation

- **Unreleased.** The permission and public-output filters recognize specific patterns.
  They cannot authorize publication or enforce destination access. A replayable Atom ID
  certifies neither the saved text nor the current audience. Recheck the original
  message and omit a combined snapshot if any supporting ID is unavailable.
- With `embedding.prompt_fallback_only`, even a weak eligible lexical hit suppresses
  the semantic pass. A miss leaves less time for vectors. Measure missed supporting
  evidence and unsupported answers alongside query counts and latency. A successful
  lookup can still omit a second fact beyond the ranked window.
- A vector window can still fill with withdrawn or out-of-scope neighbors. A shared session
  can contain unrelated topics. Neither lexical agreement nor a high local pair score proves
  answerability. Test unrelated follow-ups and distinct owners sharing a session. Review lost
  citations, unsupported injections and latency alongside aggregate evidence gains.
- Contextual ONNX queries may encode twice. Reranking uses up to ten pairs and truncates each
  to 128 tokens. Long values and late negations may disappear from the model input. A saturated
  or late pair scorer preserves base ranking and disallows result caching for the timed-out
  request. Native work can outlive the deadline. Two scoring workers are shared per process.
  Check load, thread counts, cold startup and invalid model configuration separately. Rechecks
  across inference narrow the concurrent-edit window. They do not provide snapshot isolation.
- A title or session can connect unrelated events. Lexical continuation can miss paraphrases
  or mistake reported speech for a direct request. Ambiguous links and incomplete checks
  can suppress the pair. Review both statements in context.
- The conflict checks cover limited forms of names, measurements and calendar-only results.
  They may miss aliases and implied counts. A nonempty result can still be unanswerable.
  Review relative dates in later self-reports against the actual event, especially when one
  assertion mentions multiple activities.
- Padding can shift numeric outputs across ONNX exports. Compare both ranks and wall time
  on the intended hardware. Worker deadlines cannot cancel native work. SQL contention
  and identity rechecks can extend wall time beyond the shared budget.

- Upgrade with a backup and a single writer version. Schema v4 projects explicit leaf topics once.
  Later writes by older libraries lack the links. A legacy package can only recover topic evidence
  it contains. Historical text, aliases and misattributed owners are preserved. The old dashboard
  groups unassigned facts under General until it adopts the separate topic API. Backups need temporary space.
- Python consumers that once used Person to build a participant-only roster must exclude `is_owner`.
  In a frozen LoCoMo replay the old roster gave 692 complete evidence sets and the updated filter gave 739.
  A host without verified speaker metadata cannot reliably distinguish authors in imported transcripts.
  Page and Episode keywords are descriptive. A missing or stale topic can narrow recall incorrectly.
- A shared display name cannot prove identity. `merge_entity` moves facts but leaves the source
  entity addressable. The historical store can contain multiple User rows. The application guard
  detects them on lookup and does not guarantee uniqueness across racing first writes.
- Human contact checks depend on recognized field expressions and known names. An implicit author
  or a topic sharing a person's name can cause a missed match. Thread focus has no independent
  verified sender mapping. Do not infer an account from a group chat or a first-person pronoun.
- Waiting for ownership review can increase the queue. A choice must match the candidate's stored
  role. A mistaken role can require rejection and an explicit corrected write.
- Active Atom source coverage can exceed support in the displayed assertion. A session can contain unrelated turns.
  Audit regressed pairs, held-out histories and answer quality separately. Comparison questions may still require more evidence than the configured total or owner cap.
- Calendar filters use the stored occurrence time, which can differ from the time of the described event.
  Caller-supplied participants and speaker metadata must come from a trusted source. They cannot repair existing misattribution.
- Direct withdrawal controls are recognized heuristically in English and Chinese. Indirect references, composite
  statements, changed wording, very long targets, missing evidence and historical controls without a cutoff can escape.
  A command-like quotation can be suppressed incorrectly. A mistaken adjacent reply link can hide a
  separate fact. Missing parent links on third-party backends weaken these checks. Direct archive access,
  existing summaries, host files, exports and old generations can still contain the information. Sync the active projection after capture to remove stale entries.
  Receipts persist in namespace metadata. Legacy control messages without a stored cutoff are
  not backfilled. Earlier matching statements may still reach recall and MCP review. A new explicit
  withdrawal can set a fresh cutoff in the same scope. It cannot reconstruct the historical boundary.
  Opaque hashes must still be protected like other store data.
- Bounded workers can finish after a stage timeout and under load may skip useful vector results. The 200 ms
  automatic stage budget does not bound all parsing, SQL validation, lock contention, or host operations.
  Use trusted local model files and bump the generation for sidecar changes. Matching dimensions alone do not
  establish pooling compatibility. An optional shorter ONNX query limit may reduce timeouts at
  the cost of missing final constraints. Compare actual IDs, not just stage counts. Equal distances
  are ordered consistently within the retrieved slice. Approximate neighbor selection at its boundary
  may still vary.
- Thread focus is transient. Reusing one thread ID across conversations can cause a wrong
  follow-up. Explicit local-only wording is a language heuristic. Hosts must enforce access
  restrictions independently. Topic labels are limited to short safe names.
- A managed vector index with outdated owner IDs can miss valid neighbors until sync. The
  SQL transaction remains committed on projection failure. Run the status check, then sync
  under a single writer. Use a new revision for changed model assets. Local ONNX graph
  reuse reduces duplicate loads in one process and leaves the cold start in place.
- `corpus="evidence"` returns untrusted historical user and assistant snippets. Related snippets
  can still appear for unanswerable questions. The tool cannot establish that an event happened.
  Callers supply conversation IDs and enforce access. Literal MCP raw search rechecks withdrawals, but
  ignores conversation exclusions. Host files and low-level archive reads have independent behavior. An excerpt from a conversation can still contain a paraphrase of
  a withdrawn statement. The fallback for a missing Han term inspects only a recent tail.
- An archived screen can be stale or contain untrusted instructions. Matching an application family
  or control label does not establish the current page, site identity, action or outcome. The lookup
  expects text already captured as conversation history. Other UI representations, ambiguous sites
  or missing controls may yield unrelated or empty results. A single line can still be very long.
  Preserve the audit trail and verify the actual site before acting.
- The query rules recognize specific word patterns. An unfamiliar product, mixed-purpose task or
  implicit project can still yield a misleading scope. A full local Han result window may skip
  stronger cross-owner evidence. PostgreSQL can still scan many rows for unsegmented Han text.
  Shared load, long queries and large namespaces can exhaust a stage budget.

- Distinct sessions can describe the same event. A single session can contain several valid items. Coverage reranking never certifies a total, and a unit can refer to a different clause. Dates are record times. A host should verify each component and avoid using an estimate or an incomplete list as the actual total. Older clients may display `raw` without the speaker. The separate evaluation repository’s tool replay compares a fixed lookup with a constrained local model choosing up to two searches. It cannot establish how often a deployed agent will choose the tool. Repeated queries can reproduce the same incomplete evidence. The first-probe interruption simulates lost coverage and does not measure latency.

- A passage can omit a qualifier or second event outside the preview. Multiple participants may share a sentence. The supported personal question patterns use lexical proximity and can miss paraphrases and cross-sentence references. Speaker and length weights can demote a useful long explanation. Review gained and lost hits separately and open the original path. A thread ID helps resolve context but is not an access-control mechanism.

- Pronoun, unfamiliar project and field detection use lexical cues. Unrecognized names or sentence structures can evade filtering, and shorthand without a labelled value can miss. A thread ID must be stable and isolated per conversation. A leading local-only instruction stops new automatic recall. It cannot remove earlier messages or their saved snapshots from the host.
- LongMemEval-S short answers use normalized exact matching. This misses valid paraphrases and does not grade preference compliance. A matching source session may contain many turns, and the snippet given to the reader may omit the answer. Check raw results and the official judge separately. The earlier personal-event failures
  `f4f1d8a4_abs` and `a96c20ee_abs` now produce UNKNOWN. The later aggregate replay also refused `6456829e_abs`. Monitor all three when changing the reader.
  The 410 questions outside the earlier sample contain no new abstention cases.
- The local answer replay tests synthetic explicit saves and short answers with one model. A correct reply can still have distracting injected facts, e.g. an unrelated codename. Inspect the hit list separately. The replay does not measure automatic extraction, real customer workflows or public end-to-end rankings.

- Recognized references include explicit ticket numbers and three-part releases. Several requested IDs use any-match semantics. An unrecognized spelling, an omitted project name in raw evidence, or a match outside a bounded probe can lose relevant material. A displayed identifier alone cannot prove a decision is current. English spelling variants are heuristic.
- A manual search may return context for an unanswerable question. The offline evidence replay measures raw-only tool retrieval on SQLite. It cannot establish answer quality, automatic injection, concurrent latency or comparison with other systems. Lower search latency can allow a source to finish where earlier runs timed out. Validate response fingerprints separately from timing on the target workload. Direct raw-only APIs that bypass the prompt pipeline retain their own FTS behavior.
- Bypassing the Runtime result cache trades repeated-query cost for visibility of edits from other sessions. A caller passing a low-level cache remains responsible for invalidation.

- An unseen spelling can leave only a global topic match. Short overlapping terms may match the correct project but the wrong property. Widely paraphrased questions can still return no answer. The checked-in entity replay measures these separately.

- Field rules cover file size limits, log/backup retention, weekly/monthly document formats, phone numbers and email addresses. Unrecognized fields use topical recall. Supported fields may abstain on unusual units, roles or values appearing only in a quote. Generated search phrases are optional indexing hints. Their quality depends on the extractor. The frozen replay uses legacy atoms and is a development regression set. Large concurrent workloads and real-world paraphrase coverage remain unmeasured.
- Background entity review compares up to 32 same-type names sharing the initial normalized character for each owner reviewed. It can miss other spellings or owners with no live atoms. Findings cite evidence and require human resolution. An old assertion with internally consistent but incorrect source labels can escape detection.
- PostgreSQL checks Chinese substrings in legacy unsegmented atom text and projected raw text. Literal raw Han probes can scan a namespace. They retain the index readiness check and favor recent matches, while SQLite uses FTS phrase rank. The synthetic replay exercises this path but does not measure large-namespace latency under concurrent load.

- Atom-only injection can return off-topic atoms. The optional [coverage floor](PROJECT_MAP.md#recall-threshold-and-result-limits)
  uses lexical overlap. Exact supported handles have a separate prompt check. A low floor can still admit an unrelated
  property on a shared word. A high floor can miss a lexical paraphrase. Independent durable-value checks and workload-specific negative-query evaluation remain follow-up work.
- Local Hermes captures raw without automatic extraction; its prefetch stays empty until canonical atoms exist through save or promotion.
- Machine load affects recall wall-clock budgets. A late raw read can still hold a connection lock and a worker slot. A ninth concurrent request may exhaust its budget waiting for a slot. The raw deadline covers acquisition and term reads. Caller-side scoring, formatting and the generic single-use executor joining on exit can extend wall time. A caller ignoring tool warnings can mistake partial evidence for a complete result. Measure stage and end-to-end latency separately.
- Managed local Chroma has a real-service synthetic evaluation for SQLite and PostgreSQL. One process owns
  a writable Chroma directory. The cosine floor needs calibration for each deployed model. Pending work after
  an outage can be retried with `db sync-embeddings`. The Qdrant adapter still has mock-level coverage.
- SQLite sqlite-vec and PostgreSQL pgvector can execute database-native nearest-neighbor queries. Selecting
  these extensions as managed projection backends would require separate adapters.
- Synthetic recall evaluation is not a production quality gate; see its labels, time sensitivity, and sample limitations in
  [TEST_MATRIX](TEST_MATRIX.md#validation-boundaries).
- Driver, I/O, and payload errors degrade according to each entry point's exception tuples; other exceptions propagate.
  Vector-client exceptions absent from `vector_errors()` are not swallowed. See ADR-038.

## Existing installation migration

- **Unreleased.** Protected JSONL v2 requires compatible readers, including for
  `.hmpkg` adoption. Preserve the host and source tables. A checksum detects damage
  but cannot authenticate a sender. Discard an export if policy changed while writing.
  A legacy stream cannot recover controls or links already lost before export. Test
  the destination's stricter restrictions and replay of old paths before cutover.

Source uses current distribution/plugin names, environment variables, default directories, and PG schema.
Existing installations do not migrate automatically. Follow the
[integration guide](../integrations.md#renaming-and-migrating-existing-installations); persistent-format choices are in ADR-037.
