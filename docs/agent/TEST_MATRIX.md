# TEST_MATRIX.md

Select focused validation by change scope; the commit gate is `make all`.
Record actual code-task results in [HANDOFF](HANDOFF.md), not dated test-count baselines.

For adaptive tool retrieval, run `pytest tests/test_backend_parity.py tests/test_migration_rename_preview.py -k 'adaptive or window or diary or rename'` on both databases. Exercise current-session exclusion, source withdrawal, overlapping text, index backfill, deletion, namespace copy and automatic prompt isolation. Check that general searches never query the diary, even for personal questions, and that general path lookup rejects Episode paths. Verify that eligible original messages and dedicated diary readers still work.

For a multi-part query, put one answer near the end of a long event and the other in a short message.
Check both answers in the first 200 characters of the returned excerpts, reverse their order
and repeat with two long events. A question repeated in a transcript should not prevent a lookup.
Check that a shared event appears only once, hidden sources stay excluded and the result limit holds.
Compare coverage per question and latency under the same time, result and token budgets.

## Basic checks

Run from the repository root with Python 3.12+. Install the dev group through `make install` first.

```bash
# Documentation: layout contracts, public text, local links, import boundaries.
uv run pytest tests/test_agent_docs.py tests/test_architecture_boundaries.py -q
# Code work and pre-commit full gate; format rewrites files.
make all
```

Include new documents in `test_agent_docs.py`'s PUBLIC_FILES/directory contracts and, if distributed,
the `pyproject.toml` sdist allowlist. Maintainer documents use English; user READMEs/integration guides have
English/Chinese versions. Layout/link tests do not validate behavior or heading anchors; check those against source and navigation separately.

## Validation by change scope

Run general benchmarks and interactive examples from [octop-memory-eval](https://github.com/Bosheng0422/octop-memory-eval) with this checkout’s `src`
on `PYTHONPATH`. The evaluation repository owns the runner tests and report format.
All other commands here run in the Memory checkout. The local negative-case fixture remains
available as `python -m evals.recall.negative_cases`.

For panel-controlled Codex extraction, run `plugins/harness/tests/test_codex_install.py` and
`tests/test_server.py`. Check the companion Octop terminal configuration endpoint and dashboard tests for
credential isolation, draft versus published choices, version acknowledgements and actual review receipts.

| Change | Focused commands and assertions |
|---|---|
| Package / host naming | `uv run pytest tests/test_cli_entry.py tests/test_cli_config.py tests/test_bridge_server.py tests/test_hermes_adapter.py tests/test_hermes_install.py -q`; `uv build`; in `plugins/openclaw/octopmemory/`, run `npm test`, `npm run typecheck`, `npm run build` |
| Standalone HTTP MCP | `uv run pytest tests/test_server.py -q -rs` with dedicated `TEST_POSTGRES_DSN`. Cover scoped and global admin sessions, independent client revocation, legacy shared credentials, single-space binding before and after a move, including an older control database with a secondary grant, configured defaults and explicit overrides in the API and CLI, repeated and concurrent bindings for the same ID, equivalent PostgreSQL DSNs, SQLite file aliases and table-prefix collisions, configured and legacy spaces, PostgreSQL namespaces, MCP write and recall isolation, search modes and paginated reads on both backends. |
| Documentation / import boundaries | `uv run pytest tests/test_agent_docs.py tests/test_architecture_boundaries.py -q` |
| Host-file globs / Windows paths | `uv run pytest tests/test_bridge_host_files.py tests/test_portable_sources.py -q`; PureWindowsPath cases reject rooted/drive-relative/UNC paths on any platform; portable fixtures isolate home expansion through Path.parts |
| Memory / Runtime | `uv run pytest tests/test_core.py tests/test_service.py -q` |
| Explicit-save classification | `pytest tests/test_backend_parity.py -k ManualMemoryKind -q -rs` with dedicated PG: all four kinds, legacy Fact defaults, independent entity/topic, source evidence, scheduler notification, dashboard kind/filter/stats, rejected input without partial writes, rollback and unchanged historical Fact. In the changed Harness source run `tests/test_memory_tools.py`, `tests/test_memory_service_integration.py`, and `tests/test_memory_recall_boundary.py` with the changed memory source; assert enum schema, English/Chinese policy, zero classifier calls and explicit upgrade failure for old memory libraries. |
| Recall | `uv run pytest tests/test_recall_pipeline.py tests/test_recall_multi_source.py tests/test_recall_risk_fixes.py -q` |
| Coverage admission and cache limits | `uv run pytest tests/test_backend_parity.py -k TestRecallAdmission -q -rs` with dedicated PostgreSQL. Exercise both backends for entity caps, near-duplicates, independent and cited raw fallback, exclusion of current-session evidence, names and aliases, numeric ports, and warm versus fresh caches in both limit orders. Through MCP, compare `atom` and `all` requests in an isolated space. |
| MCP capture | `pytest tests/test_server.py tests/test_backend_parity.py plugins/harness/tests/test_ingest.py -k 'capture_receipts or capture_retry or capture_filters_legacy or opted_in_tool_result or parser_classifies_native' -rs` with dedicated PostgreSQL. Cover both backends, 5,001 later deliveries, restart, legacy role/ID compatibility, scoped keys, concurrent writers, rollback and deletion. |
| Raw image search | `uv run pytest tests/test_backend_parity.py tests/test_fts_cjk.py tests/test_postgres_legacy_schema.py -k 'raw_image_search or legacy_raw_index or raw_search_index_upgrade or test_v1_database' -q -rs` with dedicated PG. Verify captions match before the result limit, image payloads and placeholders cannot match, and path reads and old rows retain their original evidence. Exercise capture and partial tool search while pending, rollback/retry, idempotent CLI upgrades, and visibility from already-open readers on both stores. |
| Paraphrases, fields and latency | `pytest tests/test_backend_parity.py -k LexicalFieldRecall -q -rs` on SQLite and dedicated real PG. Covers role/field negatives, positive contacts, cross-owner evidence, distractors above the pool cap, extracted keys and edits. Replay frozen questions with `python -m evals.recall.entity_cases --extra-per-project 0 32 384 --timing-runs 8`, optionally adding `--dsn "$TEST_POSTGRES_DSN"`. Run before/after/after/before sequentially, keep default deadlines, exclude seeding and one warmup sweep per run. |
| Person roles and topic upgrade | Run `pytest -q tests/test_backend_parity.py::TestPersonAndTopic tests/test_topic_storage.py tests/test_phase1_portable.py tests/test_person_role_pipeline.py tests/test_runtime_error_retention.py` with a disposable PostgreSQL database. Check v3 to v4, historical IDs, retag then reopen, topic comparisons, redaction, assistant-only sessions, review, pack/adopt and namespace isolation. Recheck a v3 producer and reader on a temporary copy. |
| Account and Person boundaries | With a dedicated PG database run `pytest -q -rs tests/test_account_reconciliation.py tests/test_person_field_scope.py tests/test_person_followup.py tests/test_backend_parity.py::TestEntityIdentityAndRecall tests/test_extractor.py`. Verify review, approval, stale fallback, identity conflict, mixed contact fields and thread boundaries. |
| Entity identity, dual retrieval and background audit | `pytest tests/test_backend_parity.py -k EntityIdentityAndRecall -q -rs` with dedicated PG. Use `en_US.UTF-8` libc collation to reproduce the regression where the audit missed `Hermes2` when reviewing `Hermes`. Check same-name types, unresolved aliases, long names, cited cross-entity facts and an idempotent review cursor. `python -m evals.recall.entity_cases` repeats the frozen 19/115-atom suites. Add `--dsn "$TEST_POSTGRES_DSN"` for dedicated PG. Compare top-1, top-5, off-project hits and unwanted injection per question. |
| English term expansion | Run `uv run pytest -q tests/test_recall_quality.py -k "sibilant or terms_are_bounded"`. Check both directions of regular `-es` endings and identifiers under the term limit. |
| Automatic relevance and withdrawal controls | Run `uv run pytest -q -rs tests/test_recall_quality.py tests/test_backend_parity.py::TestRecallQuality tests/test_extractor.py tests/test_bilingual_recall_eval.py` on both stores. Include same-name cache separation, scoped timestamps, relationship queries, exact IDs, missed-budget candidates, receipt rollback and delayed extraction. |
| Explicit dialogue and lexical scope | Run `uv run pytest -q -rs tests/test_recall_quality.py tests/test_backend_parity.py::TestHistoryEvidence tests/test_backend_parity.py::TestRecallQuality tests/test_server.py` with an isolated PG DSN. Check exact handles, older evidence, mixed-script terms, session exclusion, policy gates and path readback. Inspect timeouts independently of hit counts. |
| Ownership changes and follow-ups | Run `uv run pytest -q -rs tests/test_backend_parity.py::TestRecallQuality tests/test_managed_embeddings.py tests/test_local_onnx.py` with both SQL backends and Chroma. Check thread switches, labels and budget, partial IDs, assistant reply provenance, duplicate-only moves, rollback, cache and post-commit owner repair. Exercise concurrent isolated local ONNX providers separately. |
| Screen evidence | Run `uv run pytest -q tests/test_backend_parity.py::TestHistoryEvidence tests/test_server.py::test_mcp_search_corpora_and_paginated_get tests/test_recall_quality.py` with PostgreSQL. Include same-name controls across applications, site switches, ordinary notes, dialogue, withdrawal, readback line bounds, image exclusion and the unchanged automatic Atom boundary. |
| Withdrawal across tool paths | Run `uv run pytest -q tests/test_backend_parity.py::TestHistoryEvidence` on both backends. Warm the cache, keep raw and Atom links, withdraw in another session, confirm the old links fail before slicing, then check an unrelated user, a later restatement and audit reads. |
| Optional recall diagnostics | Run `uv run pytest -q tests/test_recall_quality.py tests/test_local_onnx.py tests/test_vector_chroma.py`. Verify checkpoint reset, timeout labels, stable ties and unchanged projection identity for a query-only cap. |
| Managed vector fusion | Run `uv run pytest -q -rs tests/test_managed_embeddings.py tests/test_local_onnx.py` with the Chroma extra and dedicated PostgreSQL. Check stale lexical votes during vector requests, withdrawal cleanup, generation identity and provider errors. With a trusted compatible model, sync a temporary store, reopen, verify paraphrases and no-match controls. Compare visible source coverage and latency at the same K and prompt budget. Do not use retrieval as reader accuracy. |
| Hybrid admission and optional pair scoring | Run `uv run pytest -q -rs tests/test_semantic_admission.py tests/test_recall_quality.py tests/test_recall_router_cache_timeout.py` on both backends. Include withdrawn identifiers, topic and owner changes during inference, manual evidence, mixed tool budgets, repeated citations, expired deadlines and malformed pair scores. Verify lexical-only, managed, contextual and reranked modes against identical histories, floors and per-owner caps. Inspect stage failures and compare displayed sources and negative cases. Check the actual host version and accepted configuration separately. |
| Complementary evidence and ownership | Run `uv run pytest -q -rs tests/test_recall_followup_evidence.py tests/test_recall_reported_events.py tests/test_recall_inference_updates.py tests/test_recall_quality.py tests/test_semantic_admission.py` with SQLite and isolated PostgreSQL. Include namesakes, field ownership, wrong events, rival values, deadlines and partial evidence. Pair questions by history, compare first two slots, full and any coverage, strict support, negative injection, model calls and p50/p95. |
| Atom-only automatic injection | `uv run pytest tests/test_backend_parity.py -k AtomOnlyRecall -q -rs` with dedicated real PG; verify raw-only/page-only stores inject nothing, atoms remain available, explicit search still returns evidence, bridge atomOnly mode and cache separation. Run `tests/test_hermes_adapter.py`, OpenClaw `npm test`, `npm run typecheck`, and `npm run build` for prefetch/prompt consumers |
| Extraction / batching / parsing | `uv run pytest tests/test_extraction_rules.py tests/test_extractor.py tests/test_extract_session.py tests/test_extractor_parser.py tests/test_extractor_prompts.py tests/test_selective_extractor.py tests/test_bridge_extract.py -q -rs` with dedicated PostgreSQL. Check both languages in the prompt example through parsing and Atom search terms. Check field correction and review holds on both stores, disabled retries, mixed validity, untrusted references, empty repairs, shared truncation budgets and stopping after a failed batch. |
| Output truncation | `uv run pytest tests/test_llm_openai_compat.py tests/test_reasoning_policy.py tests/test_extraction_budget.py tests/test_extractor.py tests/test_episode.py tests/test_extract_cursor_failure_retry.py tests/test_extract_session.py tests/test_migration_backfill.py -q -rs` with a dedicated `TEST_POSTGRES_DSN`. Verify task defaults, override isolation, reasoning-only termination and cursor retry, adaptive P95 isolation, explicit and context caps, zero retries, HTTP 200/502 length, ordered and lossless splits, retry bounds, failed sibling rollback, backfill retry after a later batch fails, and no duplicate writes on a fresh runtime. |
| Durable cursor / atomic commit / retry | `uv run pytest tests/test_extract_cursor_persistence.py tests/test_extract_cursor_failure_retry.py -q -rs`; the latter shares SQLite/real-PG assertions for first/second candidate write failure, cursor failure, rollback, same-process/reopen retry, and no duplicates after normal commit |
| Candidate evidence and conflict review | Run `uv run pytest tests/test_evidence_guard.py tests/test_evidence_values.py tests/test_account_reconciliation.py tests/test_extractor*.py tests/test_extraction_rules.py tests/test_proposal_relations.py tests/test_promotion*.py tests/test_backend_parity.py::TestPromotionMetering -q -rs` with a dedicated `TEST_POSTGRES_DSN`. Verify legacy payloads, long quotes, single typed values, model deferral and call accounting. Check labelled and unlabelled repeats, abstention, approval without a target and revalidation of a unique replacement target. |
| Withdrawn proposals | Run `uv run pytest tests/test_withdrawn_proposals.py tests/test_server.py tests/test_backend_parity.py::test_codex_reconciles_only_durable_evidence -q -rs` on both stores. Check native and delegated MCP review, retries, all citations of a draft or Atom, credential isolation, later restatements and approval before replacement. Interleave repeat submissions with model decisions and changes with stale-draft selection. Test legacy and current receipts. |
| Explicit prompt quotation | Run `uv run pytest tests/test_evidence_supplement.py tests/test_backend_parity.py::TestPromptEvidenceParity tests/test_backend_parity.py::TestAtomOnlyRecall -q -rs` on both stores. Compare default, fallback, always and never. Cover withdrawals, rejection and retirement through GC, spoofed roles, session exclusion, duplicate citations and quote budgets. Purge a parent first and verify reply exclusion, rollback and cleanup. Run `tests/test_recall_followup_evidence.py` to verify relation completion before quotation. |
| Promotion metering | With dedicated PostgreSQL run `uv run pytest tests/test_backend_parity.py::TestPromotionMetering tests/test_promotion_llm_hook.py tests/test_service.py -q -rs`. Verify mixed batches on both backends, invalid replies, client failure and a second extraction with no new events. |
| Promotion | `uv run pytest tests/test_promotion.py tests/test_promotion_fallback.py tests/test_promotion_llm_hook.py tests/test_promotion_tree_alignment.py -q` |
| Hermes configuration / provider contract | `uv run pytest tests/test_hermes_adapter.py tests/test_hermes_contract.py tests/test_hermes_install.py -q`. Set `HERMES_SOURCE` to a real Hermes checkout and run `uv run pytest tests/test_hermes_e2e.py -q -rs` to verify the provider against the host base class. Explicit tools find and read a captured turn. Prefetch stays empty until a matching atom is stored, then returns its path and assertion. |
| Host adapter compatibility | Run `uv run pytest tests/test_host_adapters.py plugins/harness/tests -q` with Node, the Hermes suites with HERMES_SOURCE and the OpenClaw plugin build, typecheck and tests. Build both Python distributions from checkout and sdist. In isolated homes install from a legacy wheel, upgrade and uninstall with both interfaces. Compare global and project registration, preservation of unrelated files, token handling and menu slots. Check Wally ZIP contents and use a separate service UID when deploying on shared volumes. |
| CodeBuddy and Wally Open server mode | Run `uv run pytest tests/test_server.py tests/test_wally_capture.py plugins/harness/tests -q` with Node and both MCP backends. Test the installed hooks and Wally ZIP in new and resumed sessions. Check original message pairs, retry, delayed completion, mode and token changes, owner isolation, disablement and service outage. Verify one candidate, no injection before review, read/write cannot promote, separate approval and cross-client Atom recall without reinjection into raw evidence. Record Wally's database separately. |
| Terminal client installer | `uv run pytest plugins/harness/tests -q` covers ingest batching, offset advance, credential-free scripts, and Codex tool registration, hook order on reinstall, read-only capture, extraction-mode selection, and cleanup. The standalone server suite checks fact batches, separate assertions and exact quotes, atomic rejection, legacy proposals, token ownership, retries, caller-bound Stop receipts, late or repeated completions, and candidate-only visibility on SQLite and PostgreSQL. For a Codex smoke test, check the originating chat’s tool catalog after install and after reload. In Codex extraction mode, check that a silent review can submit a candidate or skip while the dashboard receives its completion receipt. Real Windows and DSH runs are separate |
| Runtime-error isolation / historical governance | `uv run pytest tests/test_runtime_error_retention.py tests/test_bridge_server.py tests/test_backend_parity.py -q -rs`; real PG covers structured-only filtering, unknown-source review lists, arbitrary explicit-save wording, absence of intent exceptions, raw fallback, promotion, manual protection, idempotency, rollback |
| Manual-document governance | `uv run pytest tests/test_manual_documents.py tests/test_backend_parity.py -q -rs`; dedicated-PG `-k ManualDocument` shares SQLite assertions for conflict/replacement candidates, original evidence, raw fallback, snapshots, idempotency, rollback. Unit cases cover invalid/inconclusive evidence, stale adoption, cache invalidation, continuation, and save/extract/promote not blocking on review |
| Legacy audit metadata upgrade | `uv run pytest tests/test_backend_parity.py -k ManualDocumentAuditUpgrade -q -rs`; real PG/SQLite cover read-only pending status for old uncertain/complete records lacking uncertain, bounded re-audit, no repeat after Service reconstruction, confirmed empty unresolved state, and no remaining active atoms |
| Harness background-review contract | Install the real octop-harness revision pinned by CI, then `uv run --no-sync pytest tests/test_backend_parity.py -k HarnessManualReview -q -rs`; shared SQLite/PG cases cover save callbacks, maintenance ticks, soft-deactivated conflicts/evidence, blocked models not blocking save, 20-atom batches, continuation. Use real Service/Middleware/threads; mock model responses only |
| Host failure provenance | In octop-harness, run `pytest tests/test_model_retry_middleware.py tests/test_memory_middleware.py tests/test_teams/test_inbox.py`: real graph checkpoint errors/recovery, no error raw writes, exclusion of automatic team notifications. WebUI/IM/team error presentation is tested in Octop |
| Writes / backend | `uv run pytest tests/test_memory_atom_write.py tests/test_backend_parity.py -q -rs` |
| Lifecycle GC, Episode-only evidence and legacy tree-leaf repair (SQLite / PostgreSQL) | `uv run pytest tests/test_lifecycle_gc.py tests/test_idle_maintenance.py tests/test_backend_parity.py -k "Gc or gc or idle_maintenance" -q -rs` with dedicated `TEST_POSTGRES_DSN` |
| EntityPage concurrency / revision migration | `uv run pytest tests/test_core.py tests/test_sqlite.py tests/test_page_regen.py tests/test_entity_page_schema.py tests/test_page_user_notes.py tests/test_page_trigger.py tests/test_backend_parity.py tests/test_postgres.py -q -rs`; set dedicated `TEST_POSTGRES_DSN`. `-k PageRegenerationConcurrency` covers user edits, atom dirtying, concurrent generation/upsert, success/failure orders, equal timestamps, two-connection commits, legacy columns. `-k 'LegacyPageBackend or ConcurrentPageRevisionMigration or PageRevisionBootstrap'` covers old signatures, guarded-call non-degradation, four-connection migration, reopening a migrated PG schema with an active read transaction |
| Connections / transactions / file descriptors | `uv run pytest tests/test_sqlite.py tests/test_fd_pressure.py tests/test_postgres_pool.py tests/test_backend_parity.py -q -rs`; use dedicated `TEST_POSTGRES_DSN` and confirm PG cases ran |
| Native remote backends | Run `pytest tests/test_remote_memory.py tests/test_hermes_remote.py tests/test_cli_openclaw.py tests/test_server.py -q -rs` with a dedicated PostgreSQL server. Build and test the TS plugin. Install each native plugin with an isolated home and a distinct token. Verify no database or credential leaks on missing files, no duplicate raw on retries, no cross-space results, server review before cross-host recall and restoration of the local backend. |
| Antigravity lifecycle | Run `pytest plugins/harness/tests/test_antigravity_capture.py plugins/harness/tests/test_antigravity_install.py`. Test tools-only upgrades, read-only recall, repeated model callbacks, missing or incomplete transcripts, successful Stop and a second conversation. Inspect actual client hook loading separately from fixture replay. |
| Antigravity MCP registration | Run `pytest plugins/harness/tests/test_antigravity_install.py`. Exercise a real Antigravity client with a read-only token, a paraphrase without a keyword hit, and `memory_get` on the returned Atom path. |
| Configured embedding projection | Install the Chroma extra and run `tests/test_managed_embeddings.py` with a dedicated `TEST_POSTGRES_DSN`. Run `python -m evals.recall.embedding` with `OCTOP_EMBEDDING_CONFIG` for real Chinese keyword/hybrid, Python and MCP comparisons. |
| Native-index feasibility | Run `python -m evals.recall.native_indexes` with sqlite-vec and a dedicated `TEST_POSTGRES_DSN` with pgvector enabled. The probe checks actual query plans and top-three IDs on 1,000 synthetic vectors. |
| Vector interface / optional index | `uv run pytest tests/test_vector_chroma.py -q`; mock index and tmp_path database, never the default user directory |
| Checkpoints | `uv run pytest tests/test_checkpoint_compaction.py tests/test_checkpoint_gc.py tests/test_checkpoint_gc_safety.py tests/test_idle_maintenance.py -q` covers survivor restoration, message boundary snapshots including threads that have task subgraphs, rollback, caller-protected offline snapshots, unversioned delta writes, and non-message delta channels that keep their ancestors. `read_checkpoint_messages` returns a concrete list or raises `CheckpointMessageError`. Harness `tests/test_checkpoint_durability.py` exercises its scheduled opt-in with both packages loaded from the working copies. |
| PostgreSQL checkpoint retention | With a dedicated `TEST_POSTGRES_DSN` and CREATEDB privileges, run `uv run pytest tests/test_postgres_checkpoint_retention.py -q`. Covers thread scope, live and legacy-version forks, persistent subgraphs, native and replayed DeltaChannel messages, target-row lock deferral, unrelated-thread writes during maintenance, count/age windows, and schema-aligned backup, restore and vacuum. |
| Checkpoint activity coordination | `uv run pytest tests/test_checkpoint_coordination.py tests/test_postgres_checkpoint_retention.py -q -rs` with dedicated PG covers independent-session exclusion, nested and multiworker activity, admission during maintenance, exception release, activity-session loss before/during saver I/O, maintenance-session loss before/during delete, rejected foreign maintenance contexts, repeated cancellation with queued SQLite/PG saver workers, inherited late-child rejection and unawaited saver drain on both backends, pool capacity, actual-schema isolation, and thread-only backup/restore. SQLite activity excludes maintenance for the same file across Memory instances; maintenance does not wait. Non-cooperating writers are outside the lease. |
| Migration | `uv run pytest tests/test_migration_export_import.py tests/test_portable_e2e.py tests/test_portable_sources.py -q` |
| Public API example | `uv run python examples/basic_usage.py` |
| Explicit decision correction | `uv run python examples/decision_conflict_walkthrough.py` checks active recall, superseded history, original evidence, and the edit journal in temporary SQLite storage. |
| Project follow-ups and evidence | `uv run pytest tests/test_backend_parity.py -k TestWorkRecall -q -rs` with dedicated PG. Run `uv run pytest tests/test_recall_parser.py tests/test_bilingual_recall_eval.py`. Check identifiers, project scope, page readback, edit freshness, explicit time constraints and negative cases. |
| Raw evidence and thread-aware search | With a dedicated PG database run `uv run pytest tests/test_backend_parity.py -k 'TestRawEvidence or TestWorkRecall' -q -rs`. Check both backends, projection, late names and references, nearby participant/action evidence, full path reads, speaker priority and current-thread exclusion. In the external trial (`python -m evals.recall.workflow --interactive`) enter `/demo` and compare the two identical `/search` calls. For the companion Harness checkout run `tests/test_memory_tools.py` with the released service and again with local Memory on the import path. |
| Totals, sources and conflicting settings | The same `TestRawEvidence` suite covers repeat visits, distinct items within and across sessions, currency, durations, current thread, time zone equivalence, advice, exact references and irrelevant deployment settings in both automatic and tool paths. In the external trial enter `/history`, `/open 1`, `/new`, `/open 1`. Expect two measured times before the estimate, full readback, then an invalid index. Compare answerable multi-session questions and unanswerable controls separately at equal model and retrieval budgets. |
| Incomplete search | With dedicated PostgreSQL run `uv run pytest tests/test_backend_parity.py -k 'TestIncompleteSearch or TestRawEvidence or TestWorkRecall' -q -rs`. Stop after two completed terms on late-subject and aggregate questions. Verify matched subjects and the incomplete warning. Compare uninterrupted term sets and ordered snippets against sequential scheduling. Block a later term and verify citation readback, isolation, cache recovery, scope, coverage, fallback and upgrade hints. Run `uv run pytest tests/test_recall_router_cache_timeout.py tests/test_bridge_server.py` for four concurrent reads, bounded slow workers, no late results, tool warnings and automatic prefetch. Compare four-worker and serial runs at equal budgets, reporting empty responses, timeouts, evidence coverage, warnings and p95 separately. |
| Thread focus | The same `TestWorkRecall` checks explicit and unknown switches, ties, repeated queries with cached results, independent threads, local-only questions, property combinations, scoped raw lookup, topic labels, budget enforcement and equal values across owners. Run with a dedicated PostgreSQL DSN and check for skips. |
| External evidence and model evaluation | In the evaluation checkout, run `python -m pure_memory benchmark --out runs/candidate --baseline runs/base --require-identical` for strict parity or omit the flag to inspect intended changes. Compare complete responses on identical inputs. Follow the evaluation README for local answers, read-only tool replay, resumable grading and independent system comparison. |
| Example / evaluation static checks | `uv run ruff check examples evals` and `uv run ruff format --check examples evals` |

On both supported databases, `test_codex_reconciles_only_durable_evidence` checks repeated pending and confirmed facts, temporary exceptions, questions, mixed clauses, ambiguous and explicit changes, replay, manual records, version history and caller isolation. Confirm that even an explicit `change` keeps the prior value active until approval.

Codex delegated review is covered by `test_delegated_codex_review_only_reads_the_credential_and_turns_evidence` on SQLite and PostgreSQL and by `plugins/harness/tests/test_codex_install.py` for model mode switching.

The manual-document session-context duplicate test, `TestLexicalFieldRecall`, and `TestRecallAdmission` run real backend reads with
a fixed elapsed clock and synchronous source calls to verify lexical semantics independently of machine load. The timeout cases in `tests/test_recall_router_cache_timeout.py` exercise real deadlines.

## Selective writing and scoped recall (unreleased)

Use a dedicated `TEST_POSTGRES_DSN` and confirm that the PostgreSQL parameters ran.
These focused checks exercise the library. Test host forwarding and replay separately.

```bash
uv run pytest -q -rs tests/test_capture_short_replies.py tests/test_capture_restrictions.py \
  tests/test_selective_extractor.py tests/test_extractor_prompts.py tests/test_extraction_rules.py \
  tests/test_fact_receipts.py tests/test_fact_coexistence.py \
  tests/test_conflict_review.py tests/test_conflict_review_cli.py
uv run pytest -q -rs tests/test_withdrawal_selectors.py tests/test_scoped_withdrawals.py \
  tests/test_withdrawn_gc.py tests/test_withdrawn_maintenance.py tests/test_withdrawn_migration.py
uv run pytest -q -rs tests/test_employment.py tests/test_role_versions.py tests/test_schedule.py \
  tests/test_permission_focus.py tests/test_prompt_boundaries.py tests/test_unassigned_recall.py \
  tests/test_exact_object_scope.py tests/test_relation_evidence.py tests/test_evidence_coverage.py
```

- Compare a grounded reply with chatter, interrupted turns and a stricter capture minimum.
  Check mixed batches, cursor retry, receipt extension and stale approvals. Inspect conflict
  results for IDs and codes only. Confirm no decision, journal or model call during inspection.
- Compare a literal first-person typo correction with an ordinary change, a different
  session, multiple sources, manual approval and Codex. Verify the original event exclusion,
  separate corrected preference and unchanged administrative history.
- Withdraw a secondary citation during inference. Repeat after raw purge, Atom cleanup,
  restart and protected import. Check old paths, page regeneration, roll-ups and replayable
  IDs. Corrupt a policy record and verify rollback. Keep a second owner as a negative control.
- Test both sides of an effective date and a one-week exception. Pair public and private
  requests, opposing permissions and near-identical project identifiers. Verify both
  retained and added evidence after a timeout or retirement. Count complete answers
  separately from source hits.
- Run `uv run --extra chroma pytest tests/test_managed_embeddings.py -q -rs`.
  Reopen the same collection with `embedding.prompt_fallback_only` omitted, false and
  true. Reject non-booleans. Count query calls on an eligible lexical hit, a complete
  miss, an excluded hit and a timeout. Confirm the shared deadline, unchanged explicit
  MCP and multi-source behavior and unchanged index identity. Measure startup and write
  costs separately from prompt latency.

## PostgreSQL and real host environments

SQLite/PostgreSQL are production backends. Public I/O, persistence orchestration, contracts, schema, transactions,
FTS, and lifecycle changes maintain both implementations and run shared assertions against real PostgreSQL:

```bash
# Dedicated test database; credentials below are placeholders.
TEST_POSTGRES_DSN='postgresql://user:pass@localhost/octop_memory_test' \
  uv run pytest tests/test_backend_parity.py tests/test_postgres.py \
    tests/test_memory_atom_write.py tests/test_checkpointer.py \
    tests/test_extract_cursor_failure_retry.py -q -rs
```

PG skips are not acceptance. CI/release starts dedicated PostgreSQL 16. An explicitly configured but unavailable
`TEST_POSTGRES_DSN` fails. Without the variable, local tests probe quickly and skip only when unavailable,
avoiding repeated 30-second pool waits across the suite.

After base tests, CI/release installs a pinned octop-harness, checks its real middleware import, and runs integration contracts.
The host is not a production dependency of memory. Missing local host cases may skip but must not be reported as passed.
See `Test real Harness background review` in the [CI workflow](../../.github/workflows/ci.yml) for installation and revision.
After installation, use `--no-sync` to retain host test dependencies and confirm cases did not skip.

`test_postgres_pool.py` verifies at most 12 total business/checkpoint connections for 69 mixed-use instances,
queue saturation/timeouts, idle zero/reconnect, server-closed idle connections, initialization retry,
shared maintenance capacity, and closing one instance without affecting others.
Idle tests shorten reclamation only in the test process; production keeps `max_idle=600`.
Closure tests assert closed leases, zero references, and a closed real pool before bounded polling for remote
`pg_stat_activity` to reach zero; closing a client socket does not imply synchronous server-process exit.
Backend-specific capabilities must explicitly reject the other backend and document limits.
Use tmp_path, never real user memory; report optional-dependency and host-E2E skips separately.
`test_fd_pressure.py` sets soft NOFILE=1024 in a separate POSIX process, exercising 69 temporary Memory instances
with 8 persistent workers and checking socket creation and return to baseline after close.
It does not alter pytest's process limit. Windows/insufficient hard limits skip; report the Linux `/proc` regression separately.
If uv cache is unavailable but the virtual environment is ready, use `make all RUN='.venv/bin/python -m'`.

## Validation across repositories

Run these representative consumer checks from their own repository roots, selected by actual impact;
not every task needs all repositories. Read each repository's AGENTS and prepare its development environment first.
Code commits also run that repository's full gate. Documentation-only maintenance verifies entry points and documents,
without operating running agents or real user data.

| Change | Repository and representative commands |
|---|---|
| Service, management protocol, manual-document semantics | memory: `uv run pytest tests/test_service.py tests/test_bridge_extract.py tests/test_bridge_dashboard.py tests/test_manual_documents.py -q -rs`; persistence changes also use the dual-backend gate |
| Turn capture, tool binding, scheduling, real Service wiring | Harness: `uv run pytest tests/test_memory_service_integration.py tests/test_memory_middleware.py tests/test_memory_tools.py tests/test_memory_integration.py -q` |
| Memory instructions, file protection, session recall replay | Harness: `uv run pytest tests/test_strong_memory.py tests/test_memory_recall_replay.py tests/test_memory_tools.py tests/test_filesystem_guard.py -q` |
| Auxiliary-model calls, retries, configuration serialization | Harness: `uv run pytest tests/test_memory_core.py tests/test_memory_call_policy.py tests/test_config -q` |
| Runtime reuse, closure, maintenance pause | Harness: `uv run pytest tests/test_memory_store.py tests/test_memory_restore_pause.py -q` |
| Product configuration/API and backend selection mapping | Octop: `uv run pytest tests/unit/agents/test_agent_manager.py tests/unit/agents/test_memory_backend.py tests/integration/test_memory_api.py -q` |
| Manual-edit permissions, stopped-agent access, current files for adoption | Octop: `uv run pytest tests/unit/api/test_strong_memory.py -q` |
| Storage, backup/restore, online slimming, PG statistics | Octop: `uv run pytest tests/unit/agents/test_memory_storage.py tests/unit/agents/test_memory_slim.py tests/integration/test_memory_storage_api.py tests/integration/test_postgres_memory_storage.py -q -rs`; configure dedicated real PG according to that repository's tests |

Octop memory components have adjacent `*.test.tsx` files. In `dashboard/`, run `npm test -- src/pages/Agent/Memory`
or the affected individual file, plus `npx tsc -b` and `make build-frontend` according to that repository's rules.
Display-only work needs no new business implementation in memory/Harness.

Integration cases must load the changed versions: record each source revision/resolved dependency and check import origins.
Passing with an old installed host dependency does not validate new source. `--no-sync` preserves an already prepared environment;
it does not install the intended sources or verify versions. This repository's fixed CI host covers its listed contracts,
not all future host versions. Model responses may be mocked; do not replace entire Service/Middleware/configuration-forwarding
or acceptance-critical backend paths with stubs. Schema/persistence integration uses real dedicated PG and covers legacy upgrades,
namespace isolation, and consumer reopening/restoration.

## Validation boundaries

Portable discovery tests isolate home expansion to tmp_path, covering current agent paths and explicit extra_paths.
Dry runs use temporary destination databases and compare before/after data. Recall degradation/page-headline tests also use temporary stores,
not the default user database.

Documentation tests check local links, public text, and layout contracts, not the absence of every possible secret.
Host installation, optional dependencies, real PG, and recall quality need separate validation.
See [modifying adapters](../integrations.md#modifying-adapters) for OpenClaw/Hermes plugin checks and real-host E2E scripts.
Without an installed host/executed script, do not claim E2E acceptance. Vector cases currently use fake/mock clients, not real services.
The external synthetic evaluator's historical `P@5` denominator is the number of returned top-five items, not a fixed five;
MRR uses the complete returned list. The small corpus favors entity queries; dates/IDs vary per run.
Defaults compare raw_fts and full_pipeline, and exit status reflects only the configured delta gate.
These measurements run outside the Memory repository and do not establish production recall quality.
Comment-only maintenance must not alter metric definitions or seed data.
