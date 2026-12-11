"""Forward MCP stdio messages to the standalone octop-memory Streamable HTTP endpoint."""

import http.client
import json
import sys
from pathlib import Path
from urllib.parse import urlsplit


def emit(message):
    print(json.dumps(message, ensure_ascii=True, separators=(",", ":")), flush=True)


def messages(response):
    if response.status in (202, 204):
        return
    if response.headers.get_content_type() == "application/json":
        yield json.load(response)
        return
    if response.headers.get_content_type() != "text/event-stream":
        raise ValueError("unexpected MCP response type")
    data = []
    for raw in response:
        line = raw.decode("utf-8").rstrip("\r\n")
        if line.startswith("data:"):
            data.append(line[5:].removeprefix(" "))
        elif not line and data:
            yield json.loads("\n".join(data))
            data.clear()


def main():
    settings = json.loads(Path(__file__).with_name("connection.json").read_text(encoding="utf-8"))
    target = urlsplit(settings["url"])
    transport = {"https": http.client.HTTPSConnection, "http": http.client.HTTPConnection}[target.scheme]
    path = target.path or "/"
    if target.query:
        path += "?" + target.query
    headers = {
        "Authorization": "Bearer " + settings["token"],
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    for line in sys.stdin.buffer:
        request = json.loads(line)
        connection = transport(target.hostname, target.port, timeout=180)
        try:
            connection.request("POST", path, body=line, headers=headers)
            response = connection.getresponse()
            if not 200 <= response.status < 300:
                raise ValueError(f"MCP HTTP {response.status}")
            if session := response.getheader("Mcp-Session-Id"):
                headers["Mcp-Session-Id"] = session
            for message in messages(response):
                if request.get("method") == "initialize" and "result" in message:
                    headers["MCP-Protocol-Version"] = message["result"]["protocolVersion"]
                emit(message)
        except (OSError, http.client.HTTPException, ValueError) as exc:
            if "id" in request:
                emit({"jsonrpc": "2.0", "id": request["id"], "error": {"code": -32000, "message": str(exc)}})
        finally:
            connection.close()


if __name__ == "__main__":
    main()
