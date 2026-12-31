# HANDOFF.md

Clarification and continuation entry point for code work. Identify work by Issue/PR number or a short title, not a dated log.
Link an existing Issue/PR and retain only status, key conclusions, and next steps here; otherwise use the template below.
Compress or replace completed records, move durable knowledge to its owning document, and keep history in Git/Issues/PRs.

## Current state

**[Adaptive tool search #151](https://github.com/TencentCloud/octop-memory/pull/151) (unreleased).** ⚠️ Recall/write path change. Long raw events acquire a
derived index on both backends. Explicit `adaptive` queries use `pipeline/recall/adaptive.py` to select
facts, page headlines and historical passages. For multi-part questions, `multi_source.py` can
probe missing terms and merge window and message hits by event ID before the existing ranking
and result limits apply. Check both visible excerpts when a long and a short message answer
different parts of the question. General search and path lookup exclude
Episode summaries even for personal questions. Eligible raw messages remain searchable.
Diary extraction, dedicated readers and proactive care are unchanged. Focused SQLite and PostgreSQL
checks passed for multi-part searches, repeated questions in transcripts, scoped evidence,
withdrawals, partial results on timeout and diary isolation. An isolated Harness tool check
confirmed that both answers in the long/short example fit its 200-character previews.
Grouped default Atom tests can still hit their original 50 ms limit on both the base and
this branch. Check long-tail latency,
disk growth and host compatibility before deployment. Wiki Development-Status and Development-Status-zh
are pending publication.

**Candidate source language (unreleased).** ⚠️ Recall/write path change.
A single output example could lead a model to translate new facts and search
phrases, reducing lexical recall. The v3.1 prompt now demonstrates two languages
in one batch. Tests cover both examples through Atom creation and check the
instructions on syntax and field retries. Model compliance still needs live
verification. Existing records and admission rules stay unchanged.

**Candidate field correction (unreleased).** ⚠️ Recall/write path change.
A whole batch could fail on roles or recommended actions. `pipeline/extractor/`
clarifies the schema and can retry these fields once within the existing budget.
All candidates from a field retry require review, even if the model recommends
promotion. Evidence and identity checks still apply. Both backend tests cover
recovery, cursor retention on failure and no duplicate writes on service restart.
An isolated sample of previously rejected sessions parsed successfully, including
one empty selection. The model did not need the new field retry in this sample.
Measure downstream answer quality separately before attributing a score change.

**Shared native-host memory (unreleased).** ⚠️ Recall/write path change.
Antigravity previously registered only MCP tools. Hermes and OpenClaw used independent
stores. Antigravity now includes turn hooks on first install. Both native plugins
support an explicit HTTP MCP backend via `adapters/remote.py`. Old modes and data
remain in place. Tested mode changes, isolation, duplicate receipts, failures and
cross-host recall after independent review with SQLite and PostgreSQL. The local
fixtures used a simulated model, Hermes' real provider base, an OpenClaw registration
harness with the compiled plugin, and installed Antigravity hooks with synthetic events.
Antigravity CLI loaded global registrations. Check real app conversations, project
trust, production latency and Windows separately. See TEST_MATRIX and KNOWN_RISKS.

**Unified host adapters (unreleased).** Expose discovery, installation and native
diagnostics through the main CLI while preserving the independent packages, script
renderers, menu numbers, project scope, credentials, session identity and review policy.
Host manifests live under `plugins/<host>/`. Check direct wheels and sdist rebuilds
against legacy installs. See PROJECT_MAP and TEST_MATRIX for the compatibility contract.

**CodeBuddy CLI and Wally Harness (unreleased).** ⚠️ Recall/write path change.
[CodeBuddy](../../plugins/harness/README.md#codebuddy-cli) and [Wally Open](../../plugins/wally/README.md)
now follow Codex server mode. Local tests with a simulated model covered extraction,
separate review and cross-client recall on SQLite and PostgreSQL MCP. Wally Open
`8567ac1` used SQLite. Recheck Wally internals, CLI versions and real model behavior
before rollout. No change to Wally sources, normal API chat or approval permissions.

**[Selective writing, retrieval and review #148](https://github.com/TencentCloud/octop-memory/pull/148) (unreleased).** ⚠️ Recall/write path change.
Extractor v3.1 checks individual claims in one pass. Capture, promotion, page regeneration
and retrieval share evidence restrictions. Automatic recall uses eligible Atoms, honors
speaker and date boundaries, and optionally queries vectors after a lexical miss.
Conflict inspection is advisory. See PROJECT_MAP and TEST_MATRIX for the entry points.
Validated on both backends, with local vector retrieval and paired historical snapshots.
Replayed evidence coverage is distinct from answer quality. Recheck host identity,
approvals and live extraction before rollout. No historical decisions were backfilled.

**[Model-guided single-user memory, PR #140](https://github.com/TencentCloud/octop-memory/pull/140) (unreleased).** ⚠️ Recall/write path change.
Candidate v3.0 and host-facts/v2 share property labels and repeat checks in `domain/proposals.py`.
The extractor and one optional relation verdict handle semantics. An unconfirmed match cannot
retire a fact. Codex changes require approval. Expired drafts use the same transactional writer
and retain unresolved targets. Recheck withdrawals before disclosure and approval. See ADR-065.
ADR-066 keeps historical quotations opt-in and prefetch Atom-only. No team support or schema change.

Integration with #141 passed 856 targeted checks across SQLite and PostgreSQL, including
withdrawn repeats, obsolete approvals, expiry, surviving replies, retirement during history
lookup and relation completion. A Python 3.13 subset passed 139 checks.
The optional vector and Harness suites passed 64 and 8 checks respectively. The Octop parser
accepted a mixed-turn fixture with a durable fact and an omitted temporary instruction.

Earlier measurements compared a82ffd1 with 286ea06. Frozen-output LoCoMo Top 5
coverage moved from 815 to 820 of 1,527, with 288/530 unchanged on the held-out split.
LongMemEval-S default coverage stayed at 278/470. Matched Harness cases retained 129/144
lexical and 141/144 hybrid. Each still has one unexpected injection in 70 negative cases.
The fixed 40-case risk suite still holds only 14 drafts. Test fresh model output, abstention
and billing before rollout. Earlier archives without withdrawal receipts require separate
reconciliation. No live data was migrated. See TEST_MATRIX and KNOWN_RISKS.

**Embedding recall and complementary facts ([#141](https://github.com/TencentCloud/octop-memory/pull/141), merged into develop).** ⚠️ Recall/write path change.
A person or project hit can omit a requested second fact. Topic similarity can also
supply an unrelated object. Recheck eligibility, use independent support after
the first two results and fill free slots only for an unambiguous owner. Keep
automatic evidence limited to eligible facts. Contextual ONNX queries and local
reranking are opt-in. No schema, extraction or promotion policy change.

For the standalone proposal, fixed-score replay against the prior local hybrid
profile (Jina at 0.32, five results) covered all sources on 838 vs 835 of 1,527
archived LoCoMo questions and 317 vs 314 of 470 answerable LongMemEval-S
questions. Nonempty unanswerables fell from 28 to 25 of 30. Gains in full
coverage were on development examples only. Verify held-out answer quality,
latency and abstention before rollout. See TEST_MATRIX for both backends and
the real Harness consumer. The proposal is independent of #140.

**Person roles and independent Topic links in [#139](https://github.com/TencentCloud/octop-memory/pull/139) (merged into develop).**
⚠️ Recall/write path change. See ADR-064 and `TestPersonAndTopic`. Use `is_owner` to distinguish
namesakes and filter participant-only rosters. Schema v4 adds per-Atom links and keeps v3 IDs.
A disposable v3 database built by the previous PR head passed v4 read, edit, unlink, reopen and old
owner-reader checks. Keep mixed-version writers offline. No production store was modified.
The full SQLite and PostgreSQL gate passed 2,406 tests with 39 skips before the forced-rescan regression was added. Optional vector tests (36)
and local Harness tests (8) also ran separately. Hermes and Linux FD accounting remain unverified locally.
Across 6,081 frozen prompts the ordered evidence IDs and rendered text matched the previous PR head
with a role-aware participant filter. Keeping the old type-only script reduced LoCoMo full coverage
from 739 to 692. Replaying 2,661 archived proposals does not validate fresh extraction or answer QA.
Follow up on same-role namesakes, evidence warnings, host roster forwarding and dashboard topic browsing.

**Combined search candidate (local, unreleased).** ⚠️ Recall/write path change.
The project recall draft and the Atom ranking changes now share one route. A turn such as
"What about the Silver deployment port?" must suppress every other project's port and clear
the thread focus, including on explicit tool reads. Completed historical probes survive a
timeout. A partial reply cannot seed the optional direct-call cache. Runtime tools always
search again. Only the explicit evidence corpus selects speaker-filtered quotations.
Check `tests/test_backend_parity.py` for both databases and the dedicated recall tests.
For this combination the 242 focused parity and documentation checks passed before adding
switch variants. The follow-up suite matched each of 46 expected sets, with and without
optional vectors. In 24 fixed tool probes, the unknown switch now returns no matches,
with the other 23 outputs unchanged. Other validation notes refer to the parent branches.

**Entity lookup counts.** For the combined candidate, `promotion.llm_calls` now counts an
attempt even when no alias is selected or the client fails. Promotion decisions, cursor behavior
and the number of requests are unchanged. The 142 focused checks passed on SQLite and PostgreSQL,
including the service total, mixed batches and cursor retries. Replaying 2,661 archived candidate
records with a fixed client and fixed promotion IDs preserved both sets of 1,527 rendered results.
Two PostgreSQL history searches missed late terms in a loaded full run. All 107 related tests
passed on rerun. The full gate passed 2,286 tests (11 skipped).

**Partial history search.** ⚠️ Recall/write path change. A cost question used to look up the
verb before its second expense. A Han preamble could consume nearly every raw read. The
`multi_source.py` schedule now prioritizes distinct subjects under the same raw deadline.
Completed batches still use their original fusion order. Automatic Atom retrieval is unchanged.
All six two-probe checks failed before the fix. Afterward 129 focused checks passed, including
SQLite and PostgreSQL interruption and full-order tests. A fixture with 3 or 6 ms extra delay
per query retained both amounts or the requested phrase across 60 searches. A timeout remains
partial even when the expected results appear. Keep the warning visible. In the four raw replay
sets, all 3,406 ordered responses matched the parent. The full gate passed 2,296 tests with
11 optional or platform-specific skips. Check the host integration before release.

**Earlier integration checks (before the combined candidate).**

**Evaluation ownership.** [Evaluation PR #2](https://github.com/Bosheng0422/octop-memory-eval/pull/2)
moves the reusable recall benchmarks, local trial, reader diagnostics, reporting and their tests
to the evaluation checkout. The bilingual negative-case fixture and the dual-backend behavior
tests remain local. No production code, setting, storage or dependency change in the move.
Review the two PRs together and land the evaluation entry points first.

On the same Memory source, all 3,406 ordered response fingerprints and question metrics
matched in a fresh paired replay across four datasets. One TiMLMemBench result differed against
a prior-day archive. Both runners reproduced the current result under three hash seeds.
The cause remains unconfirmed. Evaluation revision `5572522` passed 46 unit
tests and 23 diagnostic tests with the paired checkouts. Memory 1.0.8 with Harness passed
18 diagnostic tests and skipped five requiring newer capabilities. The comparison can score
external ranked evidence. Hosted competitor runs and official grading remain separate work.

**Local reader check with [Octop Harness #385](https://github.com/TencentCloud/octop-harness/pull/385).**
A user charge and an assistant quote could be added together. A missing item could produce a
confident subtotal. The external evaluation repository’s `evals/recall/tool_answers.py` compares one fixed search with
a constrained model choosing up to two searches. Only synthetic histories enter the temporary
agent. No production inference, search scope, capture, storage or policy change in this diagnostic.

With Memory at `678f842` and the same local Qwen3 4B model and runner, moving from the earlier
thread-aware preview to Harness `adc73ed` improved exact answers on 24 cases from 15 to 16
with fixed search and from 16 to 20 with model-selected searches. Correct abstentions improved
from 6 to 10 of 10 in the latter mode. The model used both searches every time. One regression
was a correct equation instead of the requested number. Keep checking over-abstention, repeated
queries and missing items. These cases do not measure native provider tool use or ranking.
All 14 evidence tests passed with the companion checkout, the new tool test also passed on
unmodified Harness `9afff4f`, and 88 focused checks passed on SQLite and dedicated PostgreSQL.

**Concurrent explicit search (local, unreleased).** ⚠️ Recall/write path change.
A late term used to discard all raw evidence. See ADR-055, `pipeline/recall/{multi_source,timeout}.py`,
`recall_with_status` and `application/runtime.py`. Preserve completed probes, mark incomplete tool
results, and never cache a partial answer. Automatic injection stays Atom-only. No new settings,
stored fields, schema or public method parameters. Running driver calls may still hold locks.
This does not settle the generic timeout review in [PR #104](https://github.com/TencentCloud/octop-memory/pull/104).

Against 249ed07, the strict serial evidence replay matched all 3,406 responses. In a separate
four-worker SQLite diagnostic, the first 17 questions were selected for earlier discrepancies.
Each worker ran three repetitions per question. Relevant session hits increased from 20 to 181
of 192 answerable requests. On another 40 questions selected by hashed ID, hits increased from
174 to 379 of 444 and all-session hits from 151 to 291. All 306 raw timeouts among those 480
requests had warnings. Raw timeouts rose from 256, p95 rose from 86 to 99 ms, and unanswerable
requests with snippets rose from 21 to 24 of 36. Two of 480 sequential checks on that sample
also timed out. Check abstentions with a real reader and reduce contention. Repeated requests
are not independent questions. No model scoring, production throughput or competitor ranking.

**Project recall, cross-session evidence and host search (local on develop `4024005`, unreleased).**
⚠️ Recall/write path change. Repeated mentions could displace other costs. Deployment ports could
suppress elapsed-time evidence, and hosts could not distinguish user records from assistant proposals.
See ADR-050 through ADR-053, `pipeline/recall/{aggregate,multi_source,passage}.py`, the multi-source
renderer in `pipeline/recall/__init__.py` and the [test matrix](TEST_MATRIX.md). Automatic recall
stays Atom-only. No changes to capture, persistent data, public signatures, model calls or default budgets.

The companion Harness PR based on `9afff4f` passes runtime thread IDs, shows the speaker and
recording time and flags missing terms, assistant-only mentions and repeated previews in supported two-item totals. An absent preview
does not prove the source is absent. Neither checkout is installed in the running host. In a checkout of [octop-memory-eval](https://github.com/Bosheng0422/octop-memory-eval)
run `PYTHONPATH=/path/to/octop-memory/src python -m evals.recall.workflow --interactive` and try `/demo`, `/history`, then
`/open 1`. The optional `--harness` path exercises actual prompt snapshots. Only temporary data is used.

At `678f842`, `make all` passed with dedicated PostgreSQL (1,986 passed, 19 skipped). The 18 optional tests passed
in separate environments. One descriptor test requires Linux `/proc`. Both backends passed the 88
focused cases combined and 18 scripted Agent checks each. With local Memory on the import path,
213 Harness and 82 Octop consumer cases passed. Harness `adc73ed` passed `make all` against its released
dependency (2,365 passed, 36 skipped).

Compared with d429d8e, four evidence replays gained 10 positives and lost three at five. LoCoMo
all-evidence hits decreased by one.
Among 121 answerable multi-session questions,
117 to 118 had a relevant session and 63 to 75 had all labeled sessions. Local Qwen3 4B exact
answers increased from 3 to 5. Correct refusals increased from 29 to 30 on the same 30 unanswerable
questions. The 58 positives outside the development split improved from 30 to 35 complete session sets
and from one to two exact replies. These counts use a fixed reader, not the official judge. Do not
extrapolate them to all 500 answers.

With scripted tool selection and a real local reader, 16 synthetic numerical tasks improved from
7 to 11 strict answers. Three correct equations still failed the prescribed output format. The model
combined two prices for one service and reported a subtotal when an item was missing. Another 16 tasks
isolating the host warning improved from 9 to 11, with one lost refusal. Keep investigating coverage,
unverified totals, preferences and previous-turn contamination. Earlier synthetic project-switch
replays still showed an old port copied from prior messages for an unknown project. An empty current
snapshot cannot remove prior replies. Official grading, matched competitor runs and deployed use remain open.

The current code baseline is **1.0.9**, as declared in `pyproject.toml`. The following work is merged and no longer
awaiting review or release. Inclusion in the baseline does not mean the current environment has revalidated
PostgreSQL, real hosts, or release artifacts.

| Merged work | History | Durable knowledge and follow-up boundaries |
|---|---|---|
| Batched extraction, restart-persistent cursor, atomic candidate/cursor commit | [#25](https://github.com/TencentCloud/octop-memory/issues/25), [PR #29](https://github.com/TencentCloud/octop-memory/pull/29) | [Extraction and durable progress](PROJECT_MAP.md#extraction-and-durable-progress); rollback, retry, and restart checks in [TEST_MATRIX](TEST_MATRIX.md) |
| Background manual-document review, public entry point, conservative legacy-audit upgrade | [PR #31](https://github.com/TencentCloud/octop-memory/pull/31), [PR #32](https://github.com/TencentCloud/octop-memory/pull/32), [PR #33](https://github.com/TencentCloud/octop-memory/pull/33) | [Manual document governance](PROJECT_MAP.md#manual-document-governance), ADR-042; hosts still register a scheduler/provider and need a version exposing public background review |
| EntityPage conditional writeback and concurrent revision migration | [PR #24](https://github.com/TencentCloud/octop-memory/pull/24) | ADR-043, [page regeneration](PROJECT_MAP.md#page-regeneration); every writer and custom backend must maintain revision semantics |
| Windows host globs, Hermes model configuration, installation instructions | [PR #26](https://github.com/TencentCloud/octop-memory/pull/26), [PR #15](https://github.com/TencentCloud/octop-memory/pull/15), [PR #16](https://github.com/TencentCloud/octop-memory/pull/16) | [Host files](PROJECT_MAP.md#host-files-and-migration), [integration guide](../integrations.md); real-host installation/lifecycle need separate checks |

Earlier connection-capacity fixes, structured-error isolation, manual-document priority, and naming cleanup
are part of the current implementation. See [PROJECT_MAP](PROJECT_MAP.md), ADR-037 through ADR-042, and
[CHANGELOG](../../CHANGELOG.md). Historical test counts and private reproduction scenarios are not acceptance
baselines for new work; consult their original PR/Git records.

## Continuing work

### Adaptive extraction on output truncation

Stage preferences and optional host overrides live in `ports/llm/reasoning.py`. A confirmed
reasoning-only length stop terminates the built-in retry path and leaves pending candidates retryable.
Test host routing separately when the host owns budget retries.

⚠️ Recall/write path change. Local implementation on top of `c743974`, pending review.
A reasoning-heavy route can exhaust a short fixed budget even after splitting to one event.
`ports/llm/budget.py` selects per-route, stage and size budgets. Candidate and Episode share
the recovery policy. Honor explicit ceilings. On an explicit length stop, allow one bounded
increase before splitting only the affected batch. Keep candidate and cursor writes atomic.
A host that opts in must plan on the actual route, preserve its timeout and charge the retry.
See [PROJECT_MAP](PROJECT_MAP.md#extraction-and-durable-progress) and [TEST_MATRIX](TEST_MATRIX.md).

With a dedicated PostgreSQL 16 test database and SQLite, `make all` reported 1,893 passes,
19 skipped and two expected failures. The focused cursor suite passed all 12 cases. The local
Harness contract tests used offline SDK responses. An isolated PersonaMem S08 replay using the
nine original events and simulated length stops exercised growth, splitting and bounded failure.
Offline PersonaMem S01 replay sent the HY4 disable flag and stopped after a single simulated
reasoning-only length response. Real-provider completion rates, cost and latency remain unverified. No release or deployment to Octop.

### Antigravity installer and semantic readback

The embedding branch includes develop `506b2af`. In a temporary project, Antigravity CLI 1.5.22 used the installed stdio registration and a read-only space token to call `memory_search` and then `memory_get` on the returned Atom path. Real BGE-M3 with persistent Chroma found the Chinese meeting-time paraphrase; the same query had zero lexical hits. Server-side requests and the returned text confirmed both calls. Global discovery and native HTTP readback were checked separately. The CLI rejects plugin discovery references outside the workspace, so project registration uses a private stdio relay. See the [integration guide](../integrations.md) and [test matrix](TEST_MATRIX.md) for setup and validation.

Local checks passed on macOS: 29 harness plugin tests, 8 managed-embedding cases across SQLite and PostgreSQL, and `make all` (1800 passed, 11 skipped). Native Windows and the graphical IDE await validation.

### Optional semantic Atom recall (om-112)

⚠️ Recall/write path change. Local development adds config-driven OpenAI-compatible embeddings, a
space/model-scoped persistent Chroma projection, verified semantic candidates and resumable reconciliation.
Both built-in SQL backends defer writes to the projection until commit. A six-fact Chinese smoke test with
BGE-M3 exercised Python recall and authenticated MCP search/get on SQLite and dedicated PostgreSQL.
Both reached 4/4 paraphrases in the top five with zero false hits in three no-answer cases.
These synthetic measurements do not establish deployment-scale quality or latency. Database-native
sqlite-vec KNN and pgvector HNSW returned the same nearest three among 1,000 vectors. The local full gate passed
the projection and concurrency cases with 11 existing host/platform skips. These cases ran on both backends. Cold HTTP searches could use up the automatic 200 ms deadline. Explicit
search now has a configurable model allowance. Both backends passed three consecutive real HTTP restart trials. See the [test matrix](TEST_MATRIX.md)
and [setup](../integrations.md#atom-embeddings).

### Durable MCP raw capture

⚠️ Recall/write path change. Structured Codex tool results previously entered L0 with a user role,
and replay outside the latest 5,000 caller/session raws could create new evidence. The MCP now
applies the tool-result policy before storage and commits capture receipts with L0 on both SQL backends.
Both reported cases failed against 1.0.7 on SQLite. All 14 focused cases passed on the working revision,
including SQLite and dedicated PostgreSQL coverage of a service restart after 5,001 subsequent
deliveries, source-key conflicts, and a race between separate backend handles. See the [test matrix](TEST_MATRIX.md).
The changes are local pending review and release. Roll all writers for a space forward together.

### PostgreSQL lifecycle GC parity

- **Status:** Validated on `feature/pg-lifecycle-gc`; pending PR review against `develop`. Unreleased.
- **Problem and scenario:** `run_gc()` previously poked private SQLite attributes (`_conn`, `_ns`) and returned empty stats on PostgreSQL (D46-C / M6 gap). In addition, rejected-candidate and deprecated-atom passes fetched `ORDER BY created_at DESC LIMIT max_rows_per_pass` before filtering by decision/deprecation timestamps in Python, starving older expired rows whenever newer or active rows exceeded the per-pass cap.
- **Scope and acceptance:** Add bounded retention methods (`delete_rejected_candidates`, `delete_deprecated_atoms`, `delete_orphan_raw_events`) to `MemoryBackend`, `SqliteMemoryBackend`, `PostgresMemoryBackend`, and `Memory`, matching `delete_journal`. Route `run_gc()` through those methods while preserving safe no-op behavior for partial/custom backends without them. Issues #70 and #71 define the follow-up tree and Episode retention behavior below.
- **Approach and key files:** `storage/backends/__init__.py`, `storage/backends/sqlite.py`, `storage/backends/postgres.py`, `core.py`, `pipeline/lifecycle/gc.py`. SQL filtering orders eligible rows ascending by timestamp with `LIMIT` to eliminate starvation and avoid hydrating full rows. `delete_orphan_raw_events` runs a `LIMIT 1` index probe on `raw_events` before scanning references, avoiding SQLite full-table reference scans and PostgreSQL CTE JIT compilation overhead (~284 ms down to ~0.04 ms on a 50k-atom/50k-raw empty-expiration benchmark with default `jit=on`). PostgreSQL reference exclusion and deletion are strictly scoped by `namespace`.
- **Validation:** Verified against SQLite and dedicated PostgreSQL 16 via `TEST_POSTGRES_DSN=... make all RUN=".venv/bin/python -m"` (ruff, strict mypy, full pytest including `TestLifecycleGcParity` and `test_postgres_gc_isolates_namespaces`). Optional external-host suites (`octop_harness` middleware and `HERMES_SOURCE` E2E) skipped without those checkouts.
- [PR #69](https://github.com/TencentCloud/octop-memory/pull/69) supplies the shared lifecycle implementation.

### Episode evidence and deprecated tree leaves

⚠️ Recall/write path change. [#70](https://github.com/TencentCloud/octop-memory/issues/70) and
[#71](https://github.com/TencentCloud/octop-memory/issues/71) are implemented locally on the dual-backend GC from #69.
Expired raw events referenced only by an Episode were deleted. Archived atoms left visible or empty leaves.
Both SQL backends must retain the two forms of Episode evidence, unlink leaves on deprecation, and repair
legacy dangling leaves within the GC limit. See [the storage contract](PROJECT_MAP.md#data-and-writes).
The six new SQLite/PostgreSQL regression cases failed before the fix. After the change, the focused
GC, idle maintenance and deprecation selection passed all 49 cases with dedicated PostgreSQL 16 and SQLite.
The full gate on the #69-based fix passed Ruff, strict mypy and 1,769 tests with 11 optional/platform skips.
The local integration with develop at `585b4b2` passed all 50 selected tests, including the
#75 MCP session-filter regression. See [TEST_MATRIX](TEST_MATRIX.md).
Recovery of original text already deleted by older GC requires a backup.

### Codex memory setup prompt

⚠️ Recall/write path change. The external Codex hook can delegate review to a model authorized by Octop for its token. Verify both modes against the matching Octop build, including a read/write credential, same-turn evidence and pending candidate persistence.

Both review paths were exercised on the paired local deployment with an isolated space. A real Codex CLI review
and a delegated model each produced two pending candidates from one user turn with separate assertions and
quotes. A transient delegated request produced none. SQLite and PostgreSQL cover legacy single quotes, atomic
batch rejection, redelivery and proposal counts. Existing Codex chats with a cached tool schema need an MCP reload.

The Octop model panel reads the observed mode and last completed review for the selected space and terminal token.
Memory records accepted captures and completed reviews. For older hooks it can use matching turn evidence and the
saved Stop receipt. The status response contains timestamps, mode and model. The panel can show a saved Octop model
as pending while the terminal continues reviewing locally. The server tests cover SQLite and PostgreSQL.

Opt-in Codex hooks also pull the explicitly published mode from the configured Octop origin at Stop.
The Memory API verifies the live read/write token and returns its identity to Octop. The hook acknowledges the
published revision after storing it. See [terminal setup](../../plugins/harness/AI-SETUP.md).

- **⚠️ Recall/write path change** — The terminal installer registers native Codex `memory_get` and
  `memory_save`; recall now includes readable paths. The read-only mode exposes `memory_get` and skips
  transcript capture. Authentication uses the existing local credential file.
- **⚠️ Recall/write path change** — Opt-in Codex Stop continuation uses the current turn model for quote-backed,
  per-fact proposals. Both review modes skip temporary directives and questions, attach repeated evidence to the
  same fact, and supersede a confirmed value only on explicit changes. Uncertain conflicts require review. The token dialog lets the installer select Codex or standalone server extraction.
- The companion Octop dashboard worktree adds a Codex setup prompt to the token dialog. Its official
  installer URL requires the matching installer code before it can be used for a fresh installation.
- **Validation** — The Memory full gate passed on SQLite and dedicated PostgreSQL (1,714 passed, three
  optional skips). With an isolated responses provider and real Codex client, the installed Stop hook
  continued the original model turn, submitted one candidate over HTTP, and retained its raw evidence.
  Repeated submissions and continued Stop events produced no duplicate candidate or extra continuation.
  A second real Codex turn with a local test provider completed with no proposal and a verified Stop receipt.
  Setup now checks the installed server in the originating chat. The Stop prompt requests an empty
  final response after review, preserving the separate dashboard receipt.
  Overview shows the most recent Codex evidence separately from the previous server extraction.
  The live MCP catalog and hook trust were verified separately. Windows execution was not exercised.

### Standalone memory space isolation

- Local follow-up to [Memory PR #59](https://github.com/TencentCloud/octop-memory/pull/59), based on `c32e45a`.
- **⚠️ Recall/write path change** — The standalone server checks token scope changes in the control-store transaction and requires a registered space before MCP access. Registration and opening reject a shared SQLite table prefix in the same physical file, including file aliases and older configurations. PostgreSQL namespaces remain unique across the control store.
- Space registration resolves the configured database for both CLI and API callers. Repeating the same binding confirms it. A different target returns HTTP 409 and keeps the original registration. The paired [Octop PR](https://github.com/TencentCloud/Octop/pull/2887) still needs to stop token issuance on conflict.
- **⚠️ Recall/write path change** — Standalone MCP search defaults to durable atoms. Explicit `raw` uses the existing event search and returns readable paths. `memory_get` supports `start` and returns the excerpt as `content` for existing clients.
- **Validation** — `make all` passed against dedicated PostgreSQL 16 with 1,712 passed and 3 platform or optional-host skips. All 33 [standalone server checks](TEST_MATRIX.md#validation-by-change-scope) ran, including token rebinding on an older control database, configured CLI and API registration, same-ID retries and concurrent conflicts, file aliases, shared-file MCP isolation, per-installation revocation and paginated recall. All 14 terminal plugin tests passed. A temporary POSIX project received distinct Codex and Cursor configurations. Windows rendering was tested without running PowerShell.
- **⚠️ Recall/write path change** — Each installation receives its own space token. Usage, capture ownership and review attribution follow the token ID. Older shared or partially disabled credentials are retired on upgrade. The server ignores earlier secondary grants. Clients with Octop-only credentials need a new space token.
### Configurable memory extraction rules

⚠️ Recall/write path change. [Octop #2963](https://github.com/TencentCloud/Octop/issues/2963) adds optional keep and skip guidance to the Candidate and Episode prompts. The worktree based on `c951d7a` passed `make all` with a dedicated PostgreSQL database (1,663 passed, 12 skipped). The local Harness integration test captured both prompts through the real memory service. Package releases and consumer dependency updates are pending.

### Raw image search

- **Status** — Under review in [Memory PR #54](https://github.com/TencentCloud/octop-memory/pull/54) for [Octop #2989](https://github.com/TencentCloud/Octop/issues/2989).
- **⚠️ Recall/write path change** — Index and rank captions from raw events. Skip serialized image blocks and image-only placeholders before applying the result limit. Keep original records and virtual-path reads for evidence. Fresh stores initialize empty indexes. Existing stores require `db upgrade-index` during the deployment window.
  Raw recall returns an actionable pending status while capture, evidence reads, and automatic atom recall continue.
- **Validation** — `make all` with disposable PostgreSQL 16, the SQLite namespace-copy regression, and both GIN variants. On old stores created by `c66e353`, the actual Harness tool returned the upgrade hint with and without atom hits. Capture and original reads stayed available, and a live reader found old and pending-period captions after the CLI ran. The Harness tool, service and recall-boundary suites passed 101 cases against the proposed Memory source.
### Entity identity, lexical recall, and background review

⚠️ Recall/write path change on local branch `feat/entity-recall-dreaming`, based on `c66e353`.
Typed writes and promotion retain ambiguous identity for review. The prompt pipeline combines entity-scoped and global topical evidence.
A bounded background audit records legacy assignment and alias evidence. See ADR-046 and [retrieval risks](KNOWN_RISKS.md#retrieval-quality-and-validation).

The frozen 115-atom replay contains 26 answerable and six unanswerable questions. On SQLite, hit@5 rose from 15 to 23, first hits from 13 to 22, and unwanted injections fell from five to one. Among 22 project-specific questions, five previously included a fact from an unrelated project and none do now. On dedicated PostgreSQL the same replay went from five to 23 hit@5, three to 22 first hits, four to one unwanted injections, and zero to zero questions with unrelated project facts. Both new backends retrieve both relationship facts held by a person. At revision `4bb9a69` the remaining unwanted injection supplied a signatory for a telephone question. These are retrieval measurements on synthetic atoms. Production behavior and large-database latency remain unmeasured.

The full library gate passed with real PostgreSQL (1,638 passed, 12 skipped). The three Harness service, middleware and prompt replay suites passed all 96 cases against the local memory source with the dedicated PostgreSQL database. The ten-project same-field control retained 10/10 first hits before and after on SQLite.

In [octop-memory-eval](https://github.com/Bosheng0422/octop-memory-eval), reproduce per-question results with `python -m evals.recall.entity_cases` and the PostgreSQL variant in [TEST_MATRIX](TEST_MATRIX.md#validation-by-change-scope).

### Paraphrases and answer-field evidence

⚠️ Recall/write path change. The baseline is the entity-aware dual retriever at `4bb9a69`. Atom candidate collection expands recognized topic/field pairs in the existing lexical queries. A precursor to this change missed an old PostgreSQL fact among 1,171 atoms because fragments of an already recognized compound crowded the top results. Keeping that subject whole recovered the fact. Contact lookups bind a labeled value to the requested role. Extractor v2.5 can index up to three additional topic phrases without an extra model call. Old atoms participate immediately through query expansion.

On the frozen 115-atom replay, both backends moved from 23/26 to 26/26 hit@5 and from 22/26 to 25/26 first hits. Unwanted injection went from 1/6 to 0/6. Neither version injected an unrelated project in the 22 targeted questions. At 1,171 atoms both new backends also achieved 26/26 first hits. The separate 13-question general SQLite suite retained precision 0.808 and MRR 0.846. The frozen corpus has legacy index keys throughout. Generated phrases were exercised separately with a deterministic extractor response.

Each version, corpus and backend received 512 timed public recall calls with warm storage and no result cache. On 115 atoms SQLite P50/P95 in milliseconds moved from 1.98/5.59 to 2.07/4.86, and PostgreSQL from 2.10/4.80 to 2.14/3.66. The four previously failing questions had median times of 1.98→2.69 ms on SQLite and 2.46→2.54 ms on PostgreSQL. On 19 atoms SQLite P95 increased from 1.95 to 4.32 ms. These are single-client local measurements. See [TEST_MATRIX](TEST_MATRIX.md#validation-by-change-scope) for replay commands.

The library gate passed with the dedicated PG instance (1,646 passed, 12 skipped). All 14 focused entity and lexical field parity cases ran, including every PG variant. The three Harness integration suites passed all 96 cases. The separate ten-project same-field SQLite control retained 10/10 first hits.

### Completed-thread checkpoint retention

- **Status:** Rebased onto `origin/develop` (`0a1cb2f`) on `feat/completed-thread-keep-one`.
- **Behavior:** A host `completed_latest` policy passes `keep_last=1` without `keep_days`. The library `keep_last` / `keep_days` union is unchanged. Task subgraphs can be removed only when every namespace segment is task-scoped, the newest root is a finished reply, and no child head is newer or still has pending writes. Persistent or unknown namespaces skip the thread. A non-message delta channel or unknown format keeps the ancestors required to restore it; those fields are not dropped. SQLite snapshots message boundaries even when task subgraphs exist.
- **Read path:** `read_checkpoint_messages` returns a concrete list, unwraps `_DeltaSnapshot`, or replays with the caller-supplied messages channel. Decode failure raises `CheckpointMessageError`.
- **⚠️ Recall/write path change:** none for memory recall, extraction, or promotion. Checkpoint maintenance and history reconstruction are the affected paths.

### Coordinated PostgreSQL maintenance

- **Status:** Local implementation for the user's requested PG scheduled retention and Octop maintenance buttons;
  not pushed or released. Builds on `d948383` and the checkpoint retention work below.
- **Scope:** Memory owns generic coordination and thread-scoped backup; Harness guards full graph operations;
  Octop owns verified thread enumeration, scheduling, user authorization and the maintenance UI.
- **⚠️ Recall/write path change:** New `Memory.checkpoint_activity` / `acheckpoint_activity` / `checkpoint_maintenance` context managers
  coordinate PostgreSQL advisory guards spanning reads through final writes. Async scope tokens on both backends
  drain accepted saver I/O and reject late inherited writes. SQLite uses an in-process shared/exclusive gate plus a
  reference-counted sidecar file lock for other processes that call the same API. Writers that skip the lease,
  including older Memory releases and raw saver calls, are not detected; automatic pruning is not safe for them.
  Memory recall, extraction and promotion remain unchanged. `backup_postgres_checkpoints(..., thread_id=...)`
  excludes other threads from every saver table.
- **Acceptance:** Independent PG sessions must exclude maintenance during execution; nested and multiworker guards
  must release correctly without occupying saver connections. Backups must restore the target thread and leave
  other threads unchanged. Custom saver search paths must select distinct guards. Short per-I/O transaction guards
  must fence stale graph reads/writes when the activity session disconnects. Maintenance connection loss must abort
  backup/apply, and cancellation must drain accepted I/O while rejecting inherited late child writes on both backends.
  Final checkpoint/checkpointer/architecture/documentation checks passed 119 cases on dedicated PostgreSQL 16
  and SQLite, followed by the completed-worker drain regression. `make all RUN="uv run python -m"` passed formatting,
  lint, strict mypy (117 source files), and 1,688 tests; 3 optional Hermes/Linux cases skipped, no relevant PG skips.
  Companion Harness focused checks passed 178 cases, including real SQLite/PG final-flush cancellation and forks.
- **Limits:** Every writer must participate; old hosts and direct saver access still require an offline window.
  Activity uses one extra shared session per process/configuration while active; maintenance uses a separate session.
  Release Memory before adopting the APIs in Harness/Octop. Wiki Development-Status and Development-Status-zh
  remain pending because the user explicitly requested local review without pushing.

### Checkpoint retention

- **Status:** Dependency-preserving SQLite retention shipped in 1.0.4 ([#43](https://github.com/TencentCloud/octop-memory/pull/43)).
  Boundary snapshots and scoped PostgreSQL retention merged in [#49](https://github.com/TencentCloud/octop-memory/pull/49)
  at `c9c551f`, but have not shipped. The follow-up fixes on `fix/checkpoint-retention-review` are local review work.
  Companion [Harness #262](https://github.com/TencentCloud/octop-harness/pull/262) remains unmerged.
- **Problem:** Historical PG forks can reuse integer blob keys and reload a main-branch file value. SQLite's explicit
  subgraph removal can delete persistent state. PG inspection, reclamation and backup can target a different schema
  from the saver. Completed task subgraphs stored as DeltaChannel snapshots can be incorrectly retained.
- **⚠️ Recall/write path change:** PG checkpoint writes now delegate version generation to the native saver. The
  compatibility adapter normalizes legacy integers for graph comparisons and keeps the original blob keys on disk.
  Both backends retain persistent and unknown subgraph streams; explicit task-subgraph cleanup checks a stored or
  replayed final reply. PG maintenance resolves the saver tables using the same connection options. Atom recall,
  capture, extraction and promotion are unchanged.
- **Scope and acceptance:** Compare restored state, historical fork continuation, pending approvals, preview/apply
  counts, cross-agent isolation and backup restoration on SQLite and real dedicated PG. An integer-version upgrade
  must preserve both the historical main branch and the new fork. SQLite force must not bypass persistent-subgraph
  protection. A restore session with a different search path must still populate the intended schema.
- **Consumer contract:** Harness supplies the graph's messages reducer for scheduled SQLite root-thread pruning.
  Its PG tick returns before calling any Memory pruner, including released 1.0.4. PG apply requires a verified
  thread ID and `offline=True` after execution, resumes and forks are paused across every host. That base fix introduced no automated
  ownership discovery or cross-host pause; the coordinated host contract above adds guarded online maintenance. Ordinary VACUUM enables reuse; VACUUM FULL needs a
  separate maintenance window. All writers of a shared PG store must upgrade together before writing native versions.
- **Validation:** Both repositories passed `make all` using the same Python 3.12 environment, actual local sources,
  and separate dedicated PostgreSQL 16 databases. Memory passed 1,663 tests with 3 optional cases skipped;
  all 15 retention cases ran. Focused storage/checkpoint tests passed 124 cases; real Harness durability,
  pruning and backup tests passed 46. Harness with released Memory 1.0.4 passed 27 compatibility cases.
  LangGraph 1.2.20, deepagents 0.7.35 and langgraph-checkpoint-postgres 3.1.0 were loaded. A four-turn
  real-Harness comparison (including 3-tool and 28-tool turns) produced 370 checkpoints / 544 writes in
  async mode versus 5 / 24 in exit mode on each backend, with identical states, model inputs and history.
  These are synthetic row counts, not production disk-reclamation measurements.
- **Remaining delivery:** Review and merge the local fixes, release Memory, then adopt the compatible Memory API
  with Harness #262 and release its consumers. [Octop #2960](https://github.com/TencentCloud/Octop/pull/2960) merged
  report-only PG orphan handling into develop, but its schema-reporting follow-up is separate from this change.
  No production database has been pruned. Publishing is outside this local-only review.
- **Wiki pending:** Development-Status and Development-Status-zh need these source/status updates when publishing
  is authorized; the current request explicitly prohibits pushing.

### Atom-only automatic recall

- **Status:** [PR #41](https://github.com/TencentCloud/octop-memory/pull/41) merged into develop as e43ca72; not in released v1.0.3. Publishing is outside this delivery. Historical validation below belongs to that PR.
- **Problem:** Raw-only matches can inject ordinary conversation; page summaries also bypass canonical-atom selection.
- **Scope and acceptance:** Automatic Service/pipeline/Hermes/OpenClaw prefetch uses canonical atoms only, including optional vector atom hits. No matching atoms returns empty. Explicit tools retain multi-source/raw access; no model calls, schema changes, extraction changes, or historical deletion.
- **Recall/write path change:** Source selection for automatic prompt injection changes; existing promoted facts and writes are unchanged. Cache separates source modes.
- **Key files:** `pipeline/recall/__init__.py`, `application/runtime.py`, OpenClaw prefetch/prompt builder; ADR-044 and PROJECT_MAP document source boundaries.
- **Validation:** `make all RUN='.venv/bin/python -m'` with dedicated PostgreSQL 16: format/lint/strict mypy pass, 1608 tests pass, 12 optional host cases skip. Focused Service/recall/retention/manual/Hermes/bridge/backend tests: 402 pass, 8 optional Harness cases skip. `pytest tests/test_backend_parity.py -k AtomOnlyRecall -q -rs` runs all 12 SQLite/real-PG cases without skips, including host-file exclusion. OpenClaw `npm test` passes 69 cases; `npm run typecheck` and `npm run build` pass.
- **Consumer verification:** Load current memory source (base d9170b5 plus this change) with actual Harness source 2fef395. Dedicated `AtomOnlyRecall or HarnessManualReview` cases: 20 pass, no skips, covering both backends; host Service/tools/recall-replay suites: 66 pass, no skips. The ordinary full gate's missing-Harness cases are thus covered separately. Four real-Hermes E2E cases remain unexecuted without a Hermes installation; real OpenClaw host hooks are not exercised by plugin tests.
- **Continuation:** PR #41 awaits a future release/adoption; relevance admission, independent durable-value screening, and negative-query evaluation remain deferred development plans. Keep the GitHub Wiki development-status pages aligned with changes to these issues and plans.

### Recall token-coverage admission floor

[PR #56](https://github.com/TencentCloud/octop-memory/pull/56) adds an opt-in lexical admission threshold. A matching word or phrase can admit a candidate whose remaining content is irrelevant. Increasing the threshold can also drop a useful paraphrase.

- **⚠️ Recall/write path change** — The follow-up checks coverage in `pipeline/recall/multi_source.py` before evidence deduplication, raw fallback, entity caps, and near-duplicate suppression. A single resolved owner satisfies the project name, and literal numbers count toward coverage. The default is zero. Thread cache keys include the requested result limit and the effective threshold.
- **Verification** — The server test sends authenticated atom searches with the threshold disabled and enabled. Cached calls are compared with fresh calls in both directions and between positive thresholds. The lexical parity suite exercises actual SQLite and PostgreSQL reads independently of scheduling latency. Production per-source deadlines have separate tests.
- **Local acceptance** — The library and harness suites passed on SQLite and dedicated PostgreSQL 16. The paired host replay used the same questions, corpus and result limit at multiple thresholds and restored its original configuration. Select a threshold using judged useful and irrelevant hits on the intended workload.
- The [memory configuration reference](PROJECT_MAP.md#memory-configuration) identifies which callers read the threshold and which supply their own limits. The documentation checks, architecture checks, threshold regression suite, and standalone MCP threshold test passed.
- **Follow-up verification** — Shared SQLite/PostgreSQL cases cover both cache request orders, scoped queries, numeric terms, and eligible raw fallback. Read-only searches through the local gateway reached isolated spaces on both backends at floors `0`, `0.05`, and `1`. Ordinary requests continued to use the original service. Dedicated tests exercise the thread cache because standalone MCP searches do not take a thread ID.

### Pre-1.0 PostgreSQL schema recovery

- **Status:** [PR #48](https://github.com/TencentCloud/octop-memory/pull/48) merged into develop as `50127ac`.
- **Problem:** 0.9.6 to 0.9.11 stored shared tables in PG schema `harness_memory`; 1.0.0 switched to `octop_memory` without moving rows, so upgraded PG users lost long-term memory (checkpoints on `public` are unaffected).
- **Scope and acceptance:** Empty namespaces copy automatically on open, in an explicit transaction, with a marker; non-empty ones are reported by `Memory.legacy_schema_status()` and merged only through `Memory.merge_legacy_schema()` (dry run by default, one transaction, key conflicts skipped; an exact preview with `blocked` nodes stops it; deferrable unique constraints make it `unsupported`). Every purge records a `purged` marker so old rows never return, even if the role could not see them. Markers are read before the legacy tables. `harness_memory` is never modified. Per-namespace advisory lock; the automatic copy bounds every lock wait to 5 s and retries on the next open, while a host-called merge keeps the caller's lock_timeout. Namespaces named `harness_memory`/`octop_memory` migrate like any other. SQLite reports unsupported and rejects merge.
- **⚠️ Recall/write path change:** Opening a PG namespace can add rows to all eleven namespace tables and its `{ns}:` meta keys, which then participate in recall and extraction cursors. Startup DDL now creates only missing indexes, so uncommitted writes elsewhere no longer stall other agents' startup.
- **Key files:** `storage/backends/postgres_legacy.py`, `postgres.py` (`_ensure_index`, `_migrate_pre_rename_schema`, `purge_namespace`, guard in `_migrate_legacy_schema`), `core.py`; `tests/test_postgres_legacy_schema.py`; integration guides (EN/CN).
- **Validation:** With dedicated PostgreSQL 16, `make all RUN='uv run --no-sync'` and two subsequent `make test` runs each passed 1621 tests with 12 optional skips. All 27 legacy-schema tests ran (26 temporary PG databases, 1 SQLite). A template copy of a real 0.9.x database migrated 217 rows. Coverage from a failing full run showed the atom timeout branch. Injecting 100 ms into the third SQLite atom query reproduced the same failed assertion in the original test. The updated test keeps real SQLite and policy assertions with a fixed elapsed clock and synchronous source calls, and passes with the same injected delay. Production budgets and deadline tests are unchanged. The cause of the intermittent delay and its association with this branch remain unconfirmed.
- **Continuation:** Hosts add a status/merge entry (Octop storage page and CLI).

### Explicit remember classification

- **Status:** Validated on `fix/manual-memory-kind` in memory and Harness; pending PR review against develop. Unreleased.
- **Problem / acceptance:** Explicit remember saves hardcoded Fact even for preferences, decisions and tasks. Add optional caller-selected kind, preserve all four types through the real tool/Service/store chain and dashboard filtering/statistics without an extra classifier call. Legacy omission remains Fact; no historical reclassification, schema migration, reminder scheduling, or changes to extraction/recall algorithms.
- **⚠️ Recall/write path change:** Manual L0 evidence → Candidate.candidate_type → canonical Atom; type is independent of entity/topic. Invalid/conflict kinds reject before writes. Preserve user protection, rollback and asynchronous review callbacks. See ADR-045.
- **Key files / consumers:** `core.py`, `service.py`, dual-backend tests; companion Harness `builtin/tools/memory_tools.py` and `memory/policy.py`. Octop already reads Candidate type for display; no UI/schema edits. Install/release the memory API before adopting typed saves in a released host; old libraries explicitly reject typed tool saves and retain legacy Fact saves.
- **Validation:** New regressions failed before implementation (8 SQLite write failures and 10 tool/policy failures). Focused real-source Harness tests: 83 passed; dedicated SQLite/PostgreSQL `-k ManualMemoryKind`: 22 passed, no skips. `TEST_POSTGRES_DSN=<dedicated-test-db> make all RUN='.venv/bin/python -m'`: memory 1640 passed, 4 environment/optional cases skipped, strict mypy/ruff clean. Harness `make all RUN='.venv/bin/python -m'`: 1989 passed, 28 optional/environment skips, mypy/ruff clean. Both environments load changed memory source based on e43ca72 and changed Harness source based on 33b6d02, not an old installed library. No classification or PostgreSQL cases skip; actual conversation-model type-choice quality is not independently evaluated by these deterministic tests.
- **Continuation:** Create linked English-title PRs into develop, synchronize bilingual GitHub Wiki development status and the workbench. Supporting dependency version is deferred until the library release exists; do not publish either package in this task.


## Evidence ranking and replay clocks

- **Task / status:** Validated locally, pending review. ⚠️ Recall/write path change affecting prompt Atom retrieval, optional semantic candidates, explicit dialogue verification, extraction inputs and source policy.
- **Problem:** Time expressions in historical questions can anchor to the machine clock. Filler terms compete with subject words. Semantic-only items begin after the entire lexical pool, even when it is empty. Duplicate candidates can consume an entity's quota.
- **Scope:** Improve the standalone library with and without a vector index. Preserve the active Atom boundary, the raw policy, typed names and tolerance of optional provider failure. Keep existing storage and host configuration compatible.
- **Acceptance:** Check exact source coverage on paired frozen histories at the same K and budget, unrelated/ambiguous queries, timestamps, abstentions, latency and integration behavior. Keep retrieval metrics separate from generated answers. Run focused tests and the complete gate on isolated SQLite and PostgreSQL.
- **Assumptions:** A supplied replay clock describes when the user asked. The caller supplies the history visible at that instant. Name similarity alone never establishes identity.
- **Implementation:** See ADR-057 through ADR-060. `service.py` exposes optional clock, participant and owner-cap inputs. `pipeline/recall` scopes evidence before independent rank fusion, bounded reads and joint budget selection. Built-in SQL stores batch-check cited event policy and persist scoped exact-statement cutoffs with raw capture. No schema migration. `application/runtime`, extractor and episode paths filter control turns without losing durable progress. `storage/vector` adds explicit offline ONNX, and guards new and existing projections. Active automatic recall still excludes page, raw and episode layers. Standard tool search remains multi-source. A deliberate `corpus="evidence"` request checks storage and raw policy and retrieves source quotations with speaker roles. Pass current thread and session IDs to exclude them. Scope and field checks apply to automatic prompt evidence. Both backends bound repeated lexical work without rebuilding the index.
- **Follow-ups and owner migration:** Project switches and multi-owner labels build on work from the recall UX branch. Raw evidence paths now round-trip external transcript keys. A repeated question after a merge previously kept the old owner in both SQLite and PostgreSQL. The recall cache now rechecks ownership and bypasses comparisons. Merge rollback covers the journal and counters. After commit, repair Chroma owners and remove duplicates. Local providers share an immutable CPU graph. A delayed assistant reply now rechecks withdrawals on previously processed parent turns before incremental extraction.
- **Validation:** With a dedicated local PostgreSQL DSN, `make all` passed (2,104 passed, 11 skipped). `pytest tests/test_backend_parity.py::TestHarnessManualReview -q -rs` passed all eight optional cases with the host dependencies available separately. Live Hermes sources and Linux file-descriptor checks were unavailable. `pytest tests/test_agent_docs.py tests/test_architecture_boundaries.py -q` passed. In the OpenClaw plugin, `npm test` (69), `npm run typecheck` and `npm run build` passed. With a local package override, Harness memory tests (262), Octop memory units (132), integration tests (29) and PostgreSQL host tests (6) passed. The companion Harness tool change is separate. No consumer version pin changed.
- **Continuation:** Keep testing unseen projects, omitted scopes and wrong-property matches. A related snippet is not proof of answerability. Inspect large namespaces for query timeouts. `python -m evals.recall.run` labels “last week” as a rolling seven days. This conflicts with the previous Monday–Sunday interpretation and costs one of 13 questions in a Thursday run. Check both windows independently. Keep the original score visible. No historical speaker rewrite, hosted model rollout, remote answer-quality check, package release or deployment.

### Follow-up on evidence boundaries and diagnosis (local candidate)

- **Problem:** An assistant-only source, a cached search or an old link could surface a withdrawn statement. Unknown projects could inherit the previous field. An encoding timeout looked like an ordinary miss.
- **Acceptance:** Both SQL backends must recheck explicit Atom and raw tool reads, including paths issued earlier. Later statements and low-level archive reads remain available. Identifier switches clear thread focus. Optional timing and query length limits preserve return shapes and document vectors.
- **Scope and assumptions:** ⚠️ Recall/write path change. `domain/retention.py`, `application/runtime.py`, `pipeline/recall`, `core.py` and `storage/vector` check origins, named fields, active Atoms, raw dialogue, ties and stage deadlines. See ADR-061. Host files, existing summaries and archive retention are outside this read filter. No migration or erasure.
- **Validation:** The new old-link assertions reproduced on both SQLite quote variants before the fix. With a dedicated PostgreSQL DSN, `pytest -q tests/test_backend_parity.py::TestHistoryEvidence tests/test_managed_embeddings.py tests/test_recall_quality.py tests/test_local_onnx.py tests/test_vector_chroma.py` passed 166 tests. The expanded workplace regression checks include project switches, unrelated sites and requests for missing fields. Documentation and architecture checks passed 65 tests. `make all` passed on SQLite and a dedicated local PostgreSQL database with 2,146 passes and 11 skips (8 optional Harness, 2 live Hermes, 1 Linux descriptor check), strict mypy on 143 files and 88% coverage. A Starlette warning remains.
- **Combined tree:** On the separate local integration of the recall UX work and ADR-061, `pytest -q tests/test_backend_parity.py::TestHistoryEvidence tests/test_managed_embeddings.py tests/test_recall_quality.py tests/test_local_onnx.py tests/test_vector_chroma.py tests/test_agent_docs.py tests/test_architecture_boundaries.py` passed all 231 cases. `make all` passed with 2,256 passes, 11 skips and 88% coverage. Strict mypy checked 145 files. A separate three-case withdrawal probe verified the automatic, explicit, cache, and old-link boundaries. These results describe local sources.
- **Continuation:** Review tool path compatibility. Recheck end-to-end timings and answer quality independently of source coverage. No deployment.

### Explicit archive checks on long browser observations (local candidate)

- **Problem:** A small control may appear deep in a long captured page. An unrelated site with similar navigation can displace it, while unrestricted reads can return an entire document.
- **Scope and acceptance:** ⚠️ Recall/write path change. Only explicit lookup over existing eligible dialogue. Keep automatic Atom sources, capture and model calls unchanged. Check the site and active conversation, retrieve a verbatim passage when supported, and verify the returned Markdown range. Recheck literal MCP raw search against withdrawal policy. No browser actions or schema changes.
- **Implementation:** See ADR-062, `pipeline/recall/observations.py`, `evidence.py`, `application/runtime.py`, `domain/raw_search.py` and `server/mcp.py`. The shared text projection skips line scanning only when no image marker is possible.
- **Validation:** With the dedicated local PostgreSQL DSN, `pytest -q tests/test_backend_parity.py::TestHistoryEvidence tests/test_server.py::test_mcp_search_corpora_and_paginated_get tests/test_recall_quality.py tests/test_fts_cjk.py tests/test_recall_pipeline.py tests/test_agent_docs.py tests/test_architecture_boundaries.py` passed 229 checks. The printed range indexes the rendered Markdown including its front matter. `make all` passed with 2,164 passes, 11 skips, one Starlette warning and 88% coverage. Strict mypy checked 144 source files. On 422 archived application questions, explicit lookup produced 2,027 screen ranges. Each led back to its own source. This is a local quotation test with two histories. In the local integration with the draft recall workflow, the same 229 focused checks passed. `make all` passed with 2,274 passes and 11 skips, strict mypy on 146 files and 88% coverage.
- **Continuation:** Compare both new and existing history retrieval independently from prompt recall. The site detector is heuristic. No saved screen proves a user choice or the current application state.

### English word forms (om-228)

- **Status:** Local review. A saved statement about someone who “watches” a series did not match a question using “watch”.
- **Scope:** `relevance._forms` uses the same bounded expansion for gathering and scoring. Add the regular `-es` endings only. Keep identifiers literal. No writes, schema changes or configuration.
- **Validation:** All seven new cases failed on the previous code. With a dedicated local PostgreSQL DSN, `pytest -q tests/test_recall_quality.py tests/test_backend_parity.py::TestRecallQuality tests/test_recall_pipeline.py tests/test_agent_docs.py tests/test_architecture_boundaries.py` passed 259 checks. `make all` passed with 2,171 passes, 11 skips, one Starlette warning and 88% coverage. Strict mypy checked 144 source files.
- **Joined validation:** The same focused set passed 259 checks here. `make all` passed with 2,281 passes, 11 skips, one Starlette warning and 88% coverage. Strict mypy checked 146 files. In four configurations across 2,027 prompts the two trees returned identical IDs and rendered text on the cached-vector replay.
- **Continuation:** These variants are approximate. During concurrent tests, one vector run missed the first follow-up and one Harness workflow missed its initial request. Both passed unchanged on repeat. Five new processes per mode matched each of 46 expected sets and seven fresh workflow probes passed. No stage timeout appeared in the instrumented repeats. The first misses lack a trace, so the cause is unresolved.

## Task template

- **Task / status / links:** Needs clarification → Ready → In progress → Awaiting validation → Complete; name any blocker.
- **Problem and scenario:** Actual/expected bug behavior and minimal reproduction, or users, scenario, and desired result.
- **Scope and acceptance:** Included/excluded work, verifiable criteria, compatibility, and data effects.
- **Questions / assumptions:** Separate confirmed facts from unresolved issues; never record an unanswered question as confirmed.
- **Approach and key files:** Minimal implementation, affected call chain, and links to DECISIONS for important tradeoffs.
- **Validation:** Exact commands, actual results, failures/skips/uncovered cases, and sanitized evidence when needed.
- **Continuation:** Current progress, unresolved risks, next steps, and whether affected documents are aligned.
