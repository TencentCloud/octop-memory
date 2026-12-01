"""Save, search and read a memory through a running ``octop-memory serve``.

The script calls the standalone HTTP MCP server described in SERVER.md: it checks
``/healthz``, saves a synthetic fact with ``memory_save``, finds it with
``memory_search`` and reads the first AtomCard hit with ``memory_get``.

Installed package::

    pip install "octop-memory[server]"
    octop-memory space create my-project --backend sqlite
    octop-memory token create --space my-project --name claude-code --scope read,write
    octop-memory serve --host 127.0.0.1 --port 8790

    # In another terminal, using the token printed once by `token create`:
    OCTOP_MEMORY_TOKEN=omcp_... python mcp_server_quickstart.py

Development checkout::

    uv sync --extra server
    uv run octop-memory space create my-project --backend sqlite
    uv run octop-memory token create --space my-project --name claude-code --scope read,write
    uv run octop-memory serve --host 127.0.0.1 --port 8790

    # Set OCTOP_MEMORY_URL when the server is not at http://127.0.0.1:8790.
    export OCTOP_MEMORY_URL=http://<host>:<port>

    # In another terminal, using the token printed once by `token create`:
    OCTOP_MEMORY_TOKEN=omcp_... uv run python examples/mcp_server_quickstart.py

Each run saves one more copy of the synthetic fact into the token's space.
"""

import asyncio
import json
import os
import sys
from typing import Any
from urllib.error import URLError
from urllib.request import urlopen

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

DEFAULT_URL = "http://127.0.0.1:8790"
DEMO_FACT = "The quickstart demo project keeps its memory in a local SQLite file."
DEMO_QUERY = "quickstart demo SQLite"


async def call_tool(session: ClientSession, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """Call one MCP tool and return its structured result, raising on tool errors."""
    result = await session.call_tool(name, arguments)
    if result.isError or result.structuredContent is None:
        text = " ".join(getattr(item, "text", "") for item in result.content)
        raise RuntimeError(f"{name} failed: {text}")
    return result.structuredContent


async def run(base_url: str, token: str) -> None:
    """Save the demo fact, search for it and read the first atom hit."""
    headers = {"Authorization": f"Bearer {token}"}
    async with (
        httpx.AsyncClient(headers=headers, timeout=30) as http_client,
        streamable_http_client(f"{base_url}/mcp/", http_client=http_client) as (read, write, _),
        ClientSession(read, write) as session,
    ):
        await session.initialize()

        saved = await call_tool(session, "memory_save", {"content": DEMO_FACT, "source": "quickstart"})
        print("=== memory_save ===")
        print(f"content: {DEMO_FACT}")
        print(f"node_id: {saved['node_id']}")

        found = await call_tool(session, "memory_search", {"query": DEMO_QUERY, "max_results": 5})
        hits = found["hits"]
        print("\n=== memory_search ===")
        print(f"query: {DEMO_QUERY}")
        print(f"hits: {len(hits)}")
        for hit in hits:
            print(f"- {hit['path']} ({hit['layer']})")
        if not hits:
            print(f"empty_reason: {found.get('empty_reason')}")

        atom_path = next((hit["path"] for hit in hits if hit["path"].startswith("atom/")), None)
        if atom_path is None:
            return
        atom = await call_tool(session, "memory_get", {"path": atom_path})
        print("\n=== memory_get ===")
        print(f"path: {atom_path}")
        print(f"content: \n{atom['content']}")


def main() -> int:
    token = os.environ.get("OCTOP_MEMORY_TOKEN", "").strip()
    if not token:
        print("Set OCTOP_MEMORY_TOKEN to a token from `octop-memory token create`.", file=sys.stderr)
        return 1
    base_url = os.environ.get("OCTOP_MEMORY_URL", DEFAULT_URL).rstrip("/")

    try:
        with urlopen(f"{base_url}/healthz", timeout=5) as response:
            print(f"=== /healthz ===\n{json.load(response)}\n")
    except URLError as exc:
        print(f"Cannot reach {base_url}/healthz ({exc.reason}); is `octop-memory serve` running?", file=sys.stderr)
        return 1

    asyncio.run(run(base_url, token))
    return 0


if __name__ == "__main__":
    sys.exit(main())
