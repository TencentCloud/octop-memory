"""``octop-memory openclaw`` — manage the OpenClaw native plugin slot.

These operator-facing subcommands wire up octopmemory without requiring
manual edits to ``openclaw.json``:

- ``openclaw setup`` — write ``plugins.slots.memory: octopmemory``, the
  default ``plugins.entries.octopmemory.config`` block, and the
  ``hooks.allowConversationAccess`` opt-in (required by OpenClaw >=2026.4.29
  for agent_end capture); idempotent.
- ``openclaw doctor`` — sanity check: openclaw config exists, plugin
  dir present, manifest parses, slot pointed at us, bridge importable.
- ``openclaw uninstall`` — remove our slot binding (does NOT delete
  data; namespace SQLite stays).
- ``openclaw print-config`` — emit a sample plugin config block to
  stdout (for users who'd rather copy-paste).

We stop short of installing the npm dependencies / building the TS
shell — that's outside the Python CLI's responsibility (the user runs
``npm install && npm run build`` in ``plugins/openclaw/octopmemory``
themselves, per its README).
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

import click

DEFAULT_OPENCLAW_HOME = Path("~/.openclaw").expanduser()
DEFAULT_OPENCLAW_CONFIG = DEFAULT_OPENCLAW_HOME / "openclaw.json"
DEFAULT_EXTENSIONS_DIR = DEFAULT_OPENCLAW_HOME / "extensions"
DEFAULT_HOST_FILES_ALLOW = ["topics/*.md", "projects/*.md"]

PLUGIN_ID = "octopmemory"
_REMOTE_NOTICE = (
    "Remote hooks need an owner-private OpenClaw session with memoryAudience support. "
    "Restart the gateway and verify in an owner DM."
)
# Must match the TS plugin's fallback and setup.ts defaultNamespace() so the
# CLI, the plugin, and docs/integrations.md all resolve the same SQLite path.
DEFAULT_NAMESPACE = "openclaw__default"
NPM_PLUGIN_GLOB = "npm/projects/*/node_modules/@octop-memory/openclaw"
PROFILE_CHOICES = ("balanced", "low_latency", "proactive", "privacy", "archive", "eval")

_BALANCED_DEFAULTS: dict[str, Any] = {
    "mode": "self-hosted",
    "profile": "balanced",
    "host_files_allow": list(DEFAULT_HOST_FILES_ALLOW),
    "recall": {
        "mode": "tool_hint",
        "default_max_results": 5,
        "default_corpus": "all",
        "raw_policy": "fallback",
        "host_files_policy": "include",
        "citation_policy": "auto",
        "max_prompt_chars": 1200,
        "layer_order": ["atom", "host_file", "page", "raw"],
    },
    "capture": {
        "agent_end_hook": True,
        "host_files_watcher": True,
        "min_message_chars": 50,
        "include_roles": ["user", "assistant"],
        "include_tool_calls": False,
        "include_tool_results": False,
        "skip_memory_echo": True,
    },
    "privacy": {
        "redact_secrets": True,
        "redact_patterns": [],
        "store_raw_content": True,
        "store_tool_payloads": False,
    },
    "compaction": {
        "enabled": True,
        "soft_threshold_tokens": 4000,
        "force_flush_transcript_bytes": 2 * 1024 * 1024,
        "host_file_index_after_flush": True,
    },
}

_PROFILE_OVERRIDES: dict[str, dict[str, Any]] = {
    "balanced": {},
    "low_latency": {
        "recall": {
            "default_max_results": 3,
            "default_corpus": "memory",
            "raw_policy": "never",
            "host_files_policy": "off",
            "citation_policy": "off",
            "max_prompt_chars": 400,
            "layer_order": ["atom", "page"],
        },
        "capture": {"host_files_watcher": False, "min_message_chars": 100, "include_roles": ["user"]},
        "compaction": {"enabled": False},
    },
    "proactive": {"recall": {"mode": "hybrid", "citation_policy": "always"}, "capture": {"min_message_chars": 30}},
    "privacy": {
        "recall": {
            "default_corpus": "memory",
            "raw_policy": "never",
            "host_files_policy": "off",
            "citation_policy": "off",
            "layer_order": ["atom", "page"],
        },
        "capture": {"host_files_watcher": False, "min_message_chars": 120, "include_roles": ["user"]},
        "privacy": {"store_raw_content": False, "store_tool_payloads": False},
    },
    "archive": {
        "recall": {
            "default_max_results": 10,
            "raw_policy": "always",
            "citation_policy": "always",
            "max_prompt_chars": 2000,
            "layer_order": ["atom", "raw", "host_file", "page"],
        },
        "capture": {
            "min_message_chars": 0,
            "include_roles": ["user", "assistant", "tool"],
            "include_tool_calls": True,
            "include_tool_results": True,
        },
        "compaction": {"soft_threshold_tokens": 3000},
    },
    "eval": {
        "recall": {"citation_policy": "always", "layer_order": ["atom", "page", "raw", "host_file"]},
        "capture": {"min_message_chars": 0},
    },
}


# ---------------------------------------------------------------------------
# Group
# ---------------------------------------------------------------------------


@click.group(name="openclaw")
def openclaw_group() -> None:
    """Configure / inspect the OpenClaw native memory plugin slot."""


# ---------------------------------------------------------------------------
# setup
# ---------------------------------------------------------------------------


def _resolve_bridge_config(bridge_python: str | None) -> dict[str, str]:
    """Bridge launch config for the plugin.

    Bridge launch config for the plugin, from an explicit interpreter or
    auto-detected from the environment running this command.

    This command necessarily runs inside an environment where octop-memory
    is importable (pipx/uv tool venv, project venv, ...), so ``sys.executable``
    is always a working bridge interpreter — unlike the bare ``python3`` we
    used to default to, which points at the system interpreter that usually
    lacks the package. The ``octopmemory-bridge`` console script sitting
    next to the interpreter is preferred (written as ``bridge.command``, the
    form the TS plugin favours); the interpreter itself is the fallback
    (``bridge.python``, spawned via ``python -m``).
    """
    if bridge_python:
        return {"python": bridge_python, "log_level": "info"}
    script = Path(sys.executable).with_name("octopmemory-bridge")
    if script.exists():
        return {"command": str(script), "log_level": "info"}
    return {"python": sys.executable, "log_level": "info"}


# Only these fields change when switching between a local store and MCP.
# Keep unrelated fields (particularly llm.api_key) solely in the original file.
_MANAGED_FIELDS = (
    "profile",
    "mode",
    "backend",
    "db_path",
    "namespace",
    "host_files_root",
    "host_files_allow",
    "bridge",
    "capture",
    "recall",
    "privacy",
    "compaction",
)


def _write_private(path: Path, data: bytes) -> None:
    """Atomically publish a private file, with no shared temporary name."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
            tmp_path = Path(tmp.name)
            tmp.write(data)
        tmp_path.replace(path)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


class _RemoteFiles:
    """Own only the credentials created for this specific OpenClaw config."""

    def __init__(self, config: Path) -> None:
        suffix = "" if config.name == "openclaw.json" else "-" + hashlib.sha256(config.name.encode()).hexdigest()[:16]
        home = config.parent.resolve() / "octopmemory"
        self.connection = home / f"remote{suffix}.json"
        self.state = home / f"remote{suffix}.local.json"

    def read(self, current: dict[str, Any]) -> dict[str, Any] | None:
        if current.get("remote_config") != str(self.connection):
            return None
        if self.state.parent.is_symlink() or self.state.is_symlink() or not self.state.is_file():
            return None
        # A saved bridge path can be executed on --local. Trust only
        # owner-private restore settings from the expected installation.
        info = self.state.stat()
        if os.name == "posix" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
            return None
        try:
            state = _load_or_init(self.state)
        except click.UsageError:
            return None
        if state.get("owner") != PLUGIN_ID or not isinstance(state.get("local"), dict):
            return None
        return state

    def _unchanged(self, state: dict[str, Any]) -> bool:
        if self.connection.is_symlink():
            return False
        if not self.connection.exists():
            return True
        if not self.connection.is_file() or self.connection.stat().st_size > 16384:
            return False
        return state.get("digest") == hashlib.sha256(self.connection.read_bytes()).hexdigest()

    def install(self, current: dict[str, Any], url: str, token: str, path: Path, payload: bytes) -> None:
        from octop_memory.adapters.remote import RemoteMemory

        state = self.read(current)
        if state is None or not self._unchanged(state):
            if self.connection.parent.is_symlink() or any(
                f.is_symlink() or f.exists() for f in (self.state, self.connection)
            ):
                raise click.ClickException("Refusing to overwrite unmanaged or modified OpenClaw connection files.")
            local = {k: current[k] for k in _MANAGED_FIELDS if k in current} if "remote_config" not in current else {}
            state = {"owner": PLUGIN_ID, "local": local}
        # Roll back both private files on a failed publication. No plaintext
        # credential backup is written to disk.
        before = {f: f.read_bytes() if f.exists() else None for f in (self.connection, self.state)}
        try:
            RemoteMemory.write_file(self.connection, url, token)
            state["digest"] = hashlib.sha256(self.connection.read_bytes()).hexdigest()
            _write_private(self.state, json.dumps(state).encode())
            _write_private(path, payload)
        except (OSError, RuntimeError):
            for file, old_bytes in before.items():
                if old_bytes is None:
                    file.unlink(missing_ok=True)
                else:
                    _write_private(file, old_bytes)
            raise

    def remove(self, current: dict[str, Any], *, keep_local: bool) -> None:
        state = self.read(current)
        if state is not None:
            if self._unchanged(state):
                self.connection.unlink(missing_ok=True)
            else:
                click.echo("Preserved an externally modified connection file.")
            if not keep_local:
                self.state.unlink(missing_ok=True)


def _configure_remote(
    previous: dict[str, Any],
    files: _RemoteFiles,
    *,
    profile: str | None,
    namespace: str | None,
    bridge_python: str | None,
    recall_mode: str | None,
    agent_end_hook: bool | None,
    extract: bool | None,
) -> dict[str, Any]:
    preset = profile or previous.get("profile", "balanced")
    if preset not in PROFILE_CHOICES:
        raise click.UsageError("Unknown OpenClaw memory profile.")
    cfg = _profile_config(preset)
    # Preserve explicit privacy/capture restrictions even on the first switch.
    keep_settings = not profile or profile == previous.get("profile")
    if preset == "balanced":
        cfg["capture"]["min_message_chars"] = 0
    if keep_settings:
        cfg = _deep_merge(cfg, {key: previous[key] for key in ("recall", "capture", "privacy") if key in previous})
    cfg.update(
        backend="remote",
        remote_config=str(files.connection),
        namespace=namespace or previous.get("namespace") or DEFAULT_NAMESPACE,
        bridge=_resolve_bridge_config(bridge_python),
    )
    if previous.get("backend") == "remote" and not bridge_python and previous.get("bridge"):
        cfg["bridge"] = previous["bridge"]
    cfg.pop("host_files_allow", None)
    cfg["compaction"].update(enabled=False, host_file_index_after_flush=False)
    recall = cfg["recall"]
    preserve_mode = previous.get("backend") == "remote" or recall.get("mode") == "off"
    recall.update(mode=recall_mode or (recall["mode"] if preserve_mode else "hybrid"), host_files_policy="off")
    capture = cfg["capture"]
    capture.update(host_files_watcher=False, include_tool_calls=False, include_tool_results=False)
    capture["include_roles"] = [r for r in capture["include_roles"] if r in ("user", "assistant")]
    if agent_end_hook is not None:
        capture["agent_end_hook"] = agent_end_hook
    capture["extract_on_agent_end"] = extract if extract is not None else capture.get("extract_on_agent_end", True)
    return cfg


def _connection_file(config: dict[str, Any]) -> Path:
    raw = config.get("remote_config")
    if not isinstance(raw, str) or not Path(raw).is_absolute():
        raise click.ClickException("Remote OpenClaw needs an absolute remote_config path. Reinstall with --url.")
    return Path(raw)


@openclaw_group.command(name="setup")
@click.option("--url", help="Use HTTP MCP and a dedicated space token from OCTOP_MEMORY_TOKEN.")
@click.option("--local", is_flag=True, help="Restore the local backend instead of HTTP MCP.")
@click.option("--extract/--no-extract", default=None, help="Request extraction after capture (remote default: on).")
@click.option(
    "--openclaw-config",
    type=click.Path(dir_okay=False, path_type=Path),
    default=DEFAULT_OPENCLAW_CONFIG,
    show_default=True,
    help="Path to OpenClaw's openclaw.json config file.",
)
@click.option(
    "--profile",
    type=click.Choice(PROFILE_CHOICES),
    default=None,
    help="Scenario preset for recall/capture/privacy defaults (initial default: balanced).",
)
@click.option(
    "--namespace",
    default=None,
    help=(
        f"Memory namespace (default: '{DEFAULT_NAMESPACE}', always written explicitly "
        "so the plugin does not derive its own). "
        "Use this to share memory across machines / agents under one identity."
    ),
)
@click.option(
    "--db-path",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help=(
        "SQLite path. Defaults to <openclaw-home>/octopmemory/<namespace>/memory.sqlite — "
        "under the OpenClaw home because sandboxed deployments (openclaw-security/bwrap) "
        "only bind that directory into plugin subprocesses; ~/.octopmemory is invisible there."
    ),
)
@click.option(
    "--workspace",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help=(
        "Workspace dir for D51-C host_files watcher. Defaults to ~/.openclaw/workspace "
        "or ~/.openclaw/workspace-<OPENCLAW_PROFILE>."
    ),
)
@click.option(
    "--host-files-allow",
    multiple=True,
    help=(
        "Additional relative Markdown glob to index under the workspace, e.g. topics/*.md. "
        "May be repeated or comma-separated."
    ),
)
@click.option(
    "--no-host-files-watcher",
    is_flag=True,
    default=False,
    help="Disable host_files watcher even though it is on by default.",
)
@click.option(
    "--bridge-python",
    default=None,
    help=(
        "Python interpreter the TS plugin should spawn for the bridge subprocess. "
        "Default: auto-detected from the environment running this command — the "
        "octopmemory-bridge console script next to this interpreter when present "
        "(written as bridge.command), else this interpreter itself (bridge.python). "
        "Only pass this to point the bridge at a different environment."
    ),
)
@click.option(
    "--recall-mode",
    type=click.Choice(["off", "tool_hint", "hybrid"]),
    default=None,
    help=(
        "Memory prompt mode: off=no memory prompt, tool_hint=tools-only hint (local default), "
        "hybrid=prefetch active facts when the host invokes the recall prefetch hook (remote default)."
    ),
)
@click.option(
    "--agent-end-hook/--no-agent-end-hook",
    default=None,
    help="Enable or disable agent_end auto-capture (default on).",
)
@click.option(
    "--dry-run",
    is_flag=True,
    default=False,
    help="Preview managed plugin settings without writing any files.",
)
def setup_cmd(
    openclaw_config: Path,
    profile: str | None,
    url: str | None,
    local: bool,
    extract: bool | None,
    namespace: str | None,
    db_path: Path | None,
    workspace: Path | None,
    host_files_allow: tuple[str, ...],
    no_host_files_watcher: bool,
    bridge_python: str | None,
    recall_mode: str | None,
    agent_end_hook: bool | None,
    dry_run: bool,
) -> None:
    """Wire ``plugins.slots.memory: octopmemory`` into ``openclaw.json``.

    Existing config is preserved; only the relevant keys are
    inserted / overwritten. ``--dry-run`` is recommended on the first
    invocation so you can review the diff before persisting.
    """
    cfg = _load_or_init(openclaw_config)
    plugins = cfg.setdefault("plugins", {})
    if not isinstance(plugins, dict) or any(not isinstance(plugins.get(k, {}), dict) for k in ("slots", "entries")):
        raise click.UsageError("Expected JSON objects for OpenClaw plugins, slots and entries.")
    slots = plugins.setdefault("slots", {})
    entries = plugins.setdefault("entries", {})
    slots["memory"] = PLUGIN_ID
    entry = entries.setdefault(PLUGIN_ID, {})
    if not isinstance(entry, dict) or not isinstance(entry.get("hooks", {}), dict):
        raise click.UsageError("Invalid OpenClaw memory plugin entry.")
    current = entry.get("config", {})
    if not isinstance(current, dict) or current.get("backend", "sqlite") not in ("sqlite", "postgres", "remote"):
        raise click.UsageError("Invalid OpenClaw memory configuration. Check the backend before setup.")
    if any(not isinstance(current.get(k, {}), dict) for k in ("recall", "capture", "privacy", "bridge")):
        raise click.UsageError("Expected JSON objects for OpenClaw memory settings.")
    if local and url is not None:
        raise click.UsageError("Choose --url or --local.")
    was_remote = current.get("backend") == "remote"
    if "remote_config" in current and not was_remote:
        raise click.UsageError("OpenClaw has remote_config without backend=remote. Check the existing settings.")
    remote = url is not None or (was_remote and not local)
    files = _RemoteFiles(openclaw_config)
    token = os.getenv("OCTOP_MEMORY_TOKEN", "")
    if remote:
        from octop_memory.adapters.remote import RemoteError, RemoteMemory

        if db_path is not None or workspace is not None or host_files_allow:
            raise click.UsageError("Remote memory cannot use --db-path, --workspace or --host-files-allow.")
        try:
            if url is not None:
                if not token and not dry_run:
                    raise click.UsageError("Set OCTOP_MEMORY_TOKEN to a dedicated space token.")
                RemoteMemory.validate(url, token or "dry-run")
            else:
                RemoteMemory.from_file(
                    _connection_file(current),
                    source="openclaw",
                    namespace=current.get("namespace") or DEFAULT_NAMESPACE,
                )
        except RemoteError as exc:
            raise click.UsageError(str(exc)) from exc
        managed = _configure_remote(
            current,
            files,
            profile=profile,
            namespace=namespace,
            bridge_python=bridge_python,
            recall_mode=recall_mode,
            agent_end_hook=agent_end_hook,
            extract=extract,
        )
        if url is None:
            managed["remote_config"] = current["remote_config"]
    else:
        saved = files.read(current) if was_remote else None
        if was_remote and current.get("remote_config") == str(files.connection) and saved is None:
            raise click.ClickException("Cannot verify the original local settings. Check the private connection files.")
        prior = (saved["local"] if saved else {}) if was_remote else current
        managed = _local_settings(
            prior,
            openclaw_config,
            profile,
            namespace,
            db_path,
            bridge_python,
            recall_mode,
            agent_end_hook,
            extract,
            workspace,
            host_files_allow,
            no_host_files_watcher,
        )

    # Keep custom plugin options in place and never duplicate local LLM
    # credentials in a recovery file or dry-run output.
    plugin_cfg = {k: v for k, v in current.items() if k not in _MANAGED_FIELDS and k != "remote_config"}
    plugin_cfg.update(managed)
    entry.update(enabled=True, config=plugin_cfg)
    entry.setdefault("hooks", {}).setdefault("allowConversationAccess", True)
    prompt_disabled = entry["hooks"].get("allowPromptModification") is False
    if dry_run:
        preview = {
            "enabled": True,
            "hooks": {
                "allowConversationAccess": entry["hooks"]["allowConversationAccess"],
                **({"allowPromptModification": False} if prompt_disabled else {}),
            },
            "config": managed,
        }
        click.echo(json.dumps({"plugins": {"slots": {"memory": PLUGIN_ID}, "entries": {PLUGIN_ID: preview}}}, indent=2))
        return

    payload = (json.dumps(cfg, indent=2, ensure_ascii=False) + "\n").encode()
    if url is not None:
        try:
            files.install(current, url, token, openclaw_config, payload)
        except (OSError, RuntimeError) as exc:
            raise click.ClickException("Cannot write OpenClaw memory configuration.") from exc
    else:
        _write_private(openclaw_config, payload)
        if was_remote and local:
            files.remove(current, keep_local=False)
    click.echo(f"wrote {openclaw_config}")
    click.echo(f"  plugins.slots.memory = {PLUGIN_ID}")
    click.echo(
        f"  plugins.entries.{PLUGIN_ID}.hooks.allowConversationAccess = {entry['hooks']['allowConversationAccess']}"
    )
    click.echo(f"  plugins.entries.{PLUGIN_ID}.config.namespace = {plugin_cfg.get('namespace', DEFAULT_NAMESPACE)}")
    if remote:
        click.echo("  backend = remote (HTTP MCP). Install a matching remote-capable OpenClaw plugin.")
        if prompt_disabled:
            click.echo("  allowPromptModification=false prevents automatic remote turns. Check host permissions.")
        click.echo(f"  {_REMOTE_NOTICE}")
    elif "db_path" in plugin_cfg:
        click.echo(f"  plugins.entries.{PLUGIN_ID}.config.db_path = {plugin_cfg['db_path']}")
    bridge_cfg = plugin_cfg.get("bridge", {})
    for key in ("command", "python"):
        if key in bridge_cfg:
            click.echo(f"  plugins.entries.{PLUGIN_ID}.config.bridge.{key} = {bridge_cfg[key]}")
            break
    if "host_files_root" in plugin_cfg:
        click.echo(f"  plugins.entries.{PLUGIN_ID}.config.host_files_root = {plugin_cfg['host_files_root']}")
    click.echo("")
    click.echo("Next steps:")
    if remote:
        click.echo("  1. Use the matching OpenClaw plugin build with remote_config support.")
    else:
        click.echo("  1. Install the plugin: openclaw plugins install @octop-memory/openclaw")
    click.echo("     (or from source: cd plugins/openclaw/octopmemory && npm install && npm run build,")
    click.echo(f"      then cp -r — not symlink — into {DEFAULT_EXTENSIONS_DIR}/{PLUGIN_ID})")
    click.echo("  2. Restart OpenClaw (openclaw gateway restart).")
    click.echo("")
    click.echo(f"Verify: octop-memory openclaw doctor --openclaw-config {openclaw_config}")


def _local_settings(
    prior: dict[str, Any],
    config: Path,
    profile: str | None,
    namespace: str | None,
    db_path: Path | None,
    bridge_python: str | None,
    recall_mode: str | None,
    agent_end_hook: bool | None,
    extract: bool | None,
    workspace: Path | None,
    host_files_allow: tuple[str, ...],
    no_host_files_watcher: bool,
) -> dict[str, Any]:
    local = {k: prior[k] for k in _MANAGED_FIELDS if k in prior}
    fresh = not local
    if fresh or profile is not None:
        local.update(_profile_config(profile or "balanced"))
    if fresh or namespace:
        local["namespace"] = namespace or DEFAULT_NAMESPACE
    if db_path or fresh or namespace:
        resolved_db = db_path or config.parent / "octopmemory" / local["namespace"] / "memory.sqlite"
        local["db_path"] = str(resolved_db.expanduser())
    if bridge_python or fresh:
        local["bridge"] = _resolve_bridge_config(bridge_python)
    if recall_mode is not None or profile:
        local.setdefault("recall", {})["mode"] = recall_mode or "tool_hint"
    if agent_end_hook is not None:
        local.setdefault("capture", {})["agent_end_hook"] = agent_end_hook
    if extract is not None:
        local.setdefault("capture", {})["extract_on_agent_end"] = extract
    if host_files_allow:
        local["host_files_allow"] = _split_csv_options(host_files_allow)
    if no_host_files_watcher:
        local.setdefault("capture", {})["host_files_watcher"] = False
        local.pop("host_files_root", None)
    elif workspace or (fresh and local.get("capture", {}).get("host_files_watcher")):
        local.setdefault("capture", {})["host_files_watcher"] = True
        local["host_files_root"] = str((workspace or _default_openclaw_workspace()).expanduser().resolve())
    return local


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------


@openclaw_group.command(name="doctor")
@click.option(
    "--openclaw-config",
    type=click.Path(dir_okay=False, path_type=Path),
    default=DEFAULT_OPENCLAW_CONFIG,
    show_default=True,
)
@click.option(
    "--extensions-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=DEFAULT_EXTENSIONS_DIR,
    show_default=True,
)
def doctor_cmd(openclaw_config: Path, extensions_dir: Path) -> None:
    """Sanity-check the octopmemory plugin install.

    Each check prints OK / FAIL / WARN. Exits with code 0 if all FAIL
    checks pass; WARN-only is still considered healthy.
    """
    failed: list[str] = []
    remote = False

    def ok(msg: str) -> None:
        click.echo(f"  [OK]   {msg}")

    def fail(msg: str) -> None:
        click.echo(f"  [FAIL] {msg}")
        failed.append(msg)

    def warn(msg: str) -> None:
        click.echo(f"  [WARN] {msg}")

    click.echo(f"Checking {openclaw_config} ...")
    if not openclaw_config.exists():
        fail(f"openclaw config not found: {openclaw_config}")
    else:
        ok(f"openclaw config exists ({openclaw_config})")
        try:
            cfg = json.loads(openclaw_config.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            fail(f"openclaw config not parseable: {exc}")
            cfg = None
        if cfg is not None:
            slot = cfg.get("plugins", {}).get("slots", {}).get("memory")
            if slot == PLUGIN_ID:
                ok(f"plugins.slots.memory = {PLUGIN_ID}")
            elif slot is None:
                fail("plugins.slots.memory is unset (run `octop-memory openclaw setup`)")
            else:
                warn(f"plugins.slots.memory = {slot!r} (not {PLUGIN_ID!r})")
            entry = cfg.get("plugins", {}).get("entries", {}).get(PLUGIN_ID)
            if entry is None:
                warn(f"plugins.entries.{PLUGIN_ID} missing — slot points at us but no config block")
            elif entry.get("enabled") is False:
                fail(f"plugins.entries.{PLUGIN_ID}.enabled = false")
            else:
                ok(f"plugins.entries.{PLUGIN_ID}.enabled = true")
                memory_cfg = entry.get("config", {})
                remote = memory_cfg.get("backend") == "remote"
                if remote:
                    from octop_memory.adapters.remote import RemoteError, RemoteMemory

                    try:
                        RemoteMemory.from_file(
                            _connection_file(memory_cfg),
                            source="openclaw",
                            namespace=memory_cfg.get("namespace") or DEFAULT_NAMESPACE,
                        )
                        ok("Private HTTP MCP configuration is valid (offline check only)")
                    except (RemoteError, click.ClickException) as exc:
                        fail(str(exc))
                    click.echo(f"  {_REMOTE_NOTICE}")
                elif "remote_config" in memory_cfg:
                    fail("OpenClaw has remote_config without backend=remote")
                hooks_cfg = entry.get("hooks")
                if remote and isinstance(hooks_cfg, dict) and hooks_cfg.get("allowPromptModification") is False:
                    automatic = memory_cfg.get("recall", {}).get("mode") == "hybrid" or (
                        memory_cfg.get("capture", {}).get("agent_end_hook", True)
                        and memory_cfg.get("privacy", {}).get("store_raw_content", True)
                    )
                    if automatic:
                        fail("allowPromptModification=false prevents before_prompt_build for remote turns")
                if isinstance(hooks_cfg, dict) and hooks_cfg.get("allowConversationAccess") is True:
                    ok(f"plugins.entries.{PLUGIN_ID}.hooks.allowConversationAccess = true")
                else:
                    fail(
                        f"plugins.entries.{PLUGIN_ID}.hooks.allowConversationAccess is not true — "
                        "OpenClaw >=2026.4.29 silently drops agent_end auto-capture without this "
                        "opt-in (re-run `octop-memory openclaw setup`)"
                    )

    # The plugin lives either in the manual-install extensions dir or wherever
    # `openclaw plugins install` put it (~/.openclaw/npm/projects/<hash>/...).
    npm_candidates = sorted(openclaw_config.parent.glob(NPM_PLUGIN_GLOB))
    plugin_dir = next((d for d in [extensions_dir / PLUGIN_ID, *npm_candidates] if d.exists()), None)
    click.echo(f"\nChecking plugin directory ({extensions_dir / PLUGIN_ID}) ...")
    if plugin_dir is None:
        fail(
            f"plugin directory missing: {extensions_dir / PLUGIN_ID} "
            f"(also checked {openclaw_config.parent / NPM_PLUGIN_GLOB})"
        )
    elif plugin_dir.is_symlink():
        fail("plugin directory is a symlink — OpenClaw v2026.4.11+ rejects these")
    else:
        ok(f"plugin directory exists ({plugin_dir})")
        manifest_path = plugin_dir / "openclaw.plugin.json"
        if not manifest_path.exists():
            fail(f"manifest missing: {manifest_path}")
        else:
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                if manifest.get("kind") == "memory" and manifest.get("id") == PLUGIN_ID:
                    ok(f"manifest kind=memory id={PLUGIN_ID}")
                    if remote:
                        props = manifest.get("configSchema", {}).get("properties", {})
                        if "remote" not in props.get("backend", {}).get("enum", []) or "remote_config" not in props:
                            fail("This OpenClaw plugin lacks HTTP MCP support. Install a matching plugin build.")
                else:
                    fail(f"manifest kind/id mismatch: {manifest.get('id')!r} / {manifest.get('kind')!r}")
            except (json.JSONDecodeError, OSError) as exc:
                fail(f"manifest not parseable: {exc}")
        if not (plugin_dir / "dist" / "index.js").exists():
            warn(f"{plugin_dir}/dist/index.js not built — run `npm install && npm run build`")
        else:
            ok("plugin TS shell is built (dist/index.js present)")

    click.echo("\nChecking Python bridge ...")
    try:
        # Doctor checks at *runtime* whether the bridge module imports
        # cleanly in the current env. A top-level import would fail
        # before this command even starts, defeating the purpose. We use
        # importlib.import_module (rather than a plain `import` statement)
        # purely for the ImportError side effect, so there's no unused
        # binding for ruff to flag.
        import importlib

        from octop_memory import __version__
        from octop_memory.adapters.bridge import PROTOCOL_VERSION

        importlib.import_module("octop_memory.adapters.bridge.server")

        ok(f"octop_memory {__version__} importable (bridge protocol {PROTOCOL_VERSION})")
    except ImportError as exc:
        fail(f"bridge server not importable: {exc}")

    if not remote:
        # FTS5 is a compile-time SQLite feature, not a pip dependency: the
        # bridge's whole recall path is FTS5-backed, so a Python whose
        # bundled SQLite lacks it cannot run at all. Detect it explicitly
        # rather than letting capture/recall crash at runtime.
        import sqlite3

        try:
            conn = sqlite3.connect(":memory:")
            try:
                conn.execute("CREATE VIRTUAL TABLE _probe_fts USING fts5(x)")
            finally:
                conn.close()
            ok(f"SQLite {sqlite3.sqlite_version} with FTS5")
        except sqlite3.OperationalError:
            fail(
                f"this Python's SQLite {sqlite3.sqlite_version} has no FTS5 module "
                "→ use a python.org / Homebrew / conda interpreter, or point bridge.command/python "
                "at a venv whose sqlite3 has FTS5"
            )

    click.echo("")
    if failed:
        click.echo(f"❌ {len(failed)} check(s) failed.")
        raise click.exceptions.Exit(1)
    click.echo("✅ All required checks passed.")


# ---------------------------------------------------------------------------
# uninstall
# ---------------------------------------------------------------------------


@openclaw_group.command(name="uninstall")
@click.option(
    "--openclaw-config",
    type=click.Path(dir_okay=False, path_type=Path),
    default=DEFAULT_OPENCLAW_CONFIG,
    show_default=True,
)
@click.confirmation_option(prompt=f"Remove the {PLUGIN_ID} slot binding? (your stored memory data is NOT deleted.)")
def uninstall_cmd(openclaw_config: Path) -> None:
    """Remove octopmemory from ``plugins.slots.memory``.

    Does NOT delete the SQLite store or the plugin directory; that's a
    separate manual step. We deliberately leave the entries block in
    place so reactivating later (``openclaw setup``) keeps user-tuned
    options. For a remote install disable the entry and remove only
    unmodified credentials owned by setup. Keep the settings for --local.
    """
    if not openclaw_config.exists():
        click.echo(f"nothing to remove: {openclaw_config} does not exist")
        return
    cfg = json.loads(openclaw_config.read_text(encoding="utf-8"))
    slots = cfg.get("plugins", {}).get("slots", {})
    if slots.get("memory") == PLUGIN_ID:
        del slots["memory"]
        entry = cfg["plugins"].get("entries", {}).get(PLUGIN_ID, {})
        current = entry.get("config", {})
        remote = current.get("backend") == "remote"
        if remote:
            # Do not leave active conversation hooks behind when detaching the slot.
            entry["enabled"] = False
        _write_private(openclaw_config, (json.dumps(cfg, indent=2, ensure_ascii=False) + "\n").encode())
        if remote:
            files = _RemoteFiles(openclaw_config)
            files.remove(current, keep_local=True)
            click.echo("Remote hooks disabled. Revoke this installation's token on the memory service.")
        click.echo(f"removed plugins.slots.memory ({PLUGIN_ID}) from {openclaw_config}")
    else:
        click.echo(f"no-op: plugins.slots.memory = {slots.get('memory')!r}, not {PLUGIN_ID!r}")


# ---------------------------------------------------------------------------
# print-config
# ---------------------------------------------------------------------------


@openclaw_group.command(name="print-config")
@click.option("--profile", type=click.Choice(PROFILE_CHOICES), default="balanced", show_default=True)
@click.option("--namespace", default="openclaw__default")
def print_config_cmd(profile: str, namespace: str) -> None:
    """Print a sample ``plugins.entries.octopmemory.config`` block."""
    plugin_cfg = _profile_config(profile)
    plugin_cfg["namespace"] = namespace
    plugin_cfg["bridge"] = {"python": "python3", "log_level": "info", "spawn_timeout_ms": 5000}
    if plugin_cfg["capture"].get("host_files_watcher"):
        plugin_cfg["host_files_root"] = str(_default_openclaw_workspace().expanduser().resolve())
    sample = {
        "plugins": {
            "slots": {"memory": PLUGIN_ID},
            "entries": {
                PLUGIN_ID: {
                    "enabled": True,
                    "config": plugin_cfg,
                }
            },
        }
    }
    click.echo(json.dumps(sample, indent=2, ensure_ascii=False))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _profile_config(profile: str) -> dict[str, Any]:
    cfg = _deep_merge(_BALANCED_DEFAULTS, _PROFILE_OVERRIDES[profile])
    cfg["profile"] = profile
    return cfg


def _default_openclaw_workspace() -> Path:
    profile = os.environ.get("OPENCLAW_PROFILE", "").strip()
    if profile and profile != "default":
        return DEFAULT_OPENCLAW_HOME / f"workspace-{profile}"
    return DEFAULT_OPENCLAW_HOME / "workspace"


def _split_csv_options(values: tuple[str, ...]) -> list[str]:
    out: list[str] = []
    for value in values:
        out.extend(part.strip() for part in value.split(",") if part.strip())
    return out


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in base.items():
        out[key] = _clone_json(value)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = _clone_json(value)
    return out


def _clone_json(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False))


def _load_or_init(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        loaded: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise click.UsageError("Expected an OpenClaw JSON object. Refusing to overwrite.")
        return loaded
    except json.JSONDecodeError as exc:
        raise click.UsageError(f"openclaw config at {path} is not valid JSON: {exc}; refusing to overwrite") from exc


__all__ = ["openclaw_group"]
