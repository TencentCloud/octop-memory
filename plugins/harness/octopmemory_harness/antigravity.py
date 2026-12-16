"""Antigravity MCP registration. Embedded in the standalone sh and PowerShell installers."""

import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path


def _agy_read(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(data, dict):
        raise ValueError(f"Expected a JSON object in {path}")
    return data


def _agy_write(path, content, *, shared=False):
    # Publish a complete file; the temporary file is private from creation.
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            if os.name == "nt" and not shared:
                subprocess.run(
                    ["icacls", name, "/inheritance:r", "/grant:r", os.environ["USERNAME"] + ":F"],
                    capture_output=True,
                    check=True,
                )
            stream.write(content if isinstance(content, str) else json.dumps(content, ensure_ascii=False, indent=2))
            stream.write("\n")
        if shared and path.is_file():
            os.chmod(name, stat.S_IMODE(path.stat().st_mode))
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


@contextmanager
def _agy_lock(state):
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (state / "install.lock").open("a+b") as handle:
        if os.name == "nt":
            import msvcrt

            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _agy_identity(entry):
    # Ignore client-managed fields such as disabledTools when recognizing an installation.
    if not isinstance(entry, dict):
        return None
    settings = [entry.get(k) for k in ("serverUrl", "command", "args", "url", "headers")]
    return hashlib.sha256(json.dumps(settings, sort_keys=True).encode()).hexdigest()


def configure_antigravity(project, url=None, token=None, relay=None):
    """Install or remove the owned entry for this scope, preserving other MCP servers."""
    scope = "global"
    folder = Path.home() / ".gemini" / "config"
    if project:
        project = Path(project).resolve(strict=True)
        scope = hashlib.sha256(os.fsencode(os.path.normcase(project))).hexdigest()[:24]
        folder = project / ".agents"
    state = Path.home() / ".octop-memory" / "antigravity" / scope
    config = folder / "mcp_config.json"
    receipt = state / "registration.json"
    if url is None and not receipt.exists():
        return

    with _agy_lock(state):
        owned = _agy_read(receipt)
        if url is None and not owned:
            return
        catalog = _agy_read(config)
        servers = catalog.setdefault("mcpServers", {})
        if not isinstance(servers, dict):
            raise ValueError(f"Invalid mcpServers in {config}")
        key = "octop-memory"
        previous = servers.get(key)
        if key in servers and _agy_identity(previous) not in owned.get("entries", []):
            raise ValueError(f"Antigravity MCP entry {key!r} is user-managed or changed in {config}; preserving it")

        script = state / "stdio.py"
        connection = state / "connection.json"
        if url is not None:
            if project:
                entry = {"command": sys.executable, "args": [str(script)]}
            else:
                entry = {"serverUrl": url, "headers": {"Authorization": "Bearer " + token}}
            updated = {**(previous or {}), **entry}
            fingerprint = _agy_identity(updated)
            # Record both sides of the atomic config replacement to recover from interruption.
            _agy_write(receipt, {"entries": sorted(set(owned.get("entries", [])) | {fingerprint})})
            if project:
                _agy_write(script, relay)
                _agy_write(connection, {"url": url, "token": token})
            servers[key] = updated
            _agy_write(config, catalog, shared=bool(project))
            _agy_write(receipt, {"entries": [fingerprint]})
            print(f"  ✓ Antigravity MCP → {config}")
        else:
            if key in servers:
                del servers[key]
                _agy_write(config, catalog, shared=bool(project))
            if project:
                connection.unlink(missing_ok=True)
                script.unlink(missing_ok=True)
            receipt.unlink(missing_ok=True)
            print(f"  ✓ Removed Antigravity MCP registration → {config}")
