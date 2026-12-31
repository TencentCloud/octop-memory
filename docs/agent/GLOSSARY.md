# GLOSSARY.md

Core terminology only; see [PROJECT_MAP](PROJECT_MAP.md) for modules and data flows. Preserve code identifiers verbatim.

| Term | Meaning |
|---|---|
| octop-memory / octop_memory / octopmemory | Project/distribution name / Python package / host plugin ID |
| Engineering maintenance loop | Clarify in text → implement minimally → validate → update project knowledge; not a new task diary |
| Memory / MemoryBackend | Public storage API / shared SQLite and PostgreSQL contract |
| octop_memory MemoryRuntime | `application.runtime.MemoryRuntime`: host-neutral orchestration shared by MemoryService and Bridge |
| octop_harness MemoryRuntime | `memory.runtime.MemoryRuntime`: adapts Memory/Service, models, tools, middleware, and resource lifecycle to agents; distinct from this library's class |
| Host adapter | Host-specific registration, message mapping and lifecycle callbacks declared by `plugins/<host>/adapter.json` |
| Terminal installer | The compatibility package `octop-memory-harness` renders and deploys terminal integration scripts. The separate Octop Harness project owns agent execution. |
| Bridge | JSON-RPC adapter. OpenClaw uses stdio and local Hermes reuses the runtime in process. |
| RemoteMemory | Shared HTTP MCP client for native hosts. Each private connection selects one service space. The storage backend belongs to the service. |
| octop-memory-harness | Client installer in `plugins/harness`. Installs client hooks or native integrations for the terminal hosts in the adapter catalog. Separate from this library wheel and from `octop-harness` |
| Raw window | An overlapping range of projected searchable text, identified by parent event and offset. The immutable event remains authoritative. |
| Adaptive tool search | Explicit lookup that can combine indexed passages and message matches by event ID, then rank raw excerpts, facts and page headlines within one result and token budget. |
| RawEvent / L0 | Immutable source evidence, subject to capture-policy filtering |
| Cross-encoder | Optional local classifier that reads the query and one eligible Atom assertion together and scores relevance. It has no authority to admit a fact or validate its truth. |
| Evidence continuation | A bounded Atom lookup for the second part of a question, following a visible relationship to one person. |
| Candidate / L1 | Extraction result awaiting review/promotion, with evidence references |
| `basis` / `retention` | Unreleased Candidate labels for how a claim is supported and how long it applies. A dated event alone cannot set a lasting preference. |
| Proposal receipt | Ordered references to facts already processed for a caller and turn. An eligible supplement adds a distinct property without reconsidering earlier decisions. |
| Proposal relation | The model's suggested relationship to prior evidence. `new`, `repeat`, `change`, `conflict` and `exception` distinguish independent, repeated, corrected, unresolved and temporary claims. Only a reviewer can approve a replacement. |
| Property key | Normalized `scope` and `aspect` within a resolved entity. Optional for older Candidates. A topic groups related facts independently. |
| Evidence review | A `needs_review` Candidate with an `evidence review:` reason. A source check failed or the model deferred. Age alone cannot promote it. |
| Prompt quotation | An explicitly requested, untrusted excerpt with raw source ID, role and timestamp, occupying at most the final recall slot. |
| AtomCard / L2 | Canonical fact; corrections append a successor and invalidate the old fact |
| Episode / L2.5 | Personal diary entry for dedicated readers, digests and proactive care. General memory search excludes these summaries. Absolute times use aware UTC. |
| Entity / EntityPage / L3 | Entity anchor / versioned, regenerable consolidated page |
| Person | A human subject, identified by entity ID. `is_owner` marks the account in this namespace. Legacy User decodes to an owner Person. A speaker is the author of a raw event. |
| Role end date | First day on which an earlier employment term no longer applies. Independent of speaker roles and host permissions. |
| Topic | A normalized label linked to Atoms across subjects. Page keywords and diary labels do not create these links. |
| journal / L4 | Business decisions and selected lifecycle records; not a log of every SQL operation |
| root / branch / leaf | Organization-tree levels; leaves reference facts through atom_id |
| source | Automatic prompts accept active Atoms, including semantic hits. Explicit search may include raw, page headlines and other configured sources |
| host file / virtual path | Indexed snapshot of host Markdown / readable path projected from a database record; tool access does not imply prompt injection |
| raw_policy | Explicit multi-source raw participation policy, default fallback. Automatic injection does not include raw |
| extraction cursor | Meta key `extracted_ids/v1/<session>`; indicates candidate extraction committed, not that promotion/page/Episode stages all completed |
| summary_version / mutation_version | Page generation/edit version / storage-managed mutation revision; the latter rejects stale generation writebacks |
| manual_documents / manual_context | Current files for semantic governance / actual session snapshot for recall deduplication; governance does not refresh chat context |
| uncertain | Compared but inconclusive active assertions, tracked by assertion hash; neither complete nor unexamined |
| scheduler / review worker | Immediately returning post-save enqueue callback / host background task that calls synchronous review |
| namespace | Memory isolation identity: SQLite table prefix or namespace key in PostgreSQL's shared schema |
| checkpoint_ns | LangGraph execution-flow namespace, distinct from the memory namespace |
| retention / vacuum | Deleting history according to retention rules / maintaining physical storage space; not interchangeable |
| Entity dreaming | Bounded background review of active atoms, ownership evidence and possible aliases. Findings live in the decision journal under `entity_review`. |
| Evidence corpus | Explicit search of eligible dialogue quotations, carrying speaker and path. A hit signals retrieval, not endorsement. |
| Withdrawal receipt | Opaque, scoped record of a statement or field restriction. A cutoff excludes earlier evidence. A persistent stop also covers new statements until resumed. |
| Protected migration | Unreleased JSONL v2 stream carrying validated retention records with the selected source tables. The portable package can contain this stream. |
| Thread focus | Recently resolved entities for one conversation. A recognized switch clears old focus and a tie cannot resolve a bare pronoun. |
| Verified participant | Host-provided entity ID that can narrow an explicit name collision in the current namespace. It grants no access rights. |
| VectorIndex | Optional retrieval augmentation; does not replace the relational backend |
| ADR | Design decision with a stable number, rationale, costs, and supersession relationships |
