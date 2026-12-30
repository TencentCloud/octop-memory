"""OpenClaw stdio subset for a shared space. No database or host file index."""

from __future__ import annotations

from typing import Any

from octop_memory.adapters.bridge import PROTOCOL_VERSION
from octop_memory.adapters.bridge.handlers import (
    ERR_INTERNAL,
    ERR_INVALID_PARAMS,
    ERR_INVALID_REQUEST,
    ERR_METHOD_NOT_FOUND,
    _error,
)
from octop_memory.adapters.remote import RemoteError, RemoteMemory
from octop_memory.application.runtime import _effective_content_chars


class RemoteBridge:
    def __init__(self, client: RemoteMemory, namespace: str, capture: dict[str, Any]) -> None:
        self.client = client
        self.namespace = namespace
        self.capture = capture

    def handle(self, request: dict[str, Any]) -> dict[str, Any]:
        rpc_id = request.get("id")
        method = request.get("method")
        params = request.get("params", {})
        if not isinstance(method, str):
            return _error(rpc_id, ERR_INVALID_REQUEST, "request missing 'method' string")
        if not isinstance(params, dict):
            return _error(rpc_id, ERR_INVALID_PARAMS, "'params' must be an object")
        try:
            match method:
                case "handshake":
                    result = {
                        "protocol_version": PROTOCOL_VERSION,
                        "client_version": params.get("client_version"),
                        "server": "octop-memory.bridge",
                        "namespace": self.namespace,
                        "backend": "remote",
                    }
                case "memory_search":
                    result = self.client.memory_search(
                        params["query"],
                        max_results=params.get("maxResults") or 5,
                        corpus="atom" if params.get("atomOnly") else (params.get("corpus") or "atom"),
                        thread_id=params.get("thread_id"),
                        session_id=params.get("session_id"),
                        extract=self.capture.get("extract_on_agent_end") is not False,
                    )
                case "memory_get":
                    result = self.client.memory_get(params["path"], start=params.get("from"), lines=params.get("lines"))
                case "capture":
                    result = self._capture(params)
                case _:
                    # No pass-through for promotion, administrative tools or local maintenance.
                    return _error(rpc_id, ERR_METHOD_NOT_FOUND, "Unavailable for remote memory")
        except RemoteError as exc:
            return _error(rpc_id, ERR_INTERNAL, str(exc))
        except (TypeError, ValueError, KeyError, AttributeError, OverflowError):
            return _error(rpc_id, ERR_INVALID_PARAMS, "Invalid remote memory parameters")
        return {"jsonrpc": "2.0", "id": rpc_id, "result": result}

    def _capture(self, params: dict[str, Any]) -> dict[str, Any]:
        if self.capture.get("agent_end_hook") is False:
            return {"accepted": 0, "recorded": False}
        roles = self.capture.get("include_roles", ["user", "assistant"])
        minimum = self.capture.get("min_message_chars", 0)
        events = [
            event
            for event in params["events"]
            if event["payload"]["role"] in roles and _effective_content_chars(event["content"]) >= minimum
        ]
        return self.client.capture(
            events,
            session_id=params["session_id"],
            thread_id=params.get("thread_id"),
            extract=params.get("extract", True) is True and self.capture.get("extract_on_agent_end") is not False,
        )
