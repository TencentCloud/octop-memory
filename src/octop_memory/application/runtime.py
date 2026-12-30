"""Host-neutral memory runtime shared by in-process and JSON-RPC adapters."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from collections import OrderedDict
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from itertools import pairwise
from typing import TYPE_CHECKING, Any

from octop_memory.application.config import (
    DEFAULT_CAPTURE_CFG,
    DEFAULT_EXTRACTION_CFG,
    DEFAULT_PRIVACY_CFG,
    DEFAULT_RECALL_CFG,
    MemoryRuntimeConfig,
    coerce_runtime_config,
    normalize_extraction_rule,
)
from octop_memory.application.host_files import HostFilesIndex
from octop_memory.application.path_projection import (
    PathRef,
    excerpt_metadata,
    parse_path,
    raw_event_path,
    raw_to_path,
    render_atom_md,
    render_page_md,
    render_raw_md,
    slice_lines,
)
from octop_memory.application.short_reply import admit_short_reply, inherited_fields, is_contextual_reply
from octop_memory.domain.capture import limit_content, protect_delivery
from octop_memory.domain.disclosure import OMITTED, permitted_prefix
from octop_memory.domain.retention import (
    OriginReader,
    ReplyParentReader,
    answer_field,
    citation_controls,
    eligible_history,
    eligible_origins,
    extraction_evidence,
    instruction_view,
    is_runtime_error,
    reply_field_key,
    speaker_text,
    stopped_content,
    withdrawal_receipts,
    withdrawal_target,
)
from octop_memory.pipeline.episode import EpisodeExtractor
from octop_memory.pipeline.extractor import CandidateExtractor
from octop_memory.pipeline.page.regenerator import eligible_entity_page, regenerate_dirty
from octop_memory.pipeline.promotion import PromotionWorker
from octop_memory.pipeline.promotion.llm_hook import ModelEscalationHook
from octop_memory.pipeline.recall import recall_with_status
from octop_memory.pipeline.recall.adaptive import visible_episode
from octop_memory.pipeline.recall.budget import DEFAULT_TOTAL_TOKENS, estimate_tokens
from octop_memory.pipeline.recall.evidence import PromptEvidencePolicy, search_evidence
from octop_memory.pipeline.recall.observations import is_observation
from octop_memory.pipeline.recall.suppress import jaccard
from octop_memory.pipeline.recall.timeout import DEFAULT_TOTAL_BUDGET_MS, TimeoutExceededError, with_deadline
from octop_memory.ports.llm import LLMClient, NoopLLMClient, OpenAICompatClient
from octop_memory.ports.llm._protocol import LLMClientError
from octop_memory.ports.llm.reasoning import configure_reasoning
from octop_memory.storage.backends import SearchIndexUpgradeRequired
from octop_memory.storage.driver_errors import REPORTABLE_ERRORS
from octop_memory.types import RawEvent

if TYPE_CHECKING:
    from octop_memory.core import Memory

logger = logging.getLogger(__name__)

_CJK_UNICODE_START = 0x4E00
"""Start of the CJK Unified Ideographs Unicode block."""
_CJK_UNICODE_END = 0x9FFF
"""End of the CJK Unified Ideographs Unicode block."""
_ISO_DATE_LEN = 10
"""Length of an ISO 8601 date string (YYYY-MM-DD)."""

_MAX_TRACKED_SESSIONS = 16
"""LRU cap for the per-session extracted-event-id sets.

The TS shell triggers ``extract`` after every agent_end, so the same
session is re-extracted many times; tracking which raw event ids each
session has already fed through the extractor makes repeat calls cheap
(``no_new_events``) instead of burning an LLM call per turn."""

_EXTRACTED_IDS_META_PREFIX = "extracted_ids/v1/"
"""Meta key prefix for the durable per-session extracted-event-id cursor.

The in-memory ``_extracted_ids`` LRU is lost on restart; persisting each
session's set in ``{ns}_meta`` lets extraction resume incrementally instead of
re-feeding the whole backlog after every restart (#25)."""


SECRET_PATTERNS = [
    re.compile(r"sk-[A-Za-z0-9_-]{8,}"),
    re.compile(r"(?i)(api[_-]?key|token|secret|password)\s*[:=]\s*[^\s,;]+"),
]


# ---------------------------------------------------------------------------
# Memory runtime
# ---------------------------------------------------------------------------


class MemoryRuntime:
    """Host-neutral operations over a :class:`Memory` instance."""

    def __init__(
        self,
        memory: Memory,
        *,
        host_files: HostFilesIndex | None = None,
        config: MemoryRuntimeConfig | dict[str, Any] | None = None,
        llm: LLMClient | None = None,
        manual_documents_provider: Callable[[], dict[str, str]] | None = None,
    ) -> None:
        """Construct a runtime.

        Args:
            memory: backing :class:`Memory` instance.
            host_files: optional :class:`HostFilesIndex` for D51-C / D52-C
                real-file paths (``MEMORY.md`` / ``memory/YYYY-MM-DD.md`` /
                ``DREAMS.md``). When ``None``, ``memory_get`` against host paths
                raises ``_HostFileUnavailableError`` and ``memory_search`` only
                consults SQLite-backed atoms / tree nodes / raw events.
            llm: optional explicit :class:`LLMClient` for tests or host
                adapters. When ``None`` the client is built from the
                ``llm`` block of ``config`` (OpenAI-compatible endpoint),
                falling back to :class:`NoopLLMClient` — ``extract`` then
                degrades to ``failure_reason`` instead of erroring.
        """
        self._memory = memory
        self._host_files = host_files
        self._config = coerce_runtime_config(config)
        self._llm = llm if llm is not None else _build_llm_client(self._config.llm)
        self._llm_configured = not isinstance(self._llm, NoopLLMClient)
        if self._llm_configured:
            self._llm = configure_reasoning(self._llm, self._extraction_cfg().get("reasoning"))
        self._manual_documents_provider = manual_documents_provider
        # session_id → ids of raw events already fed to the extractor.
        # See _MAX_TRACKED_SESSIONS for why this exists.
        self._extracted_ids: OrderedDict[str, set[str]] = OrderedDict()

    @property
    def llm(self) -> LLMClient:
        """The LLM client used by extraction and page regeneration."""
        return self._llm

    @property
    def llm_configured(self) -> bool:
        """True when the runtime has a real LLM instead of ``NoopLLMClient``."""
        return self._llm_configured

    # ------------------------------------------------------------------
    # Operations
    # ------------------------------------------------------------------

    def reconcile_manual_documents(
        self, params: dict[str, Any], *, is_current: Callable[[], bool] | None = None
    ) -> dict[str, Any]:
        """Shared in-process/RPC manual-document governance operation."""
        from octop_memory.operations.retention import reconcile_manual_documents

        documents = params.get("documents")
        if not isinstance(documents, dict) or any(
            not isinstance(k, str) or not isinstance(v, str) for k, v in documents.items()
        ):
            raise ValueError("documents must map filenames to text")
        raw_limit = params.get("maxAtoms", 100)
        if isinstance(raw_limit, bool) or not isinstance(raw_limit, int) or raw_limit < 1:
            raise ValueError("maxAtoms must be a positive integer")
        return reconcile_manual_documents(
            self._memory,
            documents,
            llm=self._llm if self._llm_configured else None,
            is_current=is_current,
            max_atoms=raw_limit,
        )

    def manual_document_review_status(self, params: dict[str, Any]) -> dict[str, Any]:
        """Read audit status without changing memory or calling a model."""
        from octop_memory.operations.retention import manual_document_review_status

        documents = params.get("documents")
        if documents is not None and (
            not isinstance(documents, dict) or any(not isinstance(v, str) for v in documents.values())
        ):
            raise ValueError("documents must map filenames to text")
        return manual_document_review_status(self._memory, documents)

    def review_new_memory(self, *, max_atoms: int = 20) -> dict[str, Any] | None:
        """Audit entity assignments and check one background batch against current owner files.

        Callers on a chat turn must not wait for this. The host drains a
        bounded batch after the save returns. An explicit
        ``reconcile_manual_documents`` call still uses its own limit.
        """
        from octop_memory.pipeline.lifecycle.dreaming import run_entity_dreaming

        try:
            run_entity_dreaming(self._memory, limit=max_atoms)
        except REPORTABLE_ERRORS:
            logger.warning("Entity review after memory write is unavailable", exc_info=True)
        provider = self._manual_documents_provider
        if provider is None:
            return None
        try:
            documents = provider()
            if not any(body.strip() for body in documents.values()):
                return None
            return self.reconcile_manual_documents(
                {"documents": documents, "maxAtoms": max_atoms},
                is_current=lambda: provider() == documents,
            )
        except REPORTABLE_ERRORS:
            logger.warning("Manual-document review after memory write is unavailable", exc_info=True)
            return {"status": "unavailable"}

    def stats(self, params: dict[str, Any]) -> dict[str, Any]:
        """Return status data for `openclaw octopmemory status`."""
        _ = params
        return {
            "namespace": self._memory.namespace,
            "counts": self._memory.backend.count_stats(),
            "config": {
                "profile": self._config.profile,
                "mode": self._config.mode,
                "recall": self._recall_cfg(),
                "capture": self._capture_cfg(),
                "privacy": self._privacy_cfg(),
                "extraction": self._extraction_cfg(),
                # NEVER echo api_key here — stats output lands in logs.
                "llm": {
                    "configured": self._llm_configured,
                    "endpoint": self._config.llm.get("endpoint") or self._config.llm.get("base_url"),
                    "model": self._config.llm.get("model"),
                    "model_heavy": self._config.llm.get("model_heavy"),
                },
            },
            "host_files": self._host_files.stats() if self._host_files is not None else None,
        }

    def reindex(self, params: dict[str, Any]) -> dict[str, Any]:
        """Force a host-files scan for `openclaw octopmemory reindex`."""
        _ = params
        if self._host_files is None:
            raise ValueError("reindex: host_files watcher is not enabled")
        if self._host_files.root is None:
            raise ValueError("reindex: host_files root is unknown")
        report = self._host_files.scan_once(self._host_files.root)
        return {
            "scanned": report.scanned,
            "indexed": report.indexed,
            "removed": report.removed,
            "skipped_binary": report.skipped_binary,
            "host_files": self._host_files.stats(),
        }

    def prompt_evidence_policy(self) -> PromptEvidencePolicy | None:
        """Resolve the host's restrictions for an explicit prompt evidence request."""
        recall = self._recall_cfg()
        privacy = {**self._privacy_cfg(), "redact_secrets": True}
        roles = self._capture_cfg()["include_roles"]
        if (
            recall["raw_policy"] not in ("always", "fallback")
            or recall["host_files_policy"] not in ("include", "off")
            or privacy["store_raw_content"] is not True
            or not isinstance(roles, (list, tuple))
        ):
            return None

        def permits(event: RawEvent) -> bool:
            # Old imports may predate both the capture policy and redaction.
            # Screen the complete message before exposing even a short excerpt.
            role = "user" if event.event_type == "user_message" else "assistant"
            return (
                role in roles
                and not event.payload.get("content_redacted")
                and _prepare_content(event.content, privacy) == event.content
                and "[REDACTED]" not in event.content
                and "[memory] Earlier in this workspace" not in event.content
                and "## Memory Recall" not in event.content
            )

        return PromptEvidencePolicy(
            mode=recall["raw_policy"],
            min_coverage=_coerce_ratio(recall.get("min_token_coverage")),
            permits=permits,
        )

    def memory_search(self, params: dict[str, Any], *, active_search: bool = False) -> dict[str, Any]:
        """Run multi-source recall and return ``memory_search``-shaped hits.

        OpenClaw schema (memory-core/index.ts MemorySearchSchema), plus
        our additive ``thread_id`` extension::

            { query: string!, maxResults?: int>=1, minScore?: number,
              corpus?: "memory" | "wiki" | "all" | "sessions" | "evidence",
              thread_id?: string, session_id?: string, atomOnly?: boolean }

        ``thread_id`` enables the M4 thread features: co-reference
        resolution against the active-entity stack ("那个项目怎么样"). The TS shell passes the
        session key it received at tool-registration time.

        Automatic prefetch sets ``atomOnly=True`` to restrict retrieval to
        canonical atoms and skip host-file results. Explicit tools omit it.

        We project our :class:`RecallResult` snippets onto::

            { hits: [
                { path, score, snippet, layer, role_hint, occurred_at, source_id },
                ...
              ],
              total: int,
              empty_reason: str | null,
              warning?: str
            }
        """
        query = params.get("query")
        if not isinstance(query, str) or not query.strip():
            raise ValueError("memory_search: 'query' must be a non-empty string")
        recall_cfg = self._recall_cfg()
        max_results = _coerce_positive_int(
            params.get("maxResults"),
            default=int(recall_cfg["default_max_results"]),
            name="maxResults",
        )
        # ``minScore`` is honoured in M5+; the M4 reranker scores aren't
        # directly comparable to embedding similarity scores, so we
        # accept the param and silently ignore it for now (rather than
        # error — agents will pass it through).
        _ = params.get("minScore")
        corpus = params.get("corpus") or recall_cfg["default_corpus"]
        explicit_evidence = params.get("corpus") == "evidence"
        if not explicit_evidence and corpus not in {"memory", "wiki", "all", "sessions"}:
            raise ValueError(f"memory_search: unknown corpus {corpus!r}")
        thread_id = params.get("thread_id")
        if thread_id is not None and not isinstance(thread_id, str):
            raise ValueError("memory_search: 'thread_id' must be a string or null")
        thread_id = thread_id or None
        session_id = params.get("session_id")
        if session_id is not None and not isinstance(session_id, str):
            raise ValueError("memory_search: 'session_id' must be a string or null")
        atom_only = params.get("atomOnly", False)
        if not isinstance(atom_only, bool):
            raise ValueError("memory_search: 'atomOnly' must be a boolean")

        hits: list[dict[str, Any]] = []

        host_files_policy = recall_cfg["host_files_policy"]
        raw_policy = recall_cfg["raw_policy"]

        if explicit_evidence:
            # Only a deliberate tool invocation can access original dialogue.
            # Never widen automatic injection, a files-only profile or a raw ban.
            if (
                atom_only
                or raw_policy not in {"fallback", "always", "adaptive"}
                or host_files_policy == "only"
                or not self._privacy_cfg()["store_raw_content"]
            ):
                return {"hits": [], "total": 0, "empty_reason": "raw_disabled"}
            scope = frozenset(key for key in (thread_id, session_id) if key)
            try:
                records = with_deadline(
                    lambda: search_evidence(
                        self._memory,
                        query,
                        limit=max_results,
                        scope=scope,
                        min_coverage=_coerce_ratio(recall_cfg.get("min_token_coverage")),
                    ),
                    stage="evidence",
                    budget_ms=DEFAULT_TOTAL_BUDGET_MS,
                )
            except TimeoutExceededError:
                return {"hits": [], "total": 0, "empty_reason": "timeout"}
            except SearchIndexUpgradeRequired as exc:
                return {"hits": [], "total": 0, "empty_reason": str(exc), "warning": str(exc)}
            hits = [
                {
                    "path": raw_to_path(event),
                    "snippet": snippet,
                    **_observation_range(event, snippet),
                    "layer": "raw",
                    "role_hint": "user" if event.event_type == "user_message" else "assistant",
                    "occurred_at": event.timestamp.isoformat(),
                    "source_id": event.id,
                    "score": None,
                }
                for event, snippet in records
            ]
            return {"hits": hits, "total": len(hits), "empty_reason": None if hits else "no_matches"}

        adaptive = False
        upgrade_hint = None
        incomplete = False

        # Layer 1: SQLite-backed atom / raw recall. Skipped when
        # the agent explicitly asks for sessions/host files, or when the
        # profile forces host_files_policy="only".
        if corpus in {"all", "memory"} and host_files_policy != "only":
            if not atom_only and raw_policy != "never" and not self._memory.raw_search_index_ready():
                upgrade_hint = str(SearchIndexUpgradeRequired())
                raw_policy = "never"
            # Tool callers may wait for network inference. Automatic prefetch
            # keeps the prompt path's original deadline, including when atomOnly.
            budget_ms = DEFAULT_TOTAL_BUDGET_MS
            managed = self._memory.managed_embedding
            if managed is not None and (active_search or not atom_only):
                budget_ms += managed.query_budget_ms
            if raw_policy == "adaptive" and not self._privacy_cfg()["store_raw_content"]:
                raw_policy = "never"
            adaptive = not atom_only and raw_policy == "adaptive"
            result, incomplete = recall_with_status(
                self._memory,
                query,
                thread_id=thread_id,
                session_id=session_id,
                limit=max_results if adaptive else max_results * 3,
                # Another session or process can edit the same namespace.
                # Explicit lookups must see the current evidence.
                cache=None,
                total_budget_ms=budget_ms,
                raw_policy=raw_policy,
                atom_only=atom_only,
                active_search=active_search,
                min_token_coverage=_coerce_ratio(recall_cfg.get("min_token_coverage")),
            )
            for snip in result.snippets:
                hits.append(
                    {
                        "path": _project_snippet_path(snip),
                        "score": None,  # rerank scores not exported yet (D38 internal)
                        "snippet": snip.text,
                        "layer": snip.layer,
                        "role_hint": snip.role_hint,
                        "occurred_at": snip.timestamp_iso,
                        "source_id": snip.source_id,
                    }
                )

        # Layer 2: D51-C host-files index. Surfaces ``MEMORY.md`` /
        # ``memory/YYYY-MM-DD.md`` / ``DREAMS.md`` content the host
        # silent-turn or user wrote outside our SQLite path. We append
        # AFTER the SQLite layer so highly-ranked atoms still come
        # first; budget enforcement happens on the TS side via the
        # tool's max_results.
        if (
            not atom_only
            and self._host_files is not None
            and host_files_policy != "off"
            and corpus in {"all", "sessions", "memory"}
        ):
            for hit in self._host_files.search(query, limit=max_results * 3):
                hits.append(
                    {
                        "path": hit.path,
                        "score": None,
                        "snippet": hit.snippet,
                        "layer": "host_file",
                        "role_hint": "host_file",
                        "occurred_at": None,
                        "source_id": hit.path,
                    }
                )

        if adaptive:
            # Keep the selected evidence order. Optional host files may fill
            # spare positions subject to the same total budget and deduplication.
            merged: list[dict[str, Any]] = []
            remaining = DEFAULT_TOTAL_TOKENS
            for entry in hits:
                if len(merged) >= max_results:
                    break
                cost = estimate_tokens(entry["snippet"])
                if not cost or cost > remaining:
                    continue
                if entry["layer"] == "host_file" and any(
                    jaccard(entry["snippet"], other["snippet"]) >= 0.85 for other in merged
                ):
                    continue
                merged.append(entry)
                remaining -= cost
            hits = merged
        else:
            hits = _apply_raw_policy(hits, raw_policy)
            hits = _sort_hits_by_layer(hits, recall_cfg["layer_order"])

        # Truncate to ``max_results`` after the union — the caller asked
        # for at most N hits in total, not N per layer.
        if len(hits) > max_results:
            hits = hits[:max_results]

        warning = upgrade_hint
        if incomplete and not atom_only:
            timeout = (
                "Memory search timed out. Results may be incomplete. "
                "Check missing items separately before giving a total or concluding nothing was saved."
            )
            warning = f"{upgrade_hint} {timeout}" if upgrade_hint else timeout
        return {
            "hits": hits,
            "total": len(hits),
            "empty_reason": None if hits else (warning or "no_matches"),
            **({"warning": warning} if warning else {}),
        }

    def memory_get(self, params: dict[str, Any]) -> dict[str, Any]:
        """Resolve a virtual path → SQLite row → markdown excerpt.

        OpenClaw schema (memory-core/index.ts MemoryGetSchema)::

            { path: string!, from?: int>=1, lines?: int>=1,
              corpus?: "memory" | "wiki" | "all" }

        Output::

            { path, excerpt, total_lines, from_line, to_line, truncated,
              continuation?: { from: int }, kind, metadata: {...} }
        """
        path = params.get("path")
        if not isinstance(path, str):
            raise ValueError("memory_get: 'path' must be a string")
        from_line = _coerce_positive_int_or_none(params.get("from"), name="from")
        lines = _coerce_positive_int_or_none(params.get("lines"), name="lines")

        cfg = self._recall_cfg()
        ref = parse_path(
            path,
            allow_episode=cfg["raw_policy"] == "adaptive"
            and cfg["host_files_policy"] != "only"
            and self._privacy_cfg()["store_raw_content"],
        )
        body, kind_metadata = self._render_for_path(ref)

        excerpt = slice_lines(body, from_line=from_line, lines=lines)
        meta = excerpt_metadata(full_text=body, from_line=from_line, lines=lines)

        return {
            "path": path,
            "kind": ref.kind,
            "excerpt": excerpt,
            "metadata": kind_metadata,
            **meta,
        }

    def _withheld_parent(self, event: RawEvent) -> bool:
        """Skipped user turns must not reappear in an assistant acknowledgement."""
        body = speaker_text(event.content, event.payload.get("speaker"))
        return bool(
            event.payload.get(OMITTED)
            or permitted_prefix(body) != body
            or withdrawal_target(body)
            or stopped_content(event, None, self._memory.get_meta) != event.content
        )

    def capture(self, params: dict[str, Any], *, idempotent: bool = False) -> dict[str, Any]:
        """D52-C: TS ``agent_end`` hook → write raw events into SQLite.

        Params shape (mirrored by TS shell)::

            {
              session_id: str | null,
              thread_id: str | null,
              user: str | null,
              host: "openclaw" | "hermes" | ...,
              events: [
                { event_type: str, content: str, payload?: dict,
                  timestamp_iso?: str },
                ...
              ]
            }

        Anti-feedback rule: events whose ``content`` contains the recall
        marker (``## Memory Recall`` — what our :func:`recall.recall_for_prompt`
        injects) are silently dropped; they're our own injection coming
        back as part of the assistant transcript.
        """
        session_id = _opt_str(params, "session_id")
        thread_id = _opt_str(params, "thread_id")
        user = _opt_str(params, "user")
        host = params.get("host") or "openclaw"
        if not isinstance(host, str):
            raise ValueError("capture: 'host' must be a string")
        raw_events = params.get("events")
        if not isinstance(raw_events, list):
            raise ValueError("capture: 'events' must be an array")

        capture_cfg = self._capture_cfg()
        privacy_cfg = self._privacy_cfg()
        source_keys: list[str] = []
        skipped_tool_bytes = 0
        skipped_marker = 0
        skipped_short = 0
        skipped_role = 0
        skipped_tool_result = 0
        skipped_runtime_error = 0

        events_to_write: list[RawEvent] = []
        bindings: dict[str, str] = {}
        withheld: dict[int, list[tuple[str, str]]] = {}
        suppress_unpaired = False
        last_admitted = -1
        for index, raw in enumerate(raw_events):
            if not isinstance(raw, dict):
                continue
            content = raw.get("content")
            if not isinstance(content, str):
                continue
            event_type = raw.get("event_type", "user_message")
            if not isinstance(event_type, str):
                event_type = "user_message"
            raw_payload = raw.get("payload")
            payload: dict[str, Any] = dict(raw_payload) if isinstance(raw_payload, dict) else {}
            if event_type == "tool_result":
                # Older terminal clients labelled structured tool output as user text.
                if not capture_cfg["include_tool_results"]:
                    skipped_tool_result += 1
                    skipped_tool_bytes += len(content.encode("utf-8", errors="replace"))
                    continue
                payload["role"] = "tool"
            role = _event_role(event_type, payload)
            content = _strip_think_tags(content)
            timestamp = _parse_iso(raw.get("timestamp_iso")) or datetime.now(UTC)
            event = RawEvent(
                id=raw.get("id") or _gen_event_id(),
                host=host,
                session_id=session_id,
                thread_id=thread_id,
                user=user,
                timestamp=timestamp,
                event_type=event_type,  # type: ignore[arg-type]
                content=content,
                payload=payload,
            )
            if event_type == "user_message":
                suppress_unpaired = False
            if role not in capture_cfg["include_roles"]:
                if event_type == "user_message" and role == "user":
                    suppress_unpaired = self._withheld_parent(event)
                skipped_role += 1
                continue
            # D52-C anti-feedback: drop our own injection echoes. Match
            # the full render markers (recall._render / prompt-section
            # header), not the bare "[memory]" substring — users do
            # legitimately type that.
            if capture_cfg["skip_memory_echo"] and (
                "## Memory Recall" in content or "[memory] Earlier in this workspace" in content
            ):
                skipped_marker += 1
                continue
            short = _effective_content_chars(content.strip()) < int(capture_cfg["min_message_chars"])
            if short and (
                "min_message_chars" in self._config.capture
                or event_type != "user_message"
                or role != "user"
                or privacy_cfg.get("store_raw_content") is not True
            ):
                if event_type == "user_message" and role == "user":
                    suppress_unpaired = self._withheld_parent(event)
                skipped_short += 1
                continue

            if is_runtime_error(event):
                skipped_runtime_error += 1
                continue
            controls: list[tuple[str, str]] = []
            if event_type == "user_message" and role == "user":
                body = speaker_text(content, payload.get("speaker"))
                prefix = permitted_prefix(body)
                if prefix != body:
                    # "Do not remember my password" may also withdraw an
                    # earlier statement. Derive its opaque address before
                    # dropping the body, without trusting redacted identities.
                    safe = _prepare_payload(payload, role=role, capture_cfg=capture_cfg, privacy_cfg=privacy_cfg)
                    controls = withdrawal_receipts([replace(event, payload=safe)], include_long=False)
                    limit_content(event, prefix)
            elif event_type == "assistant_message" and suppress_unpaired:
                limit_content(event, "")
            event.payload = _prepare_payload(event.payload, role=role, capture_cfg=capture_cfg, privacy_cfg=privacy_cfg)
            if event.payload.get("speaker") == {}:
                # A redaction placeholder cannot identify a speaker.
                event.content = speaker_text(event.content, payload.get("speaker"))
            event.content = _prepare_content(event.content, privacy_cfg)
            if privacy_cfg.get("store_raw_content") is False:
                event.payload["content_redacted"] = True
            # A skipped item breaks adjacency. Only the first item can look
            # back to the preceding delivery, never past a rejected message.
            context: list[RawEvent] = []
            contextual = (
                event_type == "user_message"
                and role == "user"
                and admit_short_reply(
                    self._memory,
                    event,
                    batch=events_to_write if last_admitted == index - 1 else None,
                    include_roles=capture_cfg["include_roles"],
                    visible=lambda text: _prepare_content(text, privacy_cfg) == text,
                    replay_window=min(200, len(raw_events)) if idempotent else 0,
                    context=context,
                )
            )
            if short and not contextual:
                suppress_unpaired = self._withheld_parent(event)
                skipped_short += 1
                continue
            if context and (field := answer_field(event, inherited_fields(context[0], event))):
                bindings[event.id] = field
            if controls:
                withheld[id(event)] = controls
            events_to_write.append(event)
            last_admitted = index
            if idempotent:
                # Keep the pre-redaction source key only for the hashed receipt.
                source_keys.append(payload["octop_event_key"])

        accepted = len(events_to_write)
        duplicates = 0
        guard_write = bindings or withheld or (events_to_write and not idempotent)
        with self._memory.backend.transaction() if guard_write else nullcontext():
            if events_to_write and idempotent:
                if user is None or session_id is None:
                    raise ValueError("idempotent capture requires caller and session")
                # Compare admitted bodies only under the same redaction settings.
                policy = ""
                if privacy_cfg != DEFAULT_PRIVACY_CFG:
                    policy = hashlib.sha256(json.dumps(privacy_cfg, sort_keys=True).encode()).hexdigest()
                proposed = {event.id: event for event in events_to_write}
                accepted, events_to_write = self._memory.capture_raw_batch(
                    user, session_id, events_to_write, source_keys, policy=policy, reply_fields=bindings
                )
                duplicates = len(source_keys) - accepted
                # Replays return the stored instance. A later delivery's
                # different neighbors cannot assign a new field to it.
                fresh = {event.id for event in events_to_write if proposed.get(event.id) is event}
                bindings = {key: value for key, value in bindings.items() if key in fresh}
            elif events_to_write:
                protect_delivery(events_to_write, bindings, self._memory.get_meta, self._memory.set_meta)
                self._memory.add_raw_batch(events_to_write)
            # The receipt API returns the stored instance on retry, never
            # the proposed one. A reused key cannot withdraw a new field.
            if withheld and (updates := [r for e in events_to_write for r in withheld.get(id(e), [])]):
                self._memory._advance_restrictions(updates)
            for key, value in bindings.items():
                self._memory.set_meta(reply_field_key(key), value)

        return {
            "accepted": accepted,
            **({"skipped_duplicates": duplicates} if idempotent else {}),
            **(
                {
                    "user_event_ids": [
                        event.id
                        for event in events_to_write
                        if event.event_type == "user_message"
                        and privacy_cfg.get("store_raw_content") is not False
                        and not event.payload.get("content_redacted")
                        and event.payload.get("turn_id") == params["evidence_for_turn"]
                        and (not params.get("octop_model_review") or event.payload.get("octop_model_review"))
                    ]
                }
                if params.get("evidence_for_turn")
                else {}
            ),
            "skipped_recall_marker": skipped_marker,
            "skipped_too_short": skipped_short,
            "skipped_role": skipped_role,
            "skipped_tool_result": skipped_tool_result,
            "skipped_tool_result_bytes": skipped_tool_bytes,
            "skipped_runtime_error": skipped_runtime_error,
        }

    def extract(self, params: dict[str, Any]) -> dict[str, Any]:
        """D26 session light extraction: L0 raw → L1 → L2 → L3 in one call.

        Params::

            {
              session_id: str!,            # which session's raw events
              incremental?: bool,          # default true — skip events
                                           # already extracted by this
                                           # runtime process
              promote?: bool,              # default extraction.promote
              regen_pages?: bool,          # default extraction.regen_pages
              max_candidates?: int
            }

        Pipeline (all synchronous; the TS shell fires this after
        agent_end capture, off the user's reply path):

        1. ``CandidateExtractor.extract`` over the session's (new) raw
           events → persist candidates via ``Memory.add_candidates``.
        2. ``PromotionWorker.promote`` over those candidates (5-check,
           demotion-only) — promoted atoms mark their entity page dirty.
        3. ``regenerate_dirty`` over dirty entity pages (heavy tier).

        Extraction failures (no LLM configured, parse retries exhausted)
        come back as ``failure_reason`` — never a JSON-RPC error — and
        the events are NOT marked extracted, so the next call retries.

        Every completed pass — empty, failed, or fruitful — appends one
        ``extract_run`` journal row so callers can see *when* extraction
        ran, not only when it mutated memory. A bad-params ``ValueError``
        is raised before that record (a rejected call is not a run).
        """
        try:
            response = self._extract_impl(params)
        except ValueError:
            raise
        except REPORTABLE_ERRORS as exc:
            logger.warning("memory extract failed; degrading", exc_info=True)
            session_id = params.get("session_id") if isinstance(params, dict) else None
            response = {
                "session_id": session_id,
                "events_considered": 0,
                "events_extracted": 0,
                "candidates": 0,
                "warnings": [],
                "cap_warning": None,
                "failure_reason": f"{type(exc).__name__}: {exc}",
                "llm_calls": 0,
                "promotion": None,
                "pages": None,
            }
        self._record_extract_run(response)
        return response

    def _record_extract_run(self, response: dict[str, Any]) -> None:
        """Remember the latest extract pass in ``{ns}_meta`` (ADR-028).

        ``extract_run`` is no longer appended to the journal: the table
        is a decision audit, and "last organized at" only needs one
        overwrite. Best-effort — a meta write failure is logged and
        swallowed so it can never fail the extraction it is recording.
        """
        promotion = response.get("promotion") or {}
        stages = [response, response.get("episodes") or {}]
        recovery = [
            warning
            for stage in stages
            if not stage.get("failure_reason")
            for warning in stage.get("warnings", [])
            if warning.startswith(
                ("output length limit: budget ", "output length limit: split ", "input context limit: split ")
            )
        ]
        stats: dict[str, Any] = {
            "budget_retries": sum(": budget " in item for item in recovery),
            "batch_splits": sum(": split " in item for item in recovery),
            "episode_failed": bool(stages[1].get("failure_reason")),
            "session_id": response.get("session_id"),
            "events_considered": response.get("events_considered", 0),
            "events_extracted": response.get("events_extracted", 0),
            "candidates": response.get("candidates", 0),
            "promoted": promotion.get("promoted", 0),
            "merged": promotion.get("merged", 0),
            "conflicts": promotion.get("conflicts", 0),
            "needs_review": promotion.get("needs_review", 0),
            "dropped": promotion.get("dropped", 0),
            "llm_calls": response.get("llm_calls", 0),
            "failure_reason": response.get("failure_reason"),
            "quiet": _is_quiet_extract_run(response),
            "note": "",
        }
        stats["note"] = _extract_run_note(stats)
        try:
            self._memory.record_extract_run(stats)
        except REPORTABLE_ERRORS:  # pragma: no cover - observability, never load-bearing
            logger.warning("failed to record extract_run meta", exc_info=True)

    def _extract_impl(self, params: dict[str, Any]) -> dict[str, Any]:
        session_id = params.get("session_id")
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("extract: 'session_id' must be a non-empty string")
        extraction_cfg = self._extraction_cfg()
        incremental = params.get("incremental", True)
        promote = bool(params.get("promote", extraction_cfg["promote"]))
        regen_pages = bool(params.get("regen_pages", extraction_cfg["regen_pages"]))
        max_candidates = _coerce_positive_int(
            params.get("max_candidates"),
            default=int(extraction_cfg["max_candidates"]),
            name="max_candidates",
        )
        cfg_max_tokens = extraction_cfg.get("max_tokens")
        requested = params.get("max_tokens")
        if requested in (None, "auto"):
            requested = cfg_max_tokens
        max_tokens = _coerce_positive_int_or_none(None if requested == "auto" else requested, name="max_tokens")

        events = self._memory.list_raw(session_id=session_id, limit=10_000)
        seen = self._seen_ids_for(session_id)
        new_events = [e for e in events if e.id not in seen] if incremental else list(events)

        response: dict[str, Any] = {
            "session_id": session_id,
            "events_considered": len(events),
            "events_extracted": len(new_events),
            "candidates": 0,
            "warnings": [],
            "cap_warning": None,
            "failure_reason": None,
            "llm_calls": 0,
            "promotion": None,
            "pages": None,
        }
        if not new_events:
            return response

        keep_rules = normalize_extraction_rule(extraction_cfg.get("keep_rules"))
        skip_rules = normalize_extraction_rule(extraction_cfg.get("skip_rules"))

        extractor = CandidateExtractor(
            llm=self._llm,
            max_candidates=max_candidates,
            max_tokens=max_tokens,
            keep_rules=keep_rules,
            skip_rules=skip_rules,
        )
        # Include preceding turns when identifying an acknowledgement that
        # arrived after the last incremental cursor. The cursor still advances
        # over every raw event once extraction succeeds.
        source = self._memory.backend
        # A user may have withdrawn a short, exact statement in another
        # session before the original session was extracted or retried.
        ids = [event.id for event in new_events if event.event_type in ("user_message", "assistant_message")]
        # A delayed assistant response may quote a previously processed
        # statement. The old parent can acquire a withdrawal receipt after
        # the cursor advances, including from a different session.
        parents: dict[str, str] = {}
        if isinstance(source, ReplyParentReader):
            replies = [event.id for event in new_events if event.event_type == "assistant_message"]
            if replies:
                parents = source.reply_parent_ids(replies)
                ids = list(dict.fromkeys([*ids, *parents.values()]))
        origins = source.recall_origins(ids) if ids and isinstance(source, OriginReader) else {}
        hidden = {key for key, ref in origins.items() if ref.withdrawn}
        eligible = {
            event.id
            for event in extraction_evidence(
                events,
                hidden_ids=hidden,
                reply_parents=parents,
                restricted_parents={key for key, ref in origins.items() if ref.suppress_reply},
                detached_replies={key for key, ref in origins.items() if ref.detached_reply},
            )
        }
        evidence = [event for event in new_events if event.id in eligible]
        facts = {event.id: event for event in evidence}
        for event in new_events:
            if part := instruction_view(event, origins.get(event.id)):
                facts[event.id] = part

        # The meaning of an elliptical answer depends on the same question
        # whether the pair crossed the cursor or arrived in one batch.
        # Only an older, already processed question is context-only.
        context: dict[str, str] = {}
        questions: dict[str, str] = {}
        if facts:
            privacy = self._privacy_cfg()
            roles = self._capture_cfg()["include_roles"]
            for reply, previous in pairwise(events):
                if (
                    reply.id in facts
                    and reply.id in eligible
                    and reply.id not in context
                    and previous.id in eligible
                    and is_contextual_reply(
                        previous,
                        reply,
                        include_roles=roles,
                        visible=lambda text: _prepare_content(text, privacy) == text,
                    )
                ):
                    if previous.id not in facts:
                        if not (incremental and previous.id in seen and eligible_history(source, [previous])):
                            continue
                        context[previous.id] = reply.id
                        facts[previous.id] = previous
                    questions[reply.id] = previous.id
        if questions:
            # Imported raw events may not have gone through capture. Bind
            # first, then repeat the policy read before either model runs.
            fields = {
                answer: field
                for answer, prompt in questions.items()
                if (field := answer_field(facts[answer], inherited_fields(facts[prompt], facts[answer])))
            }
            if fields:
                with source.transaction():
                    for key, value in fields.items():
                        address = reply_field_key(key)
                        if self._memory.get_meta(address) is None:
                            self._memory.set_meta(address, value)
                _, denied = citation_controls(source, [*fields, *questions.values()])
                if denied:
                    for answer, prompt in list(questions.items()):
                        if prompt in denied or answer in denied:
                            facts.pop(answer, None)
                            facts.pop(prompt, None)
                            del questions[answer]
                            context.pop(prompt, None)
                    evidence = [event for event in evidence if event.id in facts]
        fact_events = [facts[e.id] for e in events if e.id in facts]
        if questions:
            result = extractor.extract(fact_events, session_id=session_id, question_ids=questions)
        else:
            result = extractor.extract(fact_events, session_id=session_id)
        if context:
            result.candidates = [
                candidate
                for candidate in result.candidates
                if candidate.quote_event_id not in context
                and all(context[key] == candidate.quote_event_id for key in candidate.raw_event_ids if key in context)
            ]
        if questions:
            # Retain both sources even when the model cited only the answer.
            # The primary human quotation and the cursor are unchanged.
            for candidate in result.candidates:
                if (parent_id := questions.get(candidate.quote_event_id)) and parent_id not in candidate.raw_event_ids:
                    candidate.raw_event_ids.append(parent_id)
        response["warnings"] = result.warnings
        response["cap_warning"] = result.cap_warning
        response["llm_calls"] = result.llm_calls
        if result.failure_reason is not None:
            # Leave the events unmarked so a later call (next turn, or
            # after the LLM endpoint recovers) retries them.
            response["failure_reason"] = result.failure_reason
            return response

        # Candidates and the extraction cursor must commit in ONE transaction.
        # Previously the cursor was persisted first, so a failed candidate write
        # left those events marked as extracted: they were skipped forever and a
        # plain retry could not recover them (#25 review, P1).
        next_seen = seen | {e.id for e in new_events}
        with self._memory.backend.transaction():
            saved = self._memory.add_candidates(result.candidates) if result.candidates else []
            self._persist_seen_ids(session_id, next_seen, strict=True)
        seen.update(next_seen)
        response["candidates"] = len(result.candidates)

        if promote and saved:
            worker = PromotionWorker(
                self._memory,
                llm_hook=ModelEscalationHook(self._llm) if self._llm_configured else None,
            )
            promo = worker.promote(saved)
            response["promotion"] = {
                "promoted": promo.promoted,
                "merged": promo.merged,
                "conflicts": promo.conflicts,
                "needs_review": promo.needs_review,
                "dropped": promo.dropped,
                "llm_calls": promo.llm_calls,
            }
            response["llm_calls"] += promo.llm_calls

        # Page regen needs the heavy tier — pointless against a Noop
        # client (every page would just record a regen failure).
        if regen_pages and self._llm_configured:
            batch = regenerate_dirty(
                self._memory,
                llm=self._llm,
                limit=int(extraction_cfg["page_regen_limit"]),
            )
            response["pages"] = {
                "regenerated": batch.success_count,
                "failed": batch.failure_count,
                "llm_calls": batch.llm_calls,
            }
            response["llm_calls"] += batch.llm_calls

        # M5 — Episode (diary) extraction. Runs in parallel with the
        # candidate path: it sees the SAME raw events but uses a
        # dedicated prompt that ONLY cares about user-experienced
        # events and emotion. Failures here are non-fatal: episodes
        # are an enrichment layer, not load-bearing for atom recall.
        if self._llm_configured:
            try:
                ep_extractor = EpisodeExtractor(
                    llm=self._llm,
                    max_tokens=max_tokens,
                    keep_rules=keep_rules,
                    skip_rules=skip_rules,
                )
                ep_result = ep_extractor.extract(evidence, session_id=session_id)
                if ep_result.episodes:
                    self._memory.add_episodes(ep_result.episodes)
                response["episodes"] = {
                    "extracted": len(ep_result.episodes),
                    "warnings": ep_result.warnings,
                    "failure_reason": ep_result.failure_reason,
                    "llm_calls": ep_result.llm_calls,
                }
                response["llm_calls"] += ep_result.llm_calls
            except REPORTABLE_ERRORS as exc:  # pragma: no cover — defensive
                logger.warning("episode extractor crashed", exc_info=True)
                response["episodes"] = {
                    "extracted": 0,
                    "warnings": [],
                    "failure_reason": f"episode extractor crashed: {exc}",
                    "llm_calls": 0,
                }
        else:
            response["episodes"] = None

        return response

    def promote(self, params: dict[str, Any]) -> dict[str, Any]:
        """Run the 5-check promotion worker over pending candidates.

        Params::

            { limit?: int, regen_pages?: bool }

        Exposed for the admin CLI (`openclaw octopmemory promote`) and
        for re-driving candidates that were extracted with
        ``promote=false`` or left pending by an earlier failure.
        """
        limit = _coerce_positive_int(params.get("limit"), default=50, name="limit")
        regen_pages = bool(params.get("regen_pages", False))
        worker = PromotionWorker(
            self._memory,
            llm_hook=ModelEscalationHook(self._llm) if self._llm_configured else None,
        )
        promo = worker.promote_pending(limit=limit)
        response: dict[str, Any] = {
            "promoted": promo.promoted,
            "merged": promo.merged,
            "conflicts": promo.conflicts,
            "needs_review": promo.needs_review,
            "dropped": promo.dropped,
            "llm_calls": promo.llm_calls,
            "pages": None,
        }
        if regen_pages and self._llm_configured:
            extraction_cfg = self._extraction_cfg()
            batch = regenerate_dirty(
                self._memory,
                llm=self._llm,
                limit=int(extraction_cfg["page_regen_limit"]),
            )
            response["pages"] = {
                "regenerated": batch.success_count,
                "failed": batch.failure_count,
                "llm_calls": batch.llm_calls,
            }
        return response

    def _seen_ids_for(self, session_id: str) -> set[str]:
        """Fetch (or create) the extracted-id set for a session, LRU-evicting."""
        if session_id in self._extracted_ids:
            self._extracted_ids.move_to_end(session_id)
            return self._extracted_ids[session_id]
        seen = self._load_seen_ids(session_id)
        self._extracted_ids[session_id] = seen
        while len(self._extracted_ids) > _MAX_TRACKED_SESSIONS:
            self._extracted_ids.popitem(last=False)
        return seen

    def _load_seen_ids(self, session_id: str) -> set[str]:
        """Restore the persisted extracted-id set for a session (empty if none)."""
        try:
            raw = self._memory.get_meta(f"{_EXTRACTED_IDS_META_PREFIX}{session_id}")
        except REPORTABLE_ERRORS:  # pragma: no cover - best-effort persistence
            logger.warning("failed to load extracted ids; treating as empty", exc_info=True)
            return set()
        if not raw:
            return set()
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            return set()
        if not isinstance(data, list):
            return set()
        return {item for item in data if isinstance(item, str)}

    def _persist_seen_ids(self, session_id: str, seen: set[str], *, strict: bool = False) -> None:
        """Persist the extracted-id set so a restart resumes incrementally.

        ``strict`` is used on the incremental extraction path: there the write
        must fail loudly so the surrounding transaction also rolls back the
        candidate writes, instead of advancing the cursor past events that were
        never stored (#25 review).
        """
        try:
            self._memory.set_meta(
                f"{_EXTRACTED_IDS_META_PREFIX}{session_id}",
                json.dumps(sorted(seen), ensure_ascii=False),
            )
        except REPORTABLE_ERRORS:
            if strict:
                raise
            # Non-strict callers treat persistence as an optimization: the
            # in-memory set still advances, and a restart simply re-extracts.
            logger.warning("failed to persist extracted ids", exc_info=True)

    def _recall_cfg(self) -> dict[str, Any]:
        return {**DEFAULT_RECALL_CFG, **self._config.recall}

    def _extraction_cfg(self) -> dict[str, Any]:
        return {**DEFAULT_EXTRACTION_CFG, **self._config.extraction}

    def _capture_cfg(self) -> dict[str, Any]:
        return {**DEFAULT_CAPTURE_CFG, **self._config.capture}

    def _privacy_cfg(self) -> dict[str, Any]:
        return {**DEFAULT_PRIVACY_CFG, **self._config.privacy}

    # ------------------------------------------------------------------
    # Internal: render dispatch
    # ------------------------------------------------------------------

    def _render_for_path(self, ref: PathRef) -> tuple[str, dict[str, Any]]:
        """Pull the row from SQLite and render it as markdown.

        Returns ``(body, metadata)`` where ``metadata`` is a small dict
        of provenance fields the agent might want to surface verbatim
        (kept separate from the front-matter so adapters can render it
        differently).
        """
        if ref.kind == "atom":
            assert ref.id is not None
            atom = self._memory.get_atom(ref.id)
            # Links may have been issued before a retraction. Apply policy
            # before rendering or slicing, just as for a new search.
            if atom is None or atom.id not in eligible_origins(self._memory.backend, [atom]):
                raise _NotFoundError(f"atom {ref.id!r} not found")
            if atom.search_terms and citation_controls(self._memory.backend, [atom.quote_event_id])[1]:
                atom = replace(atom, search_terms=[])
            return render_atom_md(atom), {
                "id": atom.id,
                "entity_id": atom.entity_id,
                "importance": atom.importance,
                "confidence": atom.confidence,
            }
        if ref.kind == "episode":
            assert ref.id is not None
            episode = self._memory.get_episode(ref.id)
            if episode is None or not visible_episode(self._memory, episode, frozenset()):
                raise _NotFoundError(f"episode {ref.id!r} not found")
            return episode.summary, {"id": episode.id, "occurred_at": episode.occurred_at.isoformat()}
        if ref.kind == "page":
            assert ref.id is not None
            page = eligible_entity_page(self._memory, ref.id)
            if page is None:
                raise _NotFoundError(f"page {ref.id!r} not found")
            return render_page_md(page), {
                "entity_id": page.entity_id,
                "version": page.summary_version,
                "dirty": page.dirty,
            }
        if ref.kind == "raw":
            assert ref.id is not None
            event = self._memory.get_raw(ref.id)
            if event is None or not eligible_history(self._memory.backend, [event]):
                raise _NotFoundError(f"raw event {ref.id!r} not found")
            return render_raw_md(event), {
                "id": event.id,
                "event_type": event.event_type,
                "session_id": event.session_id,
            }
        # host_root / host_daily / host_dreams — D51-C real-file paths.
        # Served by the optional :class:`HostFilesIndex`. Without an
        # index we surface a clear configuration error.
        if self._host_files is None:
            raise _HostFileUnavailableError(
                f"host-file path {ref.raw_path!r} is not served — "
                "instantiate MemoryRuntime(memory, host_files=HostFilesIndex(...)) "
                "or pass --host-files-root to the runtime server"
            )
        host_file = self._host_files.get(ref.raw_path)
        if host_file is None:
            # Index hasn't seen this file yet (poll cadence is 30s by
            # default). Surface as PATH_NOT_FOUND so the agent retries.
            raise _NotFoundError(
                f"host-file {ref.raw_path!r} not in the index yet "
                "(may be < 30s old; retry shortly or call a manual scan)"
            )
        return host_file.content, {
            "path": host_file.path,
            "size": host_file.size,
            "indexed_at": host_file.indexed_at,
        }


# ---------------------------------------------------------------------------
# Internal exceptions — adapters translate these to transport-specific errors.
# ---------------------------------------------------------------------------


class _NotFoundError(Exception):
    """Virtual path resolved but row missing in storage."""


class _HostFileUnavailableError(Exception):
    """Real-file path requested but the host-file index is unavailable."""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _observation_range(event: RawEvent, snippet: str) -> dict[str, Any]:
    """Locate a page quotation in the actual Markdown returned by memory_get."""
    if not is_observation(event.content):
        return {}
    result: dict[str, Any] = {"evidence_kind": "page_observation"}
    quote = snippet.strip()
    if quote:
        body = render_raw_md(event)
        offset = body.find(quote)
        # The image-free search projection can join non-adjacent lines.
        # Never invent a location when that happens.
        if offset >= 0:
            result["from_line"] = len(body[: offset + 1].splitlines())
            result["lines"] = len(quote.splitlines())
    return result


def _build_llm_client(llm_cfg: dict[str, Any]) -> LLMClient:
    """Build the runtime's LLM client from the ``--config-json`` ``llm`` block.

    No / incomplete config → :class:`NoopLLMClient` (extract degrades to
    ``failure_reason``; capture / search are unaffected). A present-but-
    broken config is also downgraded to Noop with a log line rather than
    failing runtime startup — memory recall must keep working even when
    the LLM endpoint is misconfigured.
    """
    if not llm_cfg.get("endpoint") and not llm_cfg.get("base_url"):
        return NoopLLMClient()
    try:
        return OpenAICompatClient.from_config(llm_cfg)
    except LLMClientError as exc:
        logger.warning("llm config rejected (%s); extraction disabled", exc)
        return NoopLLMClient()


def _error(rpc_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": rpc_id,
        "error": {"code": code, "message": message},
    }


def _coerce_positive_int(value: Any, *, default: int, name: str) -> int:
    if value is None:
        return default
    try:
        ivalue = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name}: must be a positive integer, got {value!r}") from exc
    if ivalue < 1:
        raise ValueError(f"{name}: must be >= 1, got {ivalue}")
    return ivalue


def _coerce_ratio(value: Any) -> float:
    """Coerce a configured 0..1 ratio; anything unusable falls back to 0.0."""
    if value is None:
        return 0.0
    try:
        ratio = float(value)
    except (TypeError, ValueError):
        return 0.0
    return ratio if 0.0 <= ratio <= 1.0 else 0.0


def _coerce_positive_int_or_none(value: Any, *, name: str) -> int | None:
    if value is None:
        return None
    return _coerce_positive_int(value, default=1, name=name)


_QUIET_ACTIVITY_KEYS = ("promoted", "merged", "conflicts", "needs_review", "dropped")
"""Promotion counters that mark an extract_run as non-quiet."""


def _is_quiet_extract_run(response: dict[str, Any]) -> bool:
    """True when a completed pass produced nothing new.

    "Quiet" = no failure, no new candidates, no promotion activity, no
    episodes. Stored on the latest-extract meta row so a dashboard can
    tell "ran but found nothing" from "never ran" (missing meta).
    """
    if response.get("failure_reason"):
        return False
    if response.get("candidates", 0):
        return False
    promotion = response.get("promotion") or {}
    if any(promotion.get(key, 0) for key in _QUIET_ACTIVITY_KEYS):
        return False
    episodes = response.get("episodes") or {}
    return not episodes.get("extracted", 0)


def _extract_run_note(stats: dict[str, Any]) -> str:
    """Concise English one-liner for CLI / logs (dashboards read ``after``)."""
    failure = stats.get("failure_reason")
    if failure:
        base = f"extraction failed: {failure}"
    elif not stats.get("events_extracted"):
        base = f"no new events (scanned {stats.get('events_considered', 0)})"
    else:
        base = (
            f"scanned {stats.get('events_considered', 0)} events, "
            f"{stats.get('events_extracted', 0)} new; "
            f"{stats.get('candidates', 0)} candidates, "
            f"{stats.get('promoted', 0)} promoted"
        )
    skipped = stats.get("skipped_noop_runs_since_last")
    if skipped:
        base += f"; heartbeat after {skipped} quiet run(s) skipped"
    return base


def _opt_str(params: dict[str, Any], key: str) -> str | None:
    val = params.get(key)
    if val is None:
        return None
    if isinstance(val, str):
        return val or None
    raise ValueError(f"capture: {key!r} must be a string or null")


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _gen_event_id() -> str:
    return f"evt_{uuid.uuid4().hex[:12]}"


def _event_role(event_type: str, payload: dict[str, Any]) -> str:
    role = payload.get("role")
    if isinstance(role, str) and role in {"user", "assistant", "tool"}:
        return role
    if event_type.startswith("assistant"):
        return "assistant"
    if event_type.startswith("tool"):
        return "tool"
    return "user"


# CJK Unified Ideographs (same narrow range as pipeline/recall/budget.py).
_CJK_CHAR_WEIGHT = 4
"""One Han character carries roughly one English word's worth of
information (~4-5 ASCII characters incl. the trailing space), so the
``min_message_chars`` threshold counts it as 4. Without this, the
default threshold of 50 silently drops most Chinese messages — 50
Chinese characters is a full paragraph, not a short message."""


def _effective_content_chars(text: str) -> int:
    """Length proxy for the min_message_chars filter, CJK-weighted."""
    total = 0
    for ch in text:
        total += _CJK_CHAR_WEIGHT if _CJK_UNICODE_START <= ord(ch) <= _CJK_UNICODE_END else 1
    return total


# Strip <think>...</think> reasoning blocks emitted by some chat models
# (DeepSeek-R1 / Qwen-thinking / etc.). They are internal scratchpad,
# not user-visible content, and would otherwise pollute raw_events and
# the recall corpus. Multiline + non-greedy; tolerant of whitespace
# around the tag.
_THINK_BLOCK_RE = re.compile(r"<think\b[^>]*>.*?</think>\s*", re.DOTALL | re.IGNORECASE)
# Streaming may truncate either the opening or the closing tag, so the
# paired regex above misses two real-world shapes observed in raw_events:
#   1. only the closing tag survives: "</think>\n\n<actual reply>"
#      → the scratchpad before it must be stripped.
#   2. only the opening tag survives: "<think>scratchpad without close"
#      → strip from the tag through end-of-string.
# Order matters: pair-matched blocks are removed first, then the
# leading-orphan-close, then the trailing-unclosed-open.
_THINK_LEADING_CLOSE_RE = re.compile(r"\A\s*[^<]*?</think>\s*", re.DOTALL | re.IGNORECASE)
_THINK_UNCLOSED_OPEN_RE = re.compile(r"<think\b[^>]*>.*\Z", re.DOTALL | re.IGNORECASE)


def _strip_think_tags(content: str) -> str:
    """Remove ``<think>...</think>`` reasoning blocks from message content.

    Handles three streaming-truncation shapes observed in real raw_events:

    * Paired ``<think>...</think>`` blocks (the common case).
    * Leading orphan ``</think>`` (opening tag dropped by streaming start).
    * Trailing unclosed ``<think>`` (closing tag dropped by streaming end).
    """
    lowered = content.lower()
    if "<think" not in lowered and "</think>" not in lowered:
        return content
    cleaned = _THINK_BLOCK_RE.sub("", content)
    cleaned = _THINK_LEADING_CLOSE_RE.sub("", cleaned)
    cleaned = _THINK_UNCLOSED_OPEN_RE.sub("", cleaned)
    return cleaned.strip()


def _prepare_content(content: str, privacy_cfg: dict[str, Any]) -> str:
    if privacy_cfg.get("store_raw_content") is False:
        return "[raw content disabled by privacy.store_raw_content=false]"
    cleaned = _strip_think_tags(content)
    return _redact_text(cleaned, privacy_cfg)


def _prepare_payload(
    payload: dict[str, Any],
    *,
    role: str,
    capture_cfg: dict[str, Any],
    privacy_cfg: dict[str, Any],
) -> dict[str, Any]:
    next_payload = dict(payload)
    if not capture_cfg.get("include_tool_calls"):
        next_payload.pop("toolCalls", None)
        next_payload.pop("tool_calls", None)
    if role == "tool" and not privacy_cfg.get("store_tool_payloads"):
        return {"role": role}
    if not privacy_cfg.get("store_tool_payloads"):
        for key in list(next_payload):
            if _looks_secret_key(key):
                next_payload.pop(key, None)
    # The extractor sees speaker metadata separately from message content.
    # Keep an invalid marker when redacted: absence could imply an owner turn.
    speaker = next_payload.get("speaker")
    if isinstance(speaker, dict):
        safe = {key: speaker[key] for key in ("name", "role", "entity_type") if isinstance(speaker.get(key), str)}
        if privacy_cfg.get("store_raw_content") is False or _redact_payload_strings(safe, privacy_cfg) != safe:
            safe = {}
        next_payload["speaker"] = safe
    return _redact_payload_strings(next_payload, privacy_cfg)


def _redact_payload_strings(payload: dict[str, Any], privacy_cfg: dict[str, Any]) -> dict[str, Any]:
    redacted: dict[str, Any] = {}
    for key, value in payload.items():
        redacted[key] = _redact_text(value, privacy_cfg) if isinstance(value, str) else value
    return redacted


def _looks_secret_key(key: str) -> bool:
    lowered = key.lower()
    return any(marker in lowered for marker in ("api_key", "apikey", "token", "secret", "password", "authorization"))


def _redact_text(value: str, privacy_cfg: dict[str, Any]) -> str:
    if not privacy_cfg.get("redact_secrets") and not privacy_cfg.get("redact_patterns"):
        return value
    next_value = value
    if privacy_cfg.get("redact_secrets"):
        for pattern in SECRET_PATTERNS:
            next_value = pattern.sub("[REDACTED]", next_value)
    for raw_pattern in privacy_cfg.get("redact_patterns") or []:
        if not isinstance(raw_pattern, str):
            continue
        try:
            next_value = re.sub(raw_pattern, "[REDACTED]", next_value)
        except re.error:
            logger.warning("ignoring invalid redact pattern: %r", raw_pattern)
    return next_value


def _apply_raw_policy(hits: list[dict[str, Any]], raw_policy: str) -> list[dict[str, Any]]:
    if raw_policy == "always":
        return hits
    non_raw_hits = [h for h in hits if _hit_layer(h) != "raw"]
    if raw_policy == "never":
        return non_raw_hits
    if raw_policy == "fallback" and non_raw_hits:
        return non_raw_hits
    return hits


def _sort_hits_by_layer(hits: list[dict[str, Any]], layer_order: list[str]) -> list[dict[str, Any]]:
    order = {layer: i for i, layer in enumerate(layer_order)}
    return [hit for _, hit in sorted(enumerate(hits), key=lambda pair: (order.get(_hit_layer(pair[1]), 999), pair[0]))]


def _hit_layer(hit: dict[str, Any]) -> str:
    layer = hit.get("layer")
    path = hit.get("path")
    if layer == "host_file":
        return "host_file"
    if isinstance(path, str) and path.startswith("raw/"):
        return "raw"
    if isinstance(path, str) and path.startswith("page/"):
        return "page"
    return "atom" if layer == "atom" else str(layer or "raw")


def _project_snippet_path(snip: Any) -> str:
    """Project atoms by atom ID, pages by entity ID and events by date and ID."""
    layer = getattr(snip, "layer", "raw")
    source_id = getattr(snip, "source_id", "")
    timestamp_iso = getattr(snip, "timestamp_iso", "")
    if layer in {"atom", "page", "episode"}:
        return f"{layer}/{source_id}.md"
    date = (timestamp_iso[:_ISO_DATE_LEN]) if len(timestamp_iso) >= _ISO_DATE_LEN else "unknown"
    return raw_event_path(date, source_id)


__all__ = [
    "MemoryRuntime",
    "MemoryRuntimeConfig",
    "_HostFileUnavailableError",
    "_NotFoundError",
    "_strip_think_tags",
]
