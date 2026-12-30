# AGENTS.md

Shared working agreement for coding agents. Start with the [README](README.md), [documentation index](docs/README.md), and [CONTRIBUTING](CONTRIBUTING.md). Engineering knowledge lives in `docs/agent/`; host setup lives in the [integration guide](docs/integrations.md). This file governs repository contributions. Hosts own the memory instructions, workspace templates, and file-access policies used by their running agents.

## Project overview

`octop-memory` is an independently usable and releasable memory library, called at runtime by Octop, octop-harness, and other hosts. Maintain it as a reusable memory foundation; users need neither an Octop deployment nor adjacent repository checkouts. This repository owns evidence-capture rules, fact extraction, recall, storage, and migration. Upper layers own agent-turn wiring, execution scheduling, and product interfaces.

## Repository ownership and collaboration

Dependencies flow **Octop → octop-harness → octop-memory**; Octop's memory-management API also calls octop-memory directly. Production code here must not depend on the other two repositories. Identify the owner of a behavior before editing; a problem appearing in Octop's UI does not justify copying memory algorithms or agent-turn logic into Octop.

| Change | Primary repository | Check related consumers |
|---|---|---|
| Extraction results, promotion/conflict rules, recall sources/ranking, evidence, data contracts | octop-memory | Check Harness consumers and Octop's management API when public interfaces/results change. |
| Capture/extraction timing, prompt injection/replay, memory-tool binding, background review/maintenance, instance lifecycle | octop-harness | Reuse memory APIs; involve Octop for product switches, persisted settings, or status display. |
| Auxiliary-model selection, retries, timeouts, and configuration forwarding for Octop agents | octop-harness | Octop owns configuration UI/storage/mapping; memory owns the generic LLM protocol and algorithm budgets. |
| Session loading of USER.md/MEMORY.md, agent write protection, runtime memory instructions | octop-harness | Octop owns user editing and permissions; memory owns semantic reconciliation, conflict candidates, and recall suppression. |
| User memory settings, HTTP/CLI, permissions, memory/review UI, proactive-reminder product flows | Octop | Put new algorithms or generic turn behavior in the owning library. |
| Schema, SQL, namespaces, checkpoint encoding, migrations, generic space maintenance | octop-memory | Check Harness resource reuse/closure and Octop statistics, backup/restore, thread cleanup, and online-pause coordination. |
| OpenClaw/Hermes hooks, tool schemas, installation configuration | This repository's `plugins/<host>/` | External hosts need no changes to octop-harness or Octop. |
| Terminal client hooks for Claude Code, Codex, Cursor, Kiro, and DSH | This repository's `plugins/harness` | Call an Octop memory MCP with a user token; parse transcripts locally and send `memory_capture(events=...)`. DSH uses the native plugin. |

See the [repository integration map](docs/agent/PROJECT_MAP.md#repository-integration-map) for files and call chains. For work spanning repositories:

1. State the primary repository, affected consumers, API/configuration/data compatibility, and acceptance criteria in the Issue/PR. Read the other repository's AGENTS before editing it.
2. Trace real consumers when public fields, RPC results, configuration, or persistent formats change; library unit tests alone are insufficient.
3. Use [validation across repositories](docs/agent/TEST_MATRIX.md#validation-across-repositories). Record the versions/source revisions actually loaded. A green library suite, a green old installation, or skipped PostgreSQL/host cases cannot establish cross-repository acceptance.
4. Link related PRs and state dependency order. Release the lower-level library first, then update Harness/Octop dependency declarations and lockfiles and verify the consumer loads the new version. UI-only work needs no unrelated library edits.

## Hard constraints

- pipeline/storage/domain never depend on adapters; storage never depends on pipeline; service never depends on bridge. Full architecture constraints are in [src/AGENTS.md](src/AGENTS.md).
- **SQLite and PostgreSQL gate:** both are production backends. Changes to public reads/writes, schema, SQL, transactions, FTS, or lifecycle maintain both implementations, validate with `TEST_POSTGRES_DSN`, and keep backend-specific SQL in `storage/backends/`. Details: [tests/AGENTS.md](tests/AGENTS.md).
- Mark recall/write behavior changes with `⚠️ Recall/write path change` (sensitive areas are listed in [src/AGENTS.md](src/AGENTS.md)).
- Do not change public APIs, data formats, configuration defaults, or production dependencies without task authorization.
- Use generic placeholders and temporary databases. Never commit personal paths, runtime records, credentials, memory exports, or real databases.

## Working practices

- Check `git status --short` and relevant diffs first; preserve existing user changes.
- For nontrivial work, state the goal, files, expected behavior, minimal validation, and risks. Keep scope focused; avoid unrelated refactors and per-task document proliferation.
- Update affected code, tests, configuration, and documentation together. When adding, changing, or removing a memory setting, update the [memory configuration reference](docs/agent/PROJECT_MAP.md#memory-configuration) in the same change (key, default, units or allowed values, entry points, how to apply and verify).
- Communicate in the requester's language; preserve code identifiers, CLI flags, environment variables, and error messages verbatim. Use English PR titles by default.

## Engineering documentation workflow

Scope: `docs/agent/` records business logic, architecture, public APIs, data contracts, recall/write behavior, and related bugs, requirements, design tradeoffs, and unresolved risks. Routine banner, layout, wording, link, dependency, build/CI, and personal-tool maintenance belongs in the affected files and necessary README/CONTRIBUTING/CHANGELOG updates; do not create HANDOFF entries or ADRs for it.

1. **Check in:** inspect relevant code, diffs, and recent related commits against [HANDOFF](docs/agent/HANDOFF.md) and [PROJECT_MAP](docs/agent/PROJECT_MAP.md). Judge freshness from implementation, not dates. Correct drift; record out-of-scope gaps in [KNOWN_RISKS](docs/agent/KNOWN_RISKS.md).
2. **Clarify in text:** describe actual/expected behavior, scope, exclusions, and verifiable acceptance criteria in the Issue/PR or HANDOFF. Resolve questions affecting scope, compatibility, or data safety; continue already-authorized work without asking again.
3. **Implement and validate:** complete the smallest verifiable loop; run relevant tests and the full gate.
4. **Update knowledge:** for nontrivial code work, update HANDOFF (status, key files, actual validation, risks, next steps); PROJECT_MAP for modules/call chains/configuration; [DECISIONS](docs/agent/DECISIONS.md) for tradeoffs; [TEST_MATRIX](docs/agent/TEST_MATRIX.md) for validation changes; KNOWN_RISKS for gaps; [GLOSSARY](docs/agent/GLOSSARY.md) for terms; and check [README_AUDIT](docs/agent/README_AUDIT.md) when public behavior changes. Updating only HANDOFF while omitting affected maps or test guidance is incomplete.
5. **Sync GitHub Wiki:** when `docs/` changes issue descriptions, status, known risks, or development plans, update the matching pages in this repository's [GitHub Wiki](https://github.com/TencentCloud/octop-memory/wiki) in the same session, keep English/Chinese pages aligned, cite the source Issue/PR/revision, and distinguish proposed, merged, and released behavior. If Wiki access blocks this, report the exact pending pages.

Each document owns its facts. Keep stable ADR numbers and supersession relationships and avoid dated activity logs. Maintain `AGENTS.md`, `CONTRIBUTING.md`, and `docs/agent/` in English; keep the README and integration guide available in English and Chinese with reciprocal language links.

## Validation and delivery

```bash
make install-hooks    # Once per clone; never bypass a failed gate.
make all              # Format + lint + strict mypy + pytest.
```

Run focused tests before the full gate. Documentation-only work still runs the full gate before a commit; use `tests/test_agent_docs.py` and `tests/test_architecture_boundaries.py` for documentation checks. Find the first failure's cause, make the smallest in-scope fix, and rerun. If validation is blocked, report failures/skips and reproduction commands without claiming success. Never label an unvalidated state as accepted. Without explicit user authorization, do not push, rewrite Git history, delete large directories, deploy production, or change secrets. See [TEST_MATRIX](docs/agent/TEST_MATRIX.md) for backend/environment commands and [CONTRIBUTING](CONTRIBUTING.md) for branching and release checks (`develop` integration and the `/publish` skill).

## Progressive context (read before editing)

| Area / task | Read first |
|---|---|
| Source code (`src/octop_memory/`) | [src/AGENTS.md](src/AGENTS.md) |
| Tests, backend parity, documentation checks | [tests/AGENTS.md](tests/AGENTS.md) |
| Module entry points, flows, memory configuration | [PROJECT_MAP](docs/agent/PROJECT_MAP.md) |
| Design reasons and tradeoffs | [DECISIONS](docs/agent/DECISIONS.md) |
| Validation commands and environments | [TEST_MATRIX](docs/agent/TEST_MATRIX.md) |
| Current limitations and risks | [KNOWN_RISKS](docs/agent/KNOWN_RISKS.md) |
| Terms, active work, README claims | [GLOSSARY](docs/agent/GLOSSARY.md), [HANDOFF](docs/agent/HANDOFF.md), [README_AUDIT](docs/agent/README_AUDIT.md) |
| Host setup and integration | [integration guide](docs/integrations.md) |
