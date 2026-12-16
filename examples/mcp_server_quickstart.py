"""Save, search and read a memory through a running ``octop-memory serve``.

Steps:

1. ``GET /healthz`` to confirm the server is up.
2. ``memory_save`` a synthetic fact tagged with a unique run marker.
3. ``memory_search`` that marker and list the matching paths.
4. ``memory_get`` the first ``atom/...`` hit and print its content.

Each run saves one more synthetic fact, with a new marker, into the token's space.
It exits 1 when no AtomCard is found or the content read back lacks the marker.

Usage with an installed package::

    pip install "octop-memory[server]"
    octop-memory space create my-project --backend sqlite
    octop-memory token create --space my-project --name claude-code --scope read,write
    octop-memory serve

    # In another terminal, download this script
    curl -O https://raw.githubusercontent.com/TencentCloud/octop-memory/main/examples/mcp_server_quickstart.py

    # (Optional) Set OCTOP_MEMORY_URL when the server is not at http://127.0.0.1:8790, e.g. `serve` on port 8799:
    # export OCTOP_MEMORY_URL=http://127.0.0.1:8799

    # Run it with the token printed once by `token create`
    OCTOP_MEMORY_TOKEN=omcp_... python mcp_server_quickstart.py

Usage from a development checkout::

    uv sync --extra server
    uv run octop-memory space create my-project --backend sqlite
    uv run octop-memory token create --space my-project --name claude-code --scope read,write
    uv run octop-memory serve

    # In another terminal
    # (Optional) Set OCTOP_MEMORY_URL when the server is not at http://127.0.0.1:8790, e.g. `serve` on port 8799:
    # export OCTOP_MEMORY_URL=http://127.0.0.1:8799

    # Run it with the token printed once by `token create`
    OCTOP_MEMORY_TOKEN=omcp_... uv run python examples/mcp_server_quickstart.py
"""

import asyncio
import json
import os
import sys
import uuid
from typing import Any
from urllib.error import URLError
from urllib.request import urlopen

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

DEFAULT_URL = "http://127.0.0.1:8790"
DEMO_FACT = "The quickstart demo project keeps its memory in a local SQLite file."


def fail(message: str) -> int:
    """Print an error to stderr and return the non-zero exit status."""
    print(message, file=sys.stderr)
    return 1


async def call_tool(session: ClientSession, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Call one MCP tool and return its structured result, raising on tool errors."""
    result = await session.call_tool(name, arguments)
    if result.isError or result.structuredContent is None:
        text = " ".join(getattr(item, "text", "") for item in result.content)
        raise RuntimeError(f"{name} failed: {text}")
    return result.structuredContent


async def run(base_url: str, token: str) -> int:
    """Save a marked demo fact, search for the marker and check it in the atom read back."""
    headers = {"Authorization": f"Bearer {token}"}
    async with (
        httpx.AsyncClient(headers=headers, timeout=30) as http_client,
        streamable_http_client(f"{base_url}/mcp/", http_client=http_client) as (read, write, _),
        ClientSession(read, write) as session,
    ):
        await session.initialize()

        marker = f"run{uuid.uuid4().hex[:8]}"  # tells this run's fact apart from older demo facts
        fact = f"{DEMO_FACT} Marker: {marker}."
        await call_tool(session, "memory_save", {"content": fact, "source": "quickstart"})
        print("=== memory_save ===")
        print(f"content: {fact}")

        found = await call_tool(session, "memory_search", {"query": marker, "max_results": 5})
        hits = found["hits"]
        print("\n=== memory_search ===")
        print(f"query: {marker}")
        print(f"hits: {len(hits)}")
        for hit in hits:
            print(f"- {hit['path']} ({hit['layer']})")
        if not hits:
            print(f"empty_reason: {found.get('empty_reason')}")

        atom_path = next((hit["path"] for hit in hits if hit["path"].startswith("atom/")), None)
        if atom_path is None:
            return fail(f"No AtomCard found for marker {marker}.")
        atom = await call_tool(session, "memory_get", {"path": atom_path})
        print("\n=== memory_get ===")
        print(f"path: {atom_path}")
        print(f"content: \n{atom['content']}")
        if marker not in atom["content"]:
            return fail(f"{atom_path} does not contain marker {marker}.")
        return 0


def main() -> int:
    token = os.environ.get("OCTOP_MEMORY_TOKEN", "").strip()
    if not token:
        return fail("Set OCTOP_MEMORY_TOKEN to a token from `octop-memory token create`.")
    base_url = os.environ.get("OCTOP_MEMORY_URL", DEFAULT_URL).rstrip("/")

    try:
        with urlopen(f"{base_url}/healthz", timeout=5) as response:
            print(f"=== /healthz ===\n{json.load(response)}\n")
    except URLError as exc:
        return fail(f"Cannot reach {base_url}/healthz ({exc.reason}); is `octop-memory serve` running?")

    return asyncio.run(run(base_url, token))


if __name__ == "__main__":
    sys.exit(main())
