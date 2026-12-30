"""Antigravity MCP and native hook registration. Embedded in the standalone sh and PowerShell installers."""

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
        # agy creates an empty mcp_config.json on first launch.
        raw = path.read_text(encoding="utf-8-sig")
        data = json.loads(raw) if raw.strip() else {}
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


def _agy_hook_identity(entry):
    # The host lets users disable a named hook without deleting its handlers.
    if not isinstance(entry, dict):
        return None
    handlers = {k: v for k, v in entry.items() if k != "enabled"}
    return hashlib.sha256(json.dumps(handlers, sort_keys=True).encode()).hexdigest()


def _agy_mode(owned, old_hooks):
    flags = {
        "OCTOP_ANTIGRAVITY_MCP_ONLY": "mcp_only",
        "OCTOP_ANTIGRAVITY_READ_ONLY": "read_only",
    }
    selected = [(key, mode) for key, mode in flags.items() if os.environ.get(key)]
    if len(selected) > 1:
        raise ValueError("Choose only one Antigravity mode flag")
    if selected:
        flag, mode = selected[0]
        if os.environ[flag] not in ("0", "1"):
            raise ValueError(f"{flag} must be 0 or 1")
        return mode if os.environ[flag] == "1" else "auto"
    # Legacy receipts never authorized implicit transmission of conversation text.
    mode = owned.get("mode", "mcp_only" if owned or old_hooks else "auto")
    if mode not in ("mcp_only", "read_only", "auto"):
        raise ValueError("Unknown Antigravity mode in registration receipt")
    return mode


def configure_antigravity(project, url=None, token=None, relay=None, *, install_hooks=None, remove_hooks=None):
    """Install or remove owned entries for this scope, preserving other servers and hooks."""
    scope = "global"
    folder = Path.home() / ".gemini" / "config"
    if project:
        project = Path(project).resolve(strict=True)
        scope = hashlib.sha256(os.fsencode(os.path.normcase(project))).hexdigest()[:24]
        folder = project / ".agents"
        if folder.is_symlink():
            raise ValueError("Refusing to install through a symlinked .agents directory")
    state = Path.home() / ".octop-memory" / "antigravity" / scope
    config = folder / "mcp_config.json"
    hooks = folder / "hooks.json"
    target = state / "hooks"
    receipt = state / "registration.json"
    # An older installer can replace/remove the MCP receipt. Its lack of a mode
    # disables hooks immediately. Keep their ownership proof for clean removal.
    hook_receipt = state / "hook-registration.json"
    if url is None and not receipt.exists() and not hook_receipt.exists():
        return

    with _agy_lock(state):
        owned = _agy_read(receipt)
        old_hooks = set(_agy_read(hook_receipt).get("hooks", []))
        if url is None and not owned and not old_hooks:
            return
        mode = _agy_mode(owned, old_hooks) if url is not None else "mcp_only"
        change_hooks = mode != "mcp_only" or bool(old_hooks)
        if config.is_symlink() or (change_hooks and hooks.is_symlink()):
            raise ValueError("Refusing to overwrite a symlinked Antigravity registration")
        catalog = _agy_read(config)
        servers = catalog.setdefault("mcpServers", {})
        if not isinstance(servers, dict):
            raise ValueError(f"Invalid mcpServers in {config}")
        key = "octop-memory"
        previous = servers.get(key)
        if key in servers and _agy_identity(previous) not in owned.get("entries", []):
            raise ValueError(f"Antigravity MCP entry {key!r} is user-managed or changed in {config}; preserving it")

        handlers = _agy_read(hooks) if change_hooks else {}
        current = handlers.get(key)
        if key in handlers and _agy_hook_identity(current) not in old_hooks:
            raise ValueError(f"Antigravity hook {key!r} is user-managed or changed in {hooks}; preserving it")
        if change_hooks and (target.is_symlink() or any(f.is_symlink() for f in target.rglob("*"))):
            raise ValueError("Refusing to overwrite symlinked Antigravity hook files")

        script = state / "stdio.py"
        connection = state / "connection.json"
        if url is not None:
            if project:
                entry = {"command": sys.executable, "args": [str(script)]}
            else:
                entry = {"serverUrl": url, "headers": {"Authorization": "Bearer " + token}}
            updated = {**(previous or {}), **entry}
            fingerprint = _agy_identity(updated)
            # Publish a disabled intermediate receipt first. Never authorize
            # a half-updated installation or a stale worker with rotated keys.
            _agy_write(receipt, {"entries": sorted(set(owned.get("entries", [])) | {fingerprint})})
            if mode != "mcp_only":
                installed = install_hooks(target, mode)
                if current and "enabled" in current:
                    installed["enabled"] = current["enabled"]
                handlers[key] = installed
                hook_hash = _agy_hook_identity(installed)
                _agy_write(hook_receipt, {"hooks": sorted(old_hooks | {hook_hash})})
            if project:
                _agy_write(script, relay)
                _agy_write(connection, {"url": url, "token": token})
            servers[key] = updated
            _agy_write(config, catalog, shared=bool(project))
            if mode != "mcp_only":
                _agy_write(hooks, handlers, shared=bool(project))
                _agy_write(hook_receipt, {"hooks": [hook_hash]})
                print(f"  ✓ Antigravity {mode} → {hooks} (PreInvocation" + (" + Stop)" if mode == "auto" else ")"))
            else:
                print("  · 仅注册 MCP，启用召回和采集请设置 OCTOP_ANTIGRAVITY_MCP_ONLY=0 后重新安装")
        elif key in servers:
            del servers[key]
            _agy_write(config, catalog, shared=bool(project))

        if change_hooks and mode == "mcp_only":
            if key in handlers:
                del handlers[key]
                _agy_write(hooks, handlers, shared=bool(project))
            remove_hooks(target)
            hook_receipt.unlink(missing_ok=True)
        if url is not None:
            _agy_write(receipt, {"entries": [fingerprint], "mode": mode})
            print(f"  ✓ Antigravity MCP → {config}")
        else:
            if project:
                connection.unlink(missing_ok=True)
                script.unlink(missing_ok=True)
            receipt.unlink(missing_ok=True)
            print(f"  ✓ Removed Antigravity registration → {config}")
