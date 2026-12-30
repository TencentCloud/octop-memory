# Source Rules (`src/`)

Scoped engineering rules for `src/octop_memory/`. Supplements root [AGENTS.md](../AGENTS.md). Package paths below are relative to `src/octop_memory/`.

## Layout

- Public entry points: `Memory` (`core.py`) and `MemoryService` (`service.py`); shared orchestration is in `application/`.
- Business pipelines live in `pipeline/`, persistence in `storage/`, and CLI/JSON-RPC adapters in `adapters/`.
- `plugins/<host>/` adapts external hosts (OpenClaw, Hermes, and the terminal client installer in `plugins/harness`). New adapters reuse shared business logic.
- The core uses the standard library and SQLite; PostgreSQL, vector indexes, and LLMs are optional backends/interfaces.

## Architecture Constraints

- `Memory` is the public storage API. Shared host operations in `MemoryService`/`Bridge` reuse `application.MemoryRuntime`. `MemoryService.recall()` calls the prompt pipeline directly; verify tool-search and prompt-recall configuration/sources separately.
- pipeline/storage/domain must not depend on adapters; storage must not depend on pipeline; service must not depend on bridge (enforced by `tests/test_architecture_boundaries.py`).
- New hosts use shared application logic. The source dashboard's direct SQLite access is an existing exception, not a new-adapter template.
- `AtomCard` is the canonical fact; tree leaves reference atoms. Chroma/Qdrant are optional indexes, not relational backends.
- Runtime incremental extraction commits candidates and the durable cursor in one transaction, then advances in-memory progress. Never mark success before candidates persist, or equate that commit with successful promotion/page/Episode stages. Check lower-level extractor failure semantics separately.
- Automatic page regeneration passes and atomically checks the snapshot's `mutation_version`; failed guards must not fall back to unconditional writes. Preserve legacy public low-level page calls without version conditions; all page writers maintain revision semantics.
- `MemoryService.save()` stores the fact and notifies a nonblocking scheduler. Hosts run synchronous `review_new_memory()` in the background. Current manual files govern reconciliation; the actual chat snapshot governs recall deduplication. Keep those inputs distinct.
- Verify host configuration forwarding, hook scheduling, and actual execution separately. A configured model does not prove extraction ran; do not assume profiles have identical semantics across hosts.
- Do not change public APIs, data formats, configuration defaults, or production dependencies without task authorization.

Do not confuse the two `MemoryRuntime` classes: this package's `application.runtime.MemoryRuntime` is host-neutral orchestration; `octop_harness.memory.runtime.MemoryRuntime` adapts assembly and lifecycle to agents.

## Sensitive Recall and Write Paths

| Area | Explain the effect on |
|---|---|
| `core.py`, `storage/backends/` | Public writes, transactions, schema, indexes, namespaces |
| `pipeline/extractor/`, `pipeline/promotion/`, `pipeline/episode/` | What becomes a Candidate, AtomCard, or Episode |
| `pipeline/recall/`, `pipeline/page/` | Sources, ranking, raw policy, deduplication, budgets, page content |
| `application/runtime.py`, `application/path_projection.py`, `application/host_files.py` | Tool search, readable paths, host files |
| `adapters/bridge/handlers.py`, host hooks | Host capture/extraction and memory_search/memory_get behavior |

Mark behavior changes with `⚠️ Recall/write path change`, naming the affected sources/layers and validation commands. For documentation/build-list edits, state that behavior is unchanged; do not describe documentation cleanup as a runtime change.

## Backend Rule

Keep backend-specific SQL in `storage/backends/`. Existing capability gaps do not justify new silent divergence. See the SQLite and PostgreSQL gate in the root file and [tests/AGENTS.md](../tests/AGENTS.md).

## Deep Dives

- Module entry points, public APIs, write/recall flows, memory configuration: [PROJECT_MAP](../docs/agent/PROJECT_MAP.md)
- Design reasons and tradeoffs: [DECISIONS](../docs/agent/DECISIONS.md)
- Terms and easily confused names: [GLOSSARY](../docs/agent/GLOSSARY.md)
- Host capabilities and limits: [integration guide](../docs/integrations.md), [KNOWN_RISKS](../docs/agent/KNOWN_RISKS.md)
