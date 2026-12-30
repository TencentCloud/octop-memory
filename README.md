<p align="center">
  <img src="assets/images/banner.jpeg" alt="Octop Memory — a little octopus keeping memories safe" width="880" />
</p>

<p align="center">
  <strong>Help your agent remember what matters.</strong><br />
  Local-first, auditable, portable memory for LLM agents — share context across Claude Code, Cursor, Codex, OpenClaw, Hermes, and your own Python apps.
</p>

<p align="center">
  <a href="https://pypi.org/project/octop-memory/"><img alt="PyPI" src="https://img.shields.io/pypi/v/octop-memory?color=3776AB" /></a>
  <a href="pyproject.toml"><img alt="Python 3.12+" src="https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&amp;logoColor=white" /></a>
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/License-MIT-E85D75" /></a>
  <a href="pyproject.toml"><img alt="Core dependencies: 0" src="https://img.shields.io/badge/Core_dependencies-0-E85D75" /></a>
  <a href="#optional-dependencies"><img alt="Storage: SQLite and PostgreSQL" src="https://img.shields.io/badge/Storage-SQLite_%7C_PostgreSQL-4169E1" /></a>
  <a href="https://github.com/TencentCloud/octop-memory/discussions"><img alt="GitHub Discussions" src="https://img.shields.io/github/discussions/TencentCloud/octop-memory?color=6e40c9" /></a>
  <a href="https://discord.gg/QnWdhJxq9h"><img alt="Discord" src="https://img.shields.io/badge/Discord-Join-5865F2?logo=discord&amp;logoColor=white" /></a>
</p>

<p align="center">
  <a href="#highlights">Highlights</a> ·
  <a href="#quick-start">Quick start</a> ·
  <a href="#connect-coding-tools-mcp">MCP &amp; coding tools</a> ·
  <a href="#cli">CLI</a> ·
  <a href="#code-architecture">Architecture</a> ·
  <a href="#community">Community</a> ·
  <a href="CONTRIBUTING.md">Contributing</a> ·
  <a href="https://github.com/TencentCloud/octop-memory/wiki">Wiki</a>
</p>

<p align="center">
  <b>English</b> · <a href="README_CN.md">中文</a>
</p>

---

**Octop Memory** is a persistent, auditable, portable memory engine for LLM agents. It separates raw evidence (`RawEvent`), reviewable candidates (`Candidate`), canonical facts (`AtomCard`), and decision records (`Journal`). Agents can recall preferences and project decisions. Reviewers can inspect changes and trace them to available sources.

Start locally with **zero core dependencies** (Python stdlib + SQLite/FTS5), run `octop-memory serve` to share one memory space across coding terminals over **HTTP MCP**, or scale to **PostgreSQL** and model-assisted extraction.

It powers memory in the [**Octop ecosystem**](https://github.com/TencentCloud/Octop) and runs independently as a Python library, CLI, standalone HTTP MCP service, or JSON-RPC bridge. Your host manages agent execution and model scheduling; Octop Memory handles capture, extraction, recall, storage, and migration.

> **Memory worth keeping. Context worth bringing along.** Save it, verify it, and carry it between supported agents.

<a id="highlights"></a>

## ✨ Highlights

| | What stands out | What you get |
|---|---|---|
| 🔌 | **Share memory across coding tools (MCP)** | Run `octop-memory serve` over HTTP MCP with per-client tokens, and wire **Claude Code, Codex, Cursor, Kiro, DSH, and Antigravity** into one shared space. |
| 🪶 | **Start small, add what you need** | Zero core dependencies: Python's standard library + SQLite/FTS5. Manual storage and lexical recall work out of the box without any LLM. |
| 🧠 | **Auditable experience governance** | Model-assisted extraction and promotion turn raw events into evidence-backed `AtomCard` facts, with conflict replacement and full `Journal` audit trails. |
| 🔍 | **Disciplined prompt recall** | Automatic prompt recall injects canonical atoms only (no raw-chat fallback pollution), bounded by ranking, deduplication, and token/time budgets; explicit tools search deeper on demand. |
| 🧳 | **Bring your memory along** | Move memory between supported hosts such as **OpenClaw** and **Hermes**. Check [JSONL and `.hmpkg` compatibility](docs/integrations.md#jsonl-and-portable-migration) before importing protected data. |
| 💾 | **Local to server storage** | Start with a single SQLite file; scale to PostgreSQL with namespace isolation and bounded connection pools. |
| 🌳 | **Structured organization** | `AtomCard` facts, `EntityPage` summaries, `Episode` records, and a `root → branch → leaf` memory tree keep context navigable. |
| 🔖 | **Resume conversations** | Optional LangGraph checkpoints preserve execution state alongside long-term memory on SQLite or PostgreSQL. |

**Python 3.12+** is required. Automated extraction, promotion checks, and page regeneration use an injected `LLMClient`; installing the package alone does not configure a model. See the [integration guide](docs/integrations.md) for host setup, and read the [rename migration guide](docs/integrations.md#renaming-and-migrating-existing-installations) before upgrading pre-1.0 installations.

<a id="quick-start"></a>

## 🚀 Quick start

Current release: **1.0.9**. See [CHANGELOG.md](CHANGELOG.md) for release notes.

### Option A: Embed in Python (zero dependencies)

```bash
pip install octop-memory
```

```python
from octop_memory import Memory, MemoryService

memory = Memory(
    namespace="demo",
    backend_config={"db_path": "./demo.sqlite"},
)
memory.store("User prefers Python for backend services", topic="preferences")

# Since 1.0.4: explicit saves also accept kind="Fact" | "Preference" | "Decision" | "Task".
service = MemoryService(memory)
service.save("Use SQLite locally and PostgreSQL in staging", kind="Decision")

# Basic fact search returns MemoryNode leaf projections.
for node in memory.recall("Python"):
    print(node.content)

# Prompt recall adds source selection, ranking, deduplication, and budgeting.
result = service.recall("Python")
print(result.rendered)
```

This creates a local SQLite database. Use terms present in the stored text for a minimal FTS example. `Memory.search()` searches archived conversation messages and is a separate API from fact recall.

For a complete decision-update example, run `uv run python examples/decision_conflict_walkthrough.py`
from a development checkout. The [walkthrough](examples/decision_conflict_walkthrough.py) explicitly replaces
a PostgreSQL decision with SQLite for v1, shows active recall and superseded history, and traces the original
`RawEvent` and the replacement's `Journal` entry. It uses synthetic data and a temporary SQLite database,
with no LLM, network calls, or credentials. This is explicit user correction, not automatic conflict detection.

<a id="connect-coding-tools-mcp"></a>

### Option B – Share an HTTP MCP space across agents

**Already have a server?** Go to the [ten-host setup table](docs/integrations.md#install-a-host-adapter). Install the Wally extension on the service and standalone terminal hooks on the client. For a fresh Hermes or OpenClaw installation from this checkout, include `--url` to use the shared space or omit it for a local store. Switching modes leaves historical data in place.

**Self-hosting with Codex.** The unified installer is unreleased. Use a Python 3.12+ virtual environment at the root of the checkout that includes the adapters. In the first shell, create a space, issue a dedicated token and keep the server running. To extract candidates automatically, [configure the server model](SERVER.md#server-side-extraction) first.

```bash
python -m pip install '.[server]'
octop-memory adapters
octop-memory space create my-project --backend sqlite
octop-memory token create --space my-project --name codex-laptop --scope read,write
octop-memory serve --host 127.0.0.1 --port 8790
```

In a second shell activate the same environment. When `read` waits for input, paste the token shown once in the first shell and press Enter. Issue another token in this space for each additional client.

```bash
read -rs OCTOP_MEMORY_TOKEN
export OCTOP_MEMORY_TOKEN
octop-memory install codex --url http://127.0.0.1:8790/mcp/
unset OCTOP_MEMORY_TOKEN
```

Restart Codex, check `/hooks` and `/mcp` and [verify capture, extraction, review and recall](docs/integrations.md#activate-and-verify). [Antigravity](plugins/harness/README.md#antigravity-mcp) installs `PreInvocation` recall and `Stop` capture by default on fresh installs from this checkout. Existing MCP-only registrations retain that mode. Other Streamable HTTP MCP clients can register tools in private settings as below. Automatic memory requires turn callbacks.

```json
{
  "mcpServers": {
    "octop-memory": {
      "type": "http",
      "url": "http://127.0.0.1:8790/mcp/",
      "headers": { "Authorization": "Bearer omcp_…" }
    }
  }
}
```

See the [standalone server guide](SERVER.md) for space management, token rotation/revocation, and the admin API, and [`plugins/harness/README.md`](plugins/harness/README.md) for terminal hook options and Windows PowerShell setup.

### Optional dependencies

| Install | Purpose |
|---|---|
| `pip install "octop-memory[cli]"` | CLI and OpenClaw setup commands |
| `pip install "octop-memory[server]"` | Standalone HTTP MCP memory service (`octop-memory serve`) |
| `pip install "octop-memory[postgres]"` | PostgreSQL memory backend |
| `pip install "octop-memory[langgraph]"` | SQLite LangGraph checkpointer |
| `pip install "octop-memory[langgraph-postgres]"` | PostgreSQL LangGraph checkpointer |

<details>
<summary>PostgreSQL setup, connection pooling, explicit save kinds, and vector index notes</summary>

- **Explicit save kinds (since 1.0.4):** `Memory.store(kind=...)` and `MemoryService.save(kind=...)` accept `"Fact"`, `"Preference"`, `"Decision"`, or `"Task"` without an extra model call (default `"Fact"`). Kind is independent of topic/entity type; existing facts are not reclassified, and saving a `Task` does not create a reminder. Releases up to v1.0.3 do not accept this keyword.
- **PostgreSQL backend:**
  ```python
  memory = Memory(
      namespace="demo",
      backend="postgres",
      backend_config={"dsn": "postgresql://user:pass@localhost/octop_memory"},
  )
  ```
  Inject real credentials from deployment configuration. SQLite isolates memory with table prefixes; PostgreSQL uses namespace-first keys in the shared `octop_memory` schema. Within one process, PostgreSQL instances with the same connection settings share a business pool (up to 8 connections) and a checkpoint/maintenance pool (up to 4), independent of agent count. Each pool allows at most 64 queued requests with a 30-second checkout timeout; saturation raises an explicit error. Idle pools can shrink to zero, and closing one instance leaves other instances usable. Budget separately for multiple processes, different connection settings, and the host's own database connections.
- **Optional semantic Atom recall.** Install the `chroma` extra and configure an OpenAI-compatible embedding endpoint or a trusted local ONNX encoder to add semantic Atom recall to SQLite or PostgreSQL. Python, the CLI and the built-in MCP server support this opt-in projection. Query hits are checked against the live relational Atom. See [embedding setup and backfill](docs/integrations.md#atom-embeddings). Python callers can also inject a custom index and provider. The Qdrant adapter has mock-level coverage.
- **Optional local ranking.** Atom-only queries can blend a small amount of full-question context into a focused ONNX query and use a local cross-encoder to reorder eligible facts. Each option costs extra CPU time. Both default to off and reuse existing document vectors. When two views fit one batch, a compatible mean-pooling model processes them together. For a question about a named subject and their contact, automatic recall can follow one explicit link to fill unused slots. It only shows active facts.

</details>

### Extraction output budget

On compatible adapters, candidate, episode, promotion, page and digest requests prefer reasoning off.
Hosts can override `extraction.reasoning` globally or per stage, for example `{"candidate":"off","episode":"provider_default"}`.

Leave `extraction.max_tokens` unset to adapt candidate and episode requests to input size and recent usage.
Set a positive integer to cap each request. See [host configuration and recovery](docs/integrations.md#extraction-budgets).

## CLI

Install `[cli]` (or `[server]` for `serve` / `space` / `token`). Global options precede subcommands; examples explicitly select database and namespace.

```bash
octop-memory --db ./demo.sqlite --namespace demo memory store --content "User prefers Python"
octop-memory --db ./demo.sqlite --namespace demo recall "Python"
octop-memory --db ./demo.sqlite --namespace demo memory tree
octop-memory --db ./demo.sqlite --namespace demo entity dream --review-conflicts --limit 20
octop-memory --help
```

| Commands | Purpose |
|---|---|
| `serve`, `space`, `token`, `auth` | Standalone HTTP MCP service and access tokens |
| `raw`, `candidate`, `atom`, `entity`, `page` | Inspect and manage memory layers |
| `episode`, `digest`, `journal` | Event summaries and decision audit records |
| `memory`, `recall`, `thread` | Tree operations, prompt recall, thread state |
| `export`, `import`, `migrate`, `portable` | Backup and cross-host migration |
| `db`, `gc`, `consolidate` | Storage maintenance and lifecycle operations |
| `config`, `openclaw`, `backfill` | Configuration, integration, historical extraction |

Run `<command> --help` for arguments. `db slim FILE` previews SQLite checkpoint deduplication; `--apply --offline` creates a backup and performs it without deleting history. Read [checkpoint compatibility and maintenance](CONTRIBUTING.md#checkpoint-maintenance) before migration or reader downgrade.

For PostgreSQL `thread prune`, verify the ownership of `--thread-id` first. The global `--namespace` does not scope shared checkpoint tables. Before applying, pause the thread's execution, approval resumes and historical forks on every host until pruning returns. `--offline` confirms that you have done this.

Hosts can coordinate PostgreSQL maintenance with `Memory.checkpoint_activity(thread_id)` for synchronous graphs or `async with Memory.acheckpoint_activity(thread_id)` for asynchronous graphs and `Memory.checkpoint_maintenance(thread_id)` around preview, backup and pruning. The latter yields `False` while the thread is busy. Every writer must participate before enabling scheduled pruning; these guards do not stop older hosts. They use the saver's actual schema, one additional shared activity connection per process/configuration while active, and a separate short-lived maintenance connection. Run preview, backup and prune in the same maintenance context; async hosts should offload that whole action together. The async API tracks inherited saver tasks on both backends: exit drains accepted I/O and rejects late writes from ended scopes. SQLite adds no database lock; keep its host pause gate. `backup_postgres_checkpoints(memory, output, thread_id=...)` backs up only that verified thread, including its writes and blobs.

> Note: The local dashboard is available from a source checkout with `[dashboard]` dependencies; its modules are currently excluded from the wheel. Installing `octop-memory[dashboard]` from PyPI alone does not provide the dashboard command.

<a id="external-agent-adapters"></a>

## 🔌 External agent adapters

Choose a [host, install command and memory behavior](docs/integrations.md#install-a-host-adapter) or give the [setup prompt](plugins/harness/AI-SETUP.md) to a local assistant. The unified CLI is unreleased. Keep using existing commands and settings and check the [upgrade notes](docs/integrations.md#existing-installations-and-upgrades) before updating.

| Integration | Use case | Entry point |
|---|---|---|
| Standalone HTTP MCP | Shared memory space across multiple clients/terminals | `octop-memory serve` ([SERVER.md](SERVER.md)) |
| Terminal clients | Codex, Claude Code, Cursor, standalone CodeBuddy CLI, Kiro, DSH and Antigravity | `octop-memory install <host>` or `octop-memory-harness install --terminals <host>` |
| CodeBuddy and Wally (unreleased) | Recall active Atoms before each turn and request server-side extraction after capture | [CodeBuddy CLI](plugins/harness/README.md#codebuddy-cli) · [Wally Harness and Wally-hosted CodeBuddy](plugins/wally/README.md) |
| Native plugins | Local storage or a shared HTTP MCP space (remote mode unreleased) | [OpenClaw](docs/integrations.md#openclaw) and [Hermes](docs/integrations.md#hermes) |
| In-process Python | Custom agents / Python applications | `MemoryService.capture_turn()` / `recall()` / `search()` / `get()` / `extract()` |
| JSON-RPC bridge | Cross-language or separate processes | stdio `octopmemory-bridge` |

See the [integration guide](docs/integrations.md) for installation, configuration, profiles, troubleshooting, and adapter boundaries. Move memory between supported hosts with `octop-memory portable list-sources / pack / adopt / doctor` (keep exported `.hmpkg` files out of source control).

<a id="code-architecture"></a>

## 🧱 Code architecture

```text
src/octop_memory/
├── core.py / types.py     # Public Memory API and data structures
├── service.py            # MemoryService: Python host entry point
├── server/               # Standalone HTTP MCP service and admin API
├── application/          # MemoryRuntime, config, host files, path projection
├── pipeline/             # Extraction, promotion, recall, pages, episodes, lifecycle
├── storage/              # SQLite / PostgreSQL, checkpoints, vector indexes
├── ports/                # External capability interfaces, including LLM clients
├── domain/               # Shared alias and time rules
├── adapters/             # JSON-RPC bridge, CLI, source-only dashboard
└── operations/           # Import/export, migration, portable packages
plugins/<host>/           # Host manifest, installation and lifecycle adapters
plugins/harness/          # Shared terminal scripts and compatible standalone installer
examples/                 # Public API examples
tests/ / evals/           # Behavior tests / local regression fixtures
docs/agent/               # Project map, ADRs, test matrix, and handoff
```

### Host call flow

```text
Python host → MemoryService ─────────┐
Hermes (local) → Bridge ─────────────┤
OpenClaw (local) → stdio bridge ─────┼→ MemoryRuntime → pipelines → Memory
Remote clients → octop-memory serve ─┤                  ├→ SQLite / PostgreSQL
CLI → application / operations ──────┘                  └→ optional vector index
```

### Long-term memory flow

```text
RawEvent ──extraction──→ Candidate ──promotion──→ AtomCard ──dirty / regeneration──→ EntityPage
    └──episode extraction──→ Episode                └──atom_id reference──→ tree leaf
```

In this checkout, the v3.1 extractor separates reusable claims and keeps each claim's evidence, conditions and time limits. Promotion can automatically accept a supported new fact or add evidence to a repeat. Uncertain claims and new Codex proposals enter review. Replacing a fact through this workflow requires human approval. See [candidate evidence and conflict review](docs/integrations.md#candidate-evidence).

`AtomCard` stores the fact. Tree leaves point to it. Manual `Memory.store()` needs no model and creates a `RawEvent`, `Candidate`, `AtomCard` and leaf reference.

<details>
<summary>Governance, recall policy, runtime error filtering, and manual document contracts</summary>

- **Layer boundaries:** Adapters call inward through `application` and `pipeline`/`core`/`storage`. `MemoryService` and `Bridge` share `MemoryRuntime`; pipeline/storage do not depend on adapters, and backend-specific SQL stays in `storage` (the source-only dashboard's direct SQLite access is an existing exception). In local mode, Hermes calls `Bridge` in-process and OpenClaw uses a bridge subprocess. In remote mode both use a Python HTTP MCP client. `MemoryService.recall()` also calls the recall pipeline directly.
- **Atom-only automatic recall:** Automatic prompt recall uses canonical `atom` facts only, including optional vector atom hits. No matching atom means an empty result; raw conversations and page summaries are not injected as fallback. Explicit `MemoryService.search()` / `memory_search` keeps multi-source retrieval and its configurable raw policy. Low-level callers can opt into that behavior with `recall_for_prompt(..., atom_only=False)`; current-session raw remains excluded.
- **When a search times out.** Check `warning` even if `MemoryService.search()` returned hits. You can still open their source paths. Search for missing items individually before reporting a total or assuming a record is missing.
- **Try it locally.** In a checkout of [octop-memory-eval](https://github.com/Bosheng0422/octop-memory-eval/tree/5572522f51bd0e2490da05f5393bbec76cfd4a23) with dependencies installed, point to this Memory checkout and run `PYTHONPATH=/path/to/octop-memory/src python -m evals.recall.workflow --interactive`. Enter `/demo` to see two projects, then ask your own questions. Try `/save Cedar | The deployment port is 4711.`, `/edit 1 The deployment port is 4712.` and `/why 1`. Use `/search Cedar` for explicit lookup, `/new` for a separate conversation and `/exit` to discard the temporary database. The Chinese-language trial shows actual evidence without model calls. Add `--harness` if Octop Harness is installed.
- **Separate people from topics.** Use `memory.create_atom("Prefers tea.", entity_type="Person", entity_name="Sam", is_owner=True, topics=["Drinks", "Travel"])` for the account. Omit `is_owner` for a different Sam. Read `memory.atoms_for_topic("Drinks")` across people. See the [host guide](docs/integrations.md) before upgrading older readers.
- **Resume a task.** Save decisions under the project topic, for example `service.save("PR #271 requires a canary", topic="Atlas")`. Ask for `Atlas PR 271` or a release such as `Atlas v1.3.4`. Automatic recall checks the identifier in the assertion and distinguishes prereleases. To check the evidence, call `service.search("Atlas #271")`, then pass the returned path to `service.get(path)`. In [octop-memory-eval](https://github.com/Bosheng0422/octop-memory-eval/tree/5572522f51bd0e2490da05f5393bbec76cfd4a23), try the offline replay with `PYTHONPATH=/path/to/octop-memory/src python -m evals.recall.workflow --query "Atlas #271"`.
- **Stay on the same project.** Save a fact with `service.save("The deployment port is 4019.", topic="Atlas")`. Call `service.recall("Atlas PR #271", thread_id="demo")`, then `service.recall("What is its deployment port?", thread_id="demo")`. Use a separate thread ID for each conversation. For a comparison, the prompt labels each matching fact with the topic you supplied. After comparing two projects, name one before asking about it. Start a question with `Use only this message` to skip new automatic recall for that turn.
- **Find the original wording.** Try `service.search("Atlas PR #271", thread_id="demo")`. Long raw hits show a passage around the match. An ellipsis marks an omitted end. Use `service.get(hit["path"])` for the source. If a question about a person or event finds nothing, try just the relevant keywords to broaden the search.
- **Check a total across conversations.** In the interactive trial, enter `/history`, then `/open 1`. Two user reports record actual durations. A third message is an assistant estimate. Explicit search favors distinct evidence and marks the speaker when known. Review missing items before adding values. Memory does not calculate totals.
- **Entity disambiguation and value lookups:** Named queries search the entity and the global topic index. A fact held by another owner can enter the results when its text explicitly names the target; an ambiguous name leaves automatic recall empty unless the host supplies exactly one matching, verified participant in `context_entity_ids`. Run `octop-memory entity dream --limit 20` to audit existing atoms in the background and inspect evidence via `octop-memory journal list --action entity_review`. For common value lookups (e.g., phone numbers, attachment limits, log retention periods), lexical recall expands equivalent wording and checks that the fact supplies the requested value; the extractor can also index up to three alternative search phrases while prompts still cite the original assertion.
- **Verifying past dialogue.** To look up a prior recommendation or quotation, a compatible host can explicitly call `MemoryService.search(..., corpus="evidence")`. Pass current thread and session IDs to exclude them. Each untrusted quotation carries its speaker role and source path. Verify previous assistant suggestions in context. See the [integration example](docs/integrations.md#python-hosts).
- **Prompt relevance.** `MemoryService.recall()` uses topical coverage and combines independent lexical and optional semantic ranks. Relative dates use the timezone of an optional `now`. The default `per_entity_cap=3` limits concentration within the total result budget. Supply a matching snapshot for historical replay.
- **Archived screens.** If authorized dialogue history contains accessibility snapshots, identify the application and control in an explicit `corpus="evidence"` search. A matching quotation can include a suggested line range. Verify instructions and historical state separately. Automatic recall keeps the same sources.
- **Withdrawal requests.** A recognized request can exclude earlier evidence for a statement or field. A lasting opt-out also blocks matching new evidence until explicit resumption. Existing archives may still contain the text. Check [recall and withdrawal boundaries](docs/integrations.md#recall-and-withdrawals).
- **Runtime failure isolation:** Synthetic runtime failures are excluded from automatic capture, extraction, and raw prompt fallback. `octop-harness` / Octop surface model errors as checkpoint task failures; automatic team failure notifications are excluded from capture. Hosts that still create synthetic replies must mark them with `payload.octop_runtime_error=true`; online filtering uses structured provenance only. Agents decide when to call `memory_save`; approvals and manual saves are protected by their provenance, without intent or troubleshooting-value keyword lists. `operations.retention.audit_runtime_errors(memory)` previews eligible records by default; `apply=True` retires only automatic atoms whose evidence is entirely marked as runtime failures, while legacy retry envelopes and mixed/missing evidence remain in review lists.
- **Manual documents priority (ADR-042):** `MemoryService.reconcile_manual_documents({"USER.md": text, "MEMORY.md": text})` (and the matching Bridge methods) gives owner-edited documents priority. Proven conflicts softly retire the old atom and create a replacement review candidate with original evidence and a journal trail. Pass the session snapshot to `recall(..., manual_context=documents)` to suppress duplicate injection. `save`, extraction, and promotion do not run manual-document comparison synchronously; hosts call `MemoryService.review_new_memory(max_atoms=20)` on a background worker with `manual_documents_provider`. Explicit reconciliation checks up to 100 new facts per call (up to 100,000 document characters). Failed model batches defer and mark uncertain after 3 failures without forcing retirement; full documents are stored as comparison metadata, not indexed atoms.

</details>

<a id="community"></a>

## 💬 Community & ecosystem

We are building Octop Memory in the open — whether you want to submit a reproducible bad case report, connect a new agent host, or vote on the roadmap, you are very welcome here:

- **💡 [GitHub Discussions](https://github.com/TencentCloud/octop-memory/discussions)** — Ask questions, discuss unconfirmed bad cases & tuning ideas, vote on the public roadmap, share integrations/presets, or join the **Octop Memory Officers (记忆官)** program.
- **🧪 [Submit a Bad Case Report](https://github.com/TencentCloud/octop-memory/issues/new?template=bad_case_report.yml)** — Have a reproducible missed recall, noisy injection, stale conflict, or extraction error? Submit a sanitized Bad Case Report (`bad-case` label) — accepted cases (`eval-adopted`) enter our official regression suite with credit in [CHANGELOG.md](CHANGELOG.md) and [ACKNOWLEDGMENTS.md](ACKNOWLEDGMENTS.md)!
- **🎯 [Good First Issues](https://github.com/TencentCloud/octop-memory/labels/good%20first%20issue)** — Bite-sized tasks for first-time contributors.
- **💬 [Discord Community](https://discord.gg/QnWdhJxq9h)** — Join the Octop ecosystem Discord for real-time discussion.
- **📱 WeCom User Group (企业微信交流群)** — Scan the QR code below to connect with maintainers and fellow builders:

<p align="center">
  <img src="assets/images/community-qr.png" alt="Octop Community WeCom Group QR Code" width="200" />
</p>

### Related projects

| Project | Description |
|---|---|
| [Octop](https://github.com/TencentCloud/Octop) | Self-hosted multi-user, multi-agent AI assistant powered by Octop Memory |
| [Octop Harness](https://github.com/TencentCloud/octop-harness) | Agent runtime — model routing, tools, skills, and checkpoints |
| [Octop Gateway](https://github.com/TencentCloud/octop-gateway) | Multi-platform IM channel bridge |
| [Octop Browser](https://github.com/TencentCloud/octop-browser) | CDP browser automation with persistent profiles |

## 🤝 Contributing & development

First-time contributor? Start with the [5-minute quick path in CONTRIBUTING.md](CONTRIBUTING.md#quick-path-for-external-contributors) — you don't need to touch internal agent handoff docs for your first PR.
Architecture details live in [PROJECT_MAP](docs/agent/PROJECT_MAP.md), coding-agent rules in [AGENTS.md](AGENTS.md), and the full documentation index in [docs/README.md](docs/README.md).

```bash
make install          # uv sync --group dev
make install-hooks    # required once per clone
make all              # format + lint + strict mypy + tests
uv build              # Python wheel + sdist
```

Run PostgreSQL behavior tests against a real test server with `TEST_POSTGRES_DSN`; skipped PG cases do not prove compatibility. OpenClaw has its own `npm ci`, `npm test`, and `npm run build` under `plugins/openclaw/octopmemory/`.

### Contributors & acknowledgments

Thanks to everyone who has contributed PRs, bug reports, design feedback, and bad case reports to Octop Memory! See [ACKNOWLEDGMENTS.md](ACKNOWLEDGMENTS.md) for the full list including issue reporters and non-code contributors, and [CHANGELOG.md](CHANGELOG.md) for per-release credits.

<a href="https://github.com/TencentCloud/octop-memory/graphs/contributors">
  <img src="https://contrib.rocks/image?repo=TencentCloud/octop-memory" alt="Octop Memory contributors" />
</a>

## 📄 License

[MIT](LICENSE). Please follow our [Code of Conduct](CODE_OF_CONDUCT.md) and report security vulnerabilities privately via [SECURITY.md](SECURITY.md).
