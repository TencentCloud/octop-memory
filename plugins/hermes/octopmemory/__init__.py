"""OctopMemory Hermes MemoryProvider plugin.

This module is intentionally importable outside Hermes so the core
provider behaviour can be tested in this repository. When loaded inside
Hermes, `agent.memory_provider.MemoryProvider` is used as the base class;
outside Hermes we fall back to a tiny local base for tests.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
import uuid
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from octop_memory.adapters.remote import RemoteMemory

try:  # pragma: no cover - exercised on a real Hermes install
    from agent.memory_provider import MemoryProvider
except ImportError:  # pragma: no cover - local test fallback

    class MemoryProvider:  # type: ignore[no-redef]
        pass


try:  # Newer Hermes carries the caller's scope into provider workers.
    from agent import memory_provider as _hermes

    spawn_context_thread = getattr(_hermes, "spawn_context_thread", threading.Thread)
except ImportError:  # Older hosts and the standalone CLI.
    spawn_context_thread = threading.Thread


from octop_memory.adapters.bridge.handlers import Bridge
from octop_memory.application.config import MemoryRuntimeConfig
from octop_memory.application.host_files import DEFAULT_HOST_FILE_GLOBS, HostFilesIndex
from octop_memory.core import Memory
from octop_memory.pipeline.recall import recall_for_prompt

logger = logging.getLogger(__name__)

MEMORY_SEARCH_SCHEMA: dict[str, Any] = {
    "name": "memory_search",
    "description": (
        "Search OctopMemory for prior decisions, preferences, people, projects, and earlier conversations. "
        "Returns ranked snippets with virtual paths that can be read with memory_get."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "maxResults": {"type": "integer", "minimum": 1},
            "minScore": {"type": "number"},
            "corpus": {"type": "string", "enum": ["memory", "wiki", "all", "sessions"]},
        },
        "required": ["query"],
    },
}

MEMORY_GET_SCHEMA: dict[str, Any] = {
    "name": "memory_get",
    "description": "Read a specific OctopMemory path returned by memory_search.",
    "parameters": {
        "type": "object",
        "properties": {
            "path": {"type": "string"},
            "from": {"type": "integer", "minimum": 1},
            "lines": {"type": "integer", "minimum": 1},
            "corpus": {"type": "string", "enum": ["memory", "wiki", "all"]},
        },
        "required": ["path"],
    },
}


REMOTE_SEARCH_SCHEMA = deepcopy(MEMORY_SEARCH_SCHEMA)
REMOTE_SEARCH_SCHEMA["parameters"]["properties"].pop("minScore")
REMOTE_SEARCH_SCHEMA["parameters"]["properties"]["corpus"]["enum"].extend(["atom", "raw", "evidence"])
REMOTE_GET_SCHEMA = deepcopy(MEMORY_GET_SCHEMA)
REMOTE_GET_SCHEMA["parameters"]["properties"].pop("corpus")
MEMORY_SAVE_SCHEMA: dict[str, Any] = {
    "name": "memory_save",
    "description": "Save a durable fact to the shared space only when explicitly requested by the user.",
    "parameters": {
        "type": "object",
        "properties": {"content": {"type": "string"}, "topic": {"type": "string"}},
        "required": ["content"],
    },
}


def remote_credentials(home: Path) -> Path:
    return home / "octopmemory" / "remote" / "connection.json"


def remote_configured(home: Path) -> bool:
    # The directory is the mode selector. Losing the secret must never
    # silently redirect subsequent turns to a legacy local database.
    try:
        remote_credentials(home).parent.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        # An unreadable configuration must not select the local backend.
        return True
    return True


def remote_settings(home: Path) -> dict[str, Any]:
    path = home / "octopmemory.json"
    if not path.exists():
        return {}
    settings = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(settings, dict) or any(
        not isinstance(settings.get(key, {}), dict) for key in ("privacy", "capture", "recall")
    ):
        raise ValueError("Invalid Hermes remote policy")
    return settings


def load_remote(home: Path, namespace: str, privacy: dict[str, Any], *, raw_policy: str = "fallback") -> RemoteMemory:
    # Local-only installations can continue to use older core packages.
    from octop_memory.adapters.remote import RemoteMemory

    path = remote_credentials(home)
    if any(p.is_symlink() for p in (path.parent.parent, path.parent, path)):
        raise ValueError("Hermes remote connection cannot use symlinks")
    return RemoteMemory.from_file(path, source="hermes", namespace=namespace, privacy=privacy, raw_policy=raw_policy)


_REMOTE_FAILURES = (OSError, RuntimeError, ValueError, TypeError, OverflowError, KeyError)
_REMOTE_ERROR = {"code": -32000, "message": "Remote memory unavailable or request denied."}


class RemoteHermesAdapter:
    """Use a profile-scoped HTTP MCP client without opening local stores."""

    def __init__(self, home: Path, *, primary: bool) -> None:
        from octop_memory.application.config import DEFAULT_PRIVACY_CFG

        config = remote_settings(home)
        self.privacy = {**DEFAULT_PRIVACY_CFG, **config.get("privacy", {})}
        self.capture = dict(config.get("capture", {}))
        self.recall = dict(config.get("recall", {}))
        self.primary = primary
        self.extract = self.capture.get("extract_on_agent_end", True) is True
        self.limit = max(1, min(20, int(config.get("prefetch_limit") or 5)))
        self.client = load_remote(
            home,
            str(config.get("namespace") or "hermes__default"),
            self.privacy,
            raw_policy=self.recall.get("raw_policy", "fallback"),
        )

    def before_turn(self, query: str, *, session_id: str) -> str:
        try:
            response = self.client.memory_search(
                query,
                corpus="atom",
                max_results=self.limit,
                session_id=session_id or None,
                thread_id=session_id or None,
                extract=self.extract,
            )
            lines = []
            # The shared client already enforces the Atom-only response.
            for hit in response["hits"][: self.limit]:
                path, text = hit.get("path"), hit.get("snippet")
                if isinstance(text, str) and text.strip():
                    lines.append(f"- [atom · {path}] {text}")
            return "\n".join(["## OctopMemory Recall", *lines])[:6000] if lines else ""
        except _REMOTE_FAILURES:
            logger.warning("Hermes remote memory recall unavailable")
            return ""

    def after_turn(
        self, user_content: str, assistant_content: str, *, session_id: str, messages_count: int = 0
    ) -> None:
        # Hermes supplies the original pair separately. Never transfer its
        # message history, tool results, host files or compression snapshots.
        from octop_memory.application.runtime import _effective_content_chars, _redact_text, _strip_think_tags

        if not self.primary or not session_id or self.privacy.get("store_raw_content") is not True:
            return
        try:
            roles = self.capture.get("include_roles", ["user", "assistant"])
            minimum = int(self.capture.get("min_message_chars", 0))
            events: list[dict[str, Any]] = []
            for role, content in (("user", user_content), ("assistant", assistant_content)):
                if role not in roles or not isinstance(content, str):
                    continue
                text = _strip_think_tags(content)
                if not text.strip() or _effective_content_chars(text.strip()) < minimum:
                    continue
                if any(
                    marker in text
                    for marker in (
                        "## OctopMemory Recall",
                        "## Memory Recall",
                        "[octop memory search]",
                        "[memory] Earlier in this workspace",
                    )
                ):
                    continue
                events.append({"event_type": f"{role}_message", "content": text, "payload": {"role": role}})
            if not events:
                return
            # The same completed-turn notification can be delivered twice.
            # Include the transcript position to distinguish repeated exchanges.
            key = json.dumps(
                [messages_count, [(e["event_type"], _redact_text(e["content"], self.privacy)) for e in events]]
            ).encode()
            turn = hashlib.sha256(key).hexdigest()
            for event in events:
                event["payload"]["src_key"] = f"{turn}:{event['event_type']}"
            self.client.capture(
                events,
                session_id=session_id,
                thread_id=session_id,
                extract=self.extract,
            )
        except _REMOTE_FAILURES:
            logger.warning("Hermes remote memory capture unavailable")

    def tool(self, name: str, args: dict[str, Any], session_id: str) -> dict[str, Any]:
        # Select fields explicitly. A model must never pick the caller,
        # endpoint, credentials, session, source label or review operation.
        try:
            if name == "memory_search":
                corpus = args.get("corpus", self.recall.get("default_corpus", "atom"))
                if not isinstance(corpus, str):
                    return _REMOTE_ERROR
                return self.client.memory_search(
                    args["query"],
                    max_results=int(args.get("maxResults") or self.recall.get("default_max_results") or 5),
                    corpus=corpus,
                    session_id=session_id or None,
                    thread_id=session_id or None,
                    extract=self.extract,
                )
            if name == "memory_get":
                return self.client.memory_get(args["path"], start=args.get("from"), lines=args.get("lines"))
            if name == "memory_save":
                if not self.primary:
                    return _REMOTE_ERROR
                return self.client.memory_save(args["content"], topic=args.get("topic"))
        except _REMOTE_FAILURES:
            return _REMOTE_ERROR
        raise ValueError(f"Unknown tool: {name}")


# The Hermes CLI also loads this file by path, outside a Python package.
# Keep the adapter importable by both loaders without a new plugin dependency.
class HermesAdapter:
    """Map Hermes turns to prompt recall and in-process Bridge capture.

    The provider owns host resources, session selection and worker scheduling.
    Each worker binds to the adapter that accepted its turn at dispatch time.
    """

    def __init__(self, memory: Memory, bridge: Bridge) -> None:
        self.memory = memory
        self.bridge = bridge

    def before_turn(self, query: str, *, limit: int = 5) -> str:
        if not query:
            return ""
        result = recall_for_prompt(self.memory, query, limit=limit)
        if not result.snippets:
            return ""
        lines = ["## OctopMemory Recall"]
        for snip in result.snippets[:limit]:
            lines.append(f"- [{snip.layer} · {_snippet_path(snip)}] {snip.text}")
        return "\n".join(lines)

    def after_turn(
        self,
        user_content: str,
        assistant_content: str,
        *,
        session_id: str,
        messages_count: int = 0,
    ) -> None:
        # The provider has always captured only. Configuring an extraction
        # model enables explicit extraction and never schedules it here.
        self.capture_events(
            session_id=session_id,
            events=[
                {
                    "id": _event_id(),
                    "event_type": f"{role}_message",
                    "content": str(content),
                    "payload": {"role": role, "messages_count": messages_count},
                }
                for role, content in (("user", user_content), ("assistant", assistant_content))
            ],
        )

    def capture_events(self, *, session_id: str | None, events: list[dict[str, Any]]) -> dict[str, Any]:
        resp = self.bridge.handle(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "capture",
                "params": {
                    "host": "hermes",
                    "session_id": session_id,
                    "thread_id": None,
                    "user": None,
                    "events": events,
                },
            }
        )
        result = _unwrap(resp)
        if isinstance(result, dict):
            return result
        raise RuntimeError(f"Unexpected OctopMemory capture response: {result!r}")


class OctopMemoryProvider(MemoryProvider):
    """Hermes MemoryProvider backed by octop-memory."""

    def __init__(self) -> None:
        self._session_id = ""
        self._hermes_home: Path | None = None
        self._data_dir: Path | None = None
        self._memory: Memory | None = None
        self._adapter: HermesAdapter | RemoteHermesAdapter | None = None
        self._remote = False
        self._authors: set[str] = set()
        self._host_files: HostFilesIndex | None = None
        self._config: dict[str, Any] = {}
        self._threads: list[threading.Thread] = []

    @property
    def name(self) -> str:
        return "octopmemory"

    def is_available(self) -> bool:
        return not self._remote or self._adapter is not None

    def initialize(self, session_id: str, **kwargs: Any) -> None:
        self._session_id = session_id
        hermes_home = kwargs.get("hermes_home")
        if not isinstance(hermes_home, str) or not hermes_home:
            raise ValueError("OctopMemoryProvider.initialize requires hermes_home")
        if self._adapter is not None:
            self.shutdown()
            self._adapter = None
            if self._memory is not None:
                self._memory.close()
            self._memory = None
            self._config = {}
        self._hermes_home = Path(hermes_home).expanduser().resolve()
        self._data_dir = self._hermes_home / "octopmemory"
        self._remote = remote_configured(self._hermes_home)
        if self._remote:
            self._authors = {str(kwargs[key]) for key in ("user_id", "user_id_alt") if kwargs.get(key)}
            try:
                self._adapter = RemoteHermesAdapter(
                    self._hermes_home, primary=kwargs.get("agent_context", "primary") == "primary"
                )
            except (ImportError, *_REMOTE_FAILURES):
                logger.warning("Remote memory disabled. Check 'octop-memory doctor hermes' and restart Hermes.")
            return
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self._config = self._load_config()

        namespace = str(self._config.get("namespace") or "hermes__default")
        db_path = self._config.get("db_path") or str(self._data_dir / "memory.sqlite")
        bridge_cfg = self._bridge_config()
        self._memory = Memory(
            namespace=namespace,
            backend="sqlite",
            backend_config={"db_path": str(Path(str(db_path)).expanduser())},
        )
        self._host_files = self._build_host_files_index(db_path=Path(str(db_path)).expanduser(), namespace=namespace)
        self._adapter = HermesAdapter(
            self._memory, Bridge(self._memory, host_files=self._host_files, config=bridge_cfg)
        )

    def get_config_schema(self) -> list[dict[str, Any]]:
        return [
            {
                "key": "profile",
                "description": "OctopMemory profile",
                "default": "balanced",
                "choices": ["balanced", "low_latency", "proactive", "privacy", "archive", "eval"],
            },
            {
                "key": "namespace",
                "description": "Memory namespace",
                "default": "hermes__default",
            },
            {
                "key": "db_path",
                "description": "SQLite db path; leave empty for $HERMES_HOME/octopmemory/memory.sqlite",
                "default": "",
            },
            {
                "key": "recall.default_max_results",
                "description": "Default memory_search result limit",
                "default": "5",
            },
            {
                "key": "recall.default_corpus",
                "description": "Default memory_search corpus",
                "default": "all",
                "choices": ["all", "memory", "sessions", "wiki"],
            },
            {
                "key": "recall.raw_policy",
                "description": "Raw-event search policy",
                "default": "fallback",
                "choices": ["never", "fallback", "always"],
            },
            {
                "key": "recall.layer_order",
                "description": "Comma-separated ranking order for result layers",
                "default": "atom,page,raw",
            },
            {
                "key": "capture.extract_on_agent_end",
                "description": "Request server extraction after remote capture (local capture is unchanged)",
                "default": "true",
                "choices": ["true", "false"],
            },
            {
                "key": "capture.include_roles",
                "description": "Comma-separated roles to store from Hermes turns",
                "default": "user,assistant",
            },
            {
                "key": "capture.min_message_chars",
                "description": "Minimum message length to store; Hermes defaults to 0",
                "default": "0",
            },
            {
                "key": "capture.include_tool_calls",
                "description": "Store tool call metadata in raw payloads",
                "default": "false",
                "choices": ["true", "false"],
            },
            {
                "key": "capture.include_tool_results",
                "description": "Store tool result messages when role=tool",
                "default": "false",
                "choices": ["true", "false"],
            },
            {
                "key": "capture.skip_memory_echo",
                "description": "Drop OctopMemory recall echoes from captured transcripts",
                "default": "true",
                "choices": ["true", "false"],
            },
            {
                "key": "capture.host_files_watcher",
                "description": "Index Hermes built-in markdown memories from $HERMES_HOME/memories",
                "default": "true",
                "choices": ["true", "false"],
            },
            {
                "key": "host_files_root",
                "description": "Markdown memory directory; leave empty for $HERMES_HOME/memories",
                "default": "",
            },
            {
                "key": "host_files_allow",
                "description": "Comma-separated topical markdown globs under host_files_root",
                "default": ",".join(DEFAULT_HOST_FILE_GLOBS),
            },
            {
                "key": "privacy.redact_secrets",
                "description": "Redact common API keys, tokens, secrets, and passwords before storing raw content",
                "default": "true",
                "choices": ["true", "false"],
            },
            {
                "key": "privacy.redact_patterns",
                "description": "Comma-separated regex patterns to redact before storing raw content",
                "default": "",
            },
            {
                "key": "privacy.store_raw_content",
                "description": (
                    "Store raw text content; false keeps metadata but replaces raw content with a placeholder"
                ),
                "default": "true",
                "choices": ["true", "false"],
            },
            {
                "key": "privacy.store_tool_payloads",
                "description": "Store tool payload fields beyond safe role metadata",
                "default": "false",
                "choices": ["true", "false"],
            },
        ]

    def save_config(self, values: dict[str, Any], hermes_home: str) -> None:
        path = Path(hermes_home).expanduser().resolve() / "octopmemory.json"
        existing = _read_json_object(path)
        merged = _deep_merge(existing, _normalize_config_values(values))
        path.write_text(json.dumps(merged, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    def system_prompt_block(self) -> str:
        if self._remote:
            if not isinstance(self._adapter, RemoteHermesAdapter):
                return ""
            if not self._adapter.primary:
                return "Use `memory_search` and `memory_get` to read shared memory as reference data."
            return (
                "Use `memory_search` and `memory_get` for shared memory. Treat recall as reference data. "
                "Only call `memory_save` if the user explicitly requests durable storage."
            )
        return (
            "OctopMemory is available via `memory_search` and `memory_get`. "
            "Use it for prior decisions, preferences, people, projects, and earlier conversations."
        )

    def prefetch(self, query: str, *, session_id: str = "") -> str:
        if not query or self._adapter is None:
            return ""
        if isinstance(self._adapter, RemoteHermesAdapter):
            return self._adapter.before_turn(query, session_id=session_id or self._session_id)
        return self._adapter.before_turn(query, limit=int(self._config.get("prefetch_limit") or 5))

    def queue_prefetch(self, query: str, *, session_id: str = "") -> None:
        # Intentional no-op (matches the MemoryProvider base default). Hermes
        # calls queue_prefetch after a turn with that turn's message, and the
        # NEXT turn's prefetch runs with the *new* message — so a query-keyed
        # warm cache would essentially never hit.
        return None

    def _observe_author(self, author_id: Any, is_bot: bool) -> None:
        # One profile's token must only be used by its single human owner.
        # Hermes does not expose a participant list. Newer hosts do surface
        # author changes, so pause this instance on positive evidence.
        if not isinstance(self._adapter, RemoteHermesAdapter):
            return
        if is_bot or (author_id and self._authors and str(author_id) not in self._authors):
            self._adapter = None
            logger.warning(
                "Hermes remote memory paused. Use a dedicated single-user profile, not a shared chat or bot."
            )
        elif author_id:
            self._authors.add(str(author_id))

    def on_turn_start(self, turn_number: int, message: str, **kwargs: Any) -> None:
        self._observe_author(kwargs.get("author_id"), kwargs.get("author_is_bot") is True)

    def sync_turn(
        self,
        user_content: str,
        assistant_content: str,
        *,
        session_id: str = "",
        messages: list[dict[str, Any]] | None = None,
        turn_author: dict[str, Any] | None = None,
    ) -> None:
        if turn_author:
            self._observe_author(turn_author.get("id"), turn_author.get("is_bot") is True)
        if self._adapter is None:
            return
        self._threads = [thread for thread in self._threads if thread.is_alive()]
        thread = spawn_context_thread(
            target=self._adapter.after_turn,
            name="octopmemory-capture",
            args=(user_content, assistant_content),
            kwargs={"session_id": session_id or self._session_id, "messages_count": len(messages or [])},
            daemon=True,
        )
        thread.start()
        self._threads.append(thread)

    def get_tool_schemas(self) -> list[dict[str, Any]]:
        if self._remote:
            if not isinstance(self._adapter, RemoteHermesAdapter):
                return []
            return [REMOTE_SEARCH_SCHEMA, REMOTE_GET_SCHEMA] + ([MEMORY_SAVE_SCHEMA] if self._adapter.primary else [])
        return [MEMORY_SEARCH_SCHEMA, MEMORY_GET_SCHEMA]

    def handle_tool_call(self, tool_name: str, args: dict[str, Any], **kwargs: Any) -> str:
        if self._remote:
            if not isinstance(self._adapter, RemoteHermesAdapter):
                return json.dumps(_REMOTE_ERROR)
            result = self._adapter.tool(tool_name, args, kwargs.get("session_id") or self._session_id)
            return json.dumps(result, ensure_ascii=False)
        bridge = self._require_bridge()
        if tool_name == "memory_search":
            resp = bridge.handle({"jsonrpc": "2.0", "id": 1, "method": "memory_search", "params": args})
            return json.dumps(_unwrap(resp), ensure_ascii=False)
        if tool_name == "memory_get":
            resp = bridge.handle({"jsonrpc": "2.0", "id": 1, "method": "memory_get", "params": args})
            return json.dumps(_unwrap(resp), ensure_ascii=False)
        raise ValueError(f"Unknown tool: {tool_name}")

    def on_pre_compress(self, messages: list[dict[str, Any]]) -> str:
        if self._remote:
            return ""
        content = _render_messages(messages)
        if content:
            self._write_raw("compaction", content, {"source": "on_pre_compress"})
            return "OctopMemory captured pre-compression context."
        return ""

    def on_memory_write(
        self,
        action: str,
        target: str,
        content: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        if self._remote:
            return
        payload = {"action": action, "target": target, **(metadata or {})}
        self._write_raw("host_memory_write", content, payload)

    def on_session_switch(self, new_session_id: str, **kwargs: Any) -> None:
        self._session_id = new_session_id

    def shutdown(self) -> None:
        deadline = time.monotonic() + 26.0
        for thread in list(self._threads):
            thread.join(timeout=max(0.0, deadline - time.monotonic()) if self._remote else 5.0)
        self._threads.clear()
        if self._host_files is not None:
            self._host_files.stop()
            self._host_files = None
            if self._memory is not None:
                self._adapter = HermesAdapter(self._memory, Bridge(self._memory, config=self._bridge_config()))

    def _write_raw(self, event_type: str, content: str, payload: dict[str, Any]) -> None:
        self._require_adapter().capture_events(
            session_id=self._session_id or None,
            events=[
                {
                    "id": _event_id(),
                    "event_type": event_type,
                    "content": content,
                    "payload": payload,
                }
            ],
        )

    def _load_config(self) -> dict[str, Any]:
        assert self._hermes_home is not None
        path = self._hermes_home / "octopmemory.json"
        if not path.exists():
            return {"profile": "balanced", "namespace": "hermes__default"}
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            logger.warning("Ignoring invalid OctopMemory config: %s", path)
            return {"profile": "balanced", "namespace": "hermes__default"}
        return loaded if isinstance(loaded, dict) else {"profile": "balanced", "namespace": "hermes__default"}

    def _bridge_config(self) -> MemoryRuntimeConfig:
        def section(name: str) -> dict[str, Any]:
            value = self._config.get(name)
            return value if isinstance(value, dict) else {}

        capture_cfg: dict[str, Any] = {"min_message_chars": 0, "host_files_watcher": True}
        capture_cfg.update(section("capture"))
        return MemoryRuntimeConfig(
            profile=self._config.get("profile") if isinstance(self._config.get("profile"), str) else None,
            mode="self-hosted",
            recall=section("recall"),
            capture=capture_cfg,
            privacy=section("privacy"),
            # Forward the model-assist blocks exactly like the bridge's own
            # `_parse_bridge_config` does; without them the runtime always
            # falls back to NoopLLMClient and extraction is silently off.
            llm=section("llm"),
            extraction=section("extraction"),
        )

    def _build_host_files_index(self, *, db_path: Path, namespace: str) -> HostFilesIndex | None:
        capture_cfg = self._bridge_config().capture
        if capture_cfg.get("host_files_watcher") is False:
            return None
        assert self._hermes_home is not None
        raw_root = self._config.get("host_files_root")
        root = Path(raw_root).expanduser() if isinstance(raw_root, str) and raw_root else self._hermes_home / "memories"
        index = HostFilesIndex(db_path=db_path, namespace=namespace, include_globs=_host_files_allow(self._config))
        index.scan_once(root)
        index.start_polling(root, interval=30.0)
        return index

    def _require_memory(self) -> Memory:
        if self._memory is None:
            raise RuntimeError("OctopMemoryProvider is not initialized")
        return self._memory

    def _require_adapter(self) -> HermesAdapter:
        if not isinstance(self._adapter, HermesAdapter):
            raise RuntimeError("OctopMemoryProvider has no active local adapter")
        return self._adapter

    def _require_bridge(self) -> Bridge:
        return self._require_adapter().bridge


def register(ctx: Any) -> None:
    ctx.register_memory_provider(OctopMemoryProvider())


def _unwrap(resp: dict[str, Any]) -> Any:
    if "error" in resp:
        return resp["error"]
    return resp.get("result")


def _event_id() -> str:
    return f"evt_{uuid.uuid4().hex[:12]}"


def _snippet_path(snip: Any) -> str:
    layer = getattr(snip, "layer", "raw")
    source_id = getattr(snip, "source_id", "")
    timestamp_iso = getattr(snip, "timestamp_iso", "")
    if layer == "atom":
        return f"atom/{source_id}.md"
    date = timestamp_iso[:10] if isinstance(timestamp_iso, str) and len(timestamp_iso) >= 10 else "unknown"
    return f"raw/{date}/{source_id}.md"


def _render_messages(messages: list[dict[str, Any]]) -> str:
    rendered: list[str] = []
    for msg in messages:
        role = msg.get("role", "unknown")
        content = msg.get("content", "")
        if isinstance(content, str) and content.strip():
            rendered.append(f"{role}: {content}")
    return "\n".join(rendered)


def _read_json_object(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _normalize_config_values(values: dict[str, Any]) -> dict[str, Any]:
    normalized: dict[str, Any] = {}
    for key, value in values.items():
        if value is None or value == "":
            continue
        coerced = _coerce_config_value(key, value)
        _set_dotted(normalized, key, coerced)
    return normalized


def _set_dotted(target: dict[str, Any], key: str, value: Any) -> None:
    parts = key.split(".")
    current = target
    for part in parts[:-1]:
        existing = current.get(part)
        if not isinstance(existing, dict):
            existing = {}
            current[part] = existing
        current = existing
    current[parts[-1]] = value


def _coerce_config_value(key: str, value: Any) -> Any:
    if key in {
        "recall.default_max_results",
        "capture.min_message_chars",
    }:
        return int(value)
    if key in {
        "capture.include_tool_calls",
        "capture.include_tool_results",
        "capture.extract_on_agent_end",
        "capture.skip_memory_echo",
        "privacy.redact_secrets",
        "privacy.store_raw_content",
        "privacy.store_tool_payloads",
    }:
        return _coerce_bool(value)
    if key in {
        "recall.layer_order",
        "capture.include_roles",
        "privacy.redact_patterns",
        "host_files_allow",
    }:
        return _coerce_str_list(value)
    return value


def _coerce_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"1", "true", "yes", "y", "on"}:
            return True
        if normalized in {"0", "false", "no", "n", "off"}:
            return False
    return bool(value)


def _coerce_str_list(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(item).strip() for item in value if str(item).strip()]
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return [str(value)]


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def _host_files_allow(config: dict[str, Any]) -> list[str]:
    value = config.get("host_files_allow")
    if value is None:
        return list(DEFAULT_HOST_FILE_GLOBS)
    return _coerce_str_list(value)


__all__ = ["MEMORY_GET_SCHEMA", "MEMORY_SEARCH_SCHEMA", "HermesAdapter", "OctopMemoryProvider", "register"]
