"""Shared, synchronous HTTP MCP client for native hosts.

The host opts in with a private connection file. Never silently use a local
store on network failure, and never expose administration methods to a plugin.
"""

from __future__ import annotations

import hashlib
import http.client
import ipaddress
import json
import os
import stat
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from octop_memory.application.config import DEFAULT_PRIVACY_CFG
from octop_memory.application.runtime import _prepare_content, _redact_text

_MAX_RESPONSE = 4 * 1024 * 1024
_MAX_CONFIG = 16384
_ROLES = {"user_message": "user", "assistant_message": "assistant"}


class RemoteError(RuntimeError):
    """Diagnostics safe to show in host logs. Never include raw server errors."""


def _open_private(path: str, flags: int) -> int:
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))


def _loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _decode_response(response: http.client.HTTPResponse) -> dict[str, Any]:
    # FastMCP can send a JSON document or an SSE stream. Stop at the
    # matching event without waiting for a keepalive connection to close.
    if response.getheader("Content-Type", "").split(";")[0].strip().lower() == "text/event-stream":
        left = _MAX_RESPONSE
        data: list[bytes] = []
        while left > 0:
            line = response.readline(left + 1)
            left -= len(line)
            if left < 0:
                raise RemoteError("MCP response too large")
            if line.startswith(b"data:"):
                data.append(line[5:].strip())
            elif not line.strip() and data:
                body = json.loads(b"\n".join(data))
                if isinstance(body, dict) and body.get("id") == 1:
                    break
                data = []
            if not line:
                raise RemoteError("Incomplete MCP response")
        else:
            raise RemoteError("No matching MCP response")
    else:
        raw = response.read(_MAX_RESPONSE + 1)
        if len(raw) > _MAX_RESPONSE:
            raise RemoteError("MCP response too large")
        body = json.loads(raw)
    if not isinstance(body, dict) or body.get("id") != 1 or "error" in body:
        raise RemoteError("MCP request rejected")
    result = body.get("result")
    if not isinstance(result, dict) or result.get("isError"):
        raise RemoteError("MCP tool failed")
    content = result.get("structuredContent")
    if not isinstance(content, dict):
        raise RemoteError("Invalid MCP tool response")
    return content


class RemoteMemory:
    """A single credential, endpoint and client namespace bound for the host lifetime."""

    def __init__(
        self,
        url: str,
        token: str,
        *,
        source: str,
        namespace: str,
        privacy: dict[str, Any] | None = None,
        raw_policy: str = "fallback",
    ) -> None:
        self.validate(url, token)
        self._url = urlsplit(url)
        self._token = token
        self._source = source
        self._allow_raw = raw_policy in ("always", "fallback")
        self._privacy = {**DEFAULT_PRIVACY_CFG, **(privacy or {})}
        # A pasted space credential must never become recall text or evidence.
        self._privacy["redact_patterns"] = [
            r"omcp_[a-zA-Z0-9_-]{32,}",
            *(self._privacy.get("redact_patterns") or []),
        ]
        # Even two hosts using the same session name must have disjoint
        # extraction cursors. A new credential starts a new delivery stream.
        key = json.dumps([url.rstrip("/"), token, namespace]).encode()
        self._client = hashlib.sha256(key).hexdigest()[:24]

    @staticmethod
    def validate(url: str, token: str) -> None:
        if not isinstance(token, str) or not token or not token.isascii() or not token.isprintable() or " " in token:
            raise RemoteError("Set OCTOP_MEMORY_TOKEN to a dedicated space token")
        if not isinstance(url, str) or not url.isascii() or not url.isprintable() or " " in url or "\\" in url:
            raise RemoteError("Invalid MCP URL")
        try:
            parts = urlsplit(url)
            host = parts.hostname
            port = parts.port
        except ValueError:
            raise RemoteError("Invalid MCP URL") from None
        if not host or port == 0 or parts.username is not None or parts.query or parts.fragment:
            raise RemoteError("Use a plain MCP endpoint without credentials, query or fragment")
        if parts.scheme != "https" and not (parts.scheme == "http" and _loopback(host)):
            raise RemoteError("MCP requires HTTPS except on loopback")

    @staticmethod
    def write_file(path: Path, url: str, token: str) -> None:
        RemoteMemory.validate(url, token)
        payload = json.dumps({"url": url, "token": token}, ensure_ascii=True).encode()
        if len(payload) > _MAX_CONFIG:
            raise RemoteError("Remote configuration too large")
        tmp = None
        try:
            if path.is_symlink() or path.parent.is_symlink():
                raise RemoteError("Refusing symlink for remote configuration")
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
                tmp = Path(out.name)
                out.write(payload)
            tmp.replace(path)
        except OSError:
            raise RemoteError("Cannot write private MCP configuration") from None
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)

    @classmethod
    def from_file(
        cls,
        path: Path,
        *,
        source: str,
        namespace: str,
        privacy: dict[str, Any] | None = None,
        raw_policy: str = "fallback",
    ) -> RemoteMemory:
        try:
            if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
                raise RemoteError("Expected a private MCP connection file")
            with open(path, "rb", opener=_open_private) as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_CONFIG:
                    raise RemoteError("Invalid MCP connection file")
                if os.name == "posix" and (info.st_mode & 0o077 or info.st_uid != os.getuid()):
                    raise RemoteError("MCP connection file must belong to this user and be private (0600)")
                config = json.loads(stream.read(_MAX_CONFIG + 1))
            if not isinstance(config, dict):
                raise RemoteError("Invalid MCP connection file")
            return cls(
                config["url"],
                config["token"],
                source=source,
                namespace=namespace,
                privacy=privacy,
                raw_policy=raw_policy,
            )
        except (OSError, KeyError, ValueError, RecursionError):
            raise RemoteError("Cannot load private MCP configuration") from None

    def _call(self, tool: str, **arguments: Any) -> dict[str, Any]:
        endpoint = self._url
        connection = http.client.HTTPSConnection if endpoint.scheme == "https" else http.client.HTTPConnection
        timeout = 25 if tool == "memory_capture" else 3
        conn = connection(str(endpoint.hostname), endpoint.port, timeout=timeout)
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": {k: v for k, v in arguments.items() if v is not None}},
        }
        # Direct HTTP avoids environment proxies and credential-bearing redirects.
        try:
            conn.request(
                "POST",
                endpoint.path.rstrip("/") + "/",
                body=json.dumps(request).encode(),
                headers={
                    "Authorization": "Bearer " + self._token,
                    "Content-Type": "application/json",
                    "Accept": "application/json, text/event-stream",
                },
            )
            with conn.getresponse() as response:
                if response.status != 200:
                    raise RemoteError(f"MCP request failed (HTTP {response.status})")
                return _decode_response(response)
        except (OSError, http.client.HTTPException, ValueError, RecursionError):
            raise RemoteError("MCP service unavailable or malformed response") from None
        finally:
            conn.close()

    def _scope(self, value: str | None, *, extract: bool = True) -> str | None:
        if not value:
            return None
        # Switching from capture-only to extraction must not feed older
        # opt-out messages to the extractor on the next incoming turn.
        mode = "server" if extract else "capture"
        return f"{self._source}:{mode}:{self._client}:{value}"

    def memory_search(
        self,
        query: str,
        *,
        max_results: int = 5,
        corpus: str = "atom",
        session_id: str | None = None,
        thread_id: str | None = None,
        extract: bool = True,
    ) -> dict[str, Any]:
        if not isinstance(query, str) or not isinstance(corpus, str) or not query.strip():
            raise RemoteError("Invalid remote search parameters")
        corpus = corpus.strip().lower() or "atom"
        # The server has its own policy. "memory" and "all" can fall back
        # to original messages, so enforce a caller's raw ban before the RPC.
        if not self._allow_raw:
            if corpus not in {"atom", "all", "memory", "wiki"}:
                return {"hits": [], "total": 0, "empty_reason": "raw_disabled"}
            corpus = "atom"
        result = self._call(
            "memory_search",
            query=_redact_text(query, self._privacy),
            max_results=max_results,
            corpus=corpus,
            session_id=self._scope(session_id, extract=extract),
            thread_id=self._scope(thread_id, extract=extract),
        )
        hits = result.get("hits")
        if not isinstance(hits, list) or any(not isinstance(hit, dict) for hit in hits):
            raise RemoteError("Invalid search result")
        if corpus == "atom":
            hits = [hit for hit in hits if hit.get("layer") == "atom" and str(hit.get("path", "")).startswith("atom/")]
            return {**result, "hits": hits, "total": len(hits)}
        return result

    def memory_get(self, path: str, *, start: int | None = None, lines: int | None = None) -> dict[str, Any]:
        if not isinstance(path, str) or not path.strip():
            raise RemoteError("Invalid remote memory path")
        if not self._allow_raw and not path.startswith(("atom/", "page/")):
            raise RemoteError("Raw memory access disabled by host policy")
        return self._call("memory_get", path=path, from_line=start, lines=lines)

    def memory_save(self, content: str, *, topic: str | None = None) -> dict[str, Any]:
        if not isinstance(content, str) or not content.strip() or (topic is not None and not isinstance(topic, str)):
            raise RemoteError("Invalid remote save parameters")
        return self._call(
            "memory_save",
            source=self._source,
            content=_redact_text(content, self._privacy),
            topic=_redact_text(topic, self._privacy) if topic else None,
        )

    def capture(
        self, events: list[dict[str, Any]], *, session_id: str, thread_id: str | None = None, extract: bool = True
    ) -> dict[str, Any]:
        if self._privacy.get("store_raw_content") is False:
            return {"accepted": 0, "recorded": False}
        if not isinstance(session_id, str) or not session_id.strip():
            raise RemoteError("Remote capture requires a session identity")
        batch = []
        for event in events:
            role = _ROLES.get(event.get("event_type", ""))
            payload = event.get("payload") or {}
            if not role or payload.get("role", role) != role:
                continue
            content = _prepare_content(event["content"], self._privacy)
            if not content.strip():
                continue
            key = payload.get("src_key")
            if not isinstance(key, str) or not key.strip():
                raise RemoteError("Remote capture requires stable source keys")
            item = {
                "event_type": event["event_type"],
                "content": content,
                "payload": {"role": role, "src_key": key},
            }
            if event.get("timestamp_iso"):
                item["timestamp_iso"] = event["timestamp_iso"]
            batch.append(item)
        if not batch:
            return {"accepted": 0, "recorded": False}
        result = self._call(
            "memory_capture",
            source=self._source,
            session_id=self._scope(session_id, extract=extract),
            thread_id=self._scope(thread_id, extract=extract),
            events=batch,
            extract=extract,
        )
        accepted = result.get("accepted")
        if type(accepted) is not int or not 0 <= accepted <= len(batch):
            raise RemoteError("Invalid capture receipt")
        return result
