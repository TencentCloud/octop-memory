"""Unified host commands. Existing installers continue to own their configuration."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import click

from octop_memory.adapters.cli.openclaw_cmd import openclaw_group
from octop_memory.adapters.hosts import HostAdapter, host_adapters, plugin_root


@click.command(name="adapters")
@click.option("--json", "output_json", is_flag=True, help="Show adapter declarations as JSON.")
@click.pass_context
def adapters_cmd(ctx: click.Context, output_json: bool) -> None:
    """List available adapters and lifecycle capabilities, regardless of activation."""
    hosts = host_adapters().values()
    if output_json or ctx.obj.get("output_json"):
        click.echo(json.dumps([host.describe() for host in hosts], ensure_ascii=False, indent=2))
        return
    click.echo(f"{'HOST':15} {'TRANSPORT':16} {'BACKENDS':14} {'EXTRACTION':14} BEFORE TURN -> AFTER TURN")
    for host in hosts:
        click.echo(
            f"{host.id:15} {host.transport:16} {','.join(host.backends):14} {host.extraction:14}"
            f" {host.before_turn or '-'} -> {host.after_turn or '-'}"
        )


def _invoke(directory: str, module: str, args: list[str], token: str | None = None) -> None:
    # Run the exact bundled installer in its own module namespace. Never prefer an
    # unrelated octopmemory package in cwd or a stale executable found on PATH.
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join((str(plugin_root() / directory), str(Path(__file__).resolve().parents[3])))
    if directory == "hermes":
        env["OCTOP_HERMES_UNIFIED_CLI"] = "1"
    if token:
        env["OCTOP_MEMORY_TOKEN"] = token
    code = subprocess.run([sys.executable, "-P", "-m", module, *args], env=env, check=False).returncode
    if code:
        raise click.exceptions.Exit(code)


def _terminal(host: HostAdapter, action: str) -> click.Command:
    @click.command(name=host.id, help=f"{action.capitalize()} {host.label} using the terminal installer.")
    @click.option("--project", type=click.Path(file_okay=False), help="Limit the installation to this project.")
    def command(project: str | None, url: str | None = None, token: str | None = None) -> None:
        args = [action, "--terminals", host.id]
        if project:
            args.extend(["--project", project])
        if url:
            args.extend(["--url", url])
        _invoke("harness", "octopmemory_harness", args, token)

    if action == "install":
        click.option("--url", required=True, help="MCP URL. Supply token via OCTOP_MEMORY_TOKEN.")(command)
        click.option("--token", hidden=True)(command)
        if host.id == "codex":
            command.epilog = (
                "Set OCTOP_CODEX_EXTRACTION=codex-background for silent review with a signed-in Codex CLI. "
                "This consumes extra quota. "
                "Set OCTOP_CODEX_BACKGROUND_MODEL to override gpt-6-sol.\n\n"
                "Other extraction modes are server (default), codex and octop."
            )
    return command


@click.command(
    name="hermes",
    add_help_option=False,
    context_settings={"ignore_unknown_options": True},
)
@click.argument("args", nargs=-1, type=click.UNPROCESSED)
@click.pass_context
def _hermes(ctx: click.Context, args: tuple[str, ...]) -> None:
    """Manage the native Hermes provider using its original options."""
    assert ctx.parent is not None
    _invoke("hermes", "octopmemory.installer", [ctx.parent.info_name or "install", *args])


def _write_files(files: dict[Path, bytes], force: bool) -> None:
    # Check every destination before replacing any part of an existing extension.
    changed = {}
    for target, content in files.items():
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise click.ClickException(f"Expected a regular file at {target}")
        if target.exists() and not force:
            if target.read_bytes() == content:
                continue
            raise click.ClickException(f"{target} differs. Review it first, then use --force to replace it.")
        changed[target] = content
    for target, content in changed.items():
        target.parent.mkdir(parents=True, exist_ok=True)
        path = None
        try:
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
                path = Path(tmp.name)
                tmp.write(content)
            # These are public code files. Wally may be a different UID from
            # the installer on a shared volume. No owner credentials live here.
            path.chmod(0o644)
            path.replace(target)
        finally:
            if path is not None:
                path.unlink(missing_ok=True)


@click.command(name="wally")
@click.option("--data-dir", type=click.Path(file_okay=False, exists=True, path_type=Path), help="Wally data directory.")
@click.option("--zip", "archive", type=click.Path(dir_okay=False, path_type=Path), help="Export an uploadable ZIP.")
@click.option("--force", is_flag=True, help="Replace differing extension files or ZIP.")
def _wally(data_dir: Path | None, archive: Path | None, force: bool) -> None:
    """Install the extension into Wally Open or export it for the extension manager."""
    if (data_dir is None) == (archive is None):
        raise click.UsageError("Provide exactly one of --data-dir or --zip.")
    source = plugin_root() / "wally"
    files = {name: (source / name).read_bytes() for name in ("backend.py", "wally-extension.yaml")}
    if archive is not None:
        buffer = io.BytesIO()
        with ZipFile(buffer, "w") as bundle:
            for name, content in files.items():
                # Use a stable timestamp so an identical export is idempotent.
                bundle.writestr(ZipInfo(name), content, compress_type=ZIP_DEFLATED)
        _write_files({archive: buffer.getvalue()}, force)
        click.echo(f"Upload {archive} with the Wally extension manager.")
    else:
        assert data_dir is not None
        target = data_dir / "extensions" / "octop-memory-capture"
        if target.is_symlink() or target.parent.is_symlink():
            raise click.ClickException("Refusing to install through a symlink under the Wally data directory.")
        _write_files({target / name: content for name, content in files.items()}, force)
        click.echo(f"Installed Wally adapter in {target}")
    click.echo("Set OCTOP_WALLY_CONFIG on the Wally server and restart Wally.")


class _HostCommands(click.Group):
    """Resolve the host only when using an adapter command, leaving the core CLI independent."""

    def list_commands(self, ctx: click.Context) -> list[str]:
        return [h.id for h in host_adapters().values() if h.supports(self.name or "")]

    def get_command(self, ctx: click.Context, cmd_name: str) -> click.Command | None:
        host = host_adapters().get(cmd_name)
        action = self.name or ""
        if not host or not host.supports(action):
            return None
        if host.installer == "terminal":
            return _terminal(host, action)
        if host.installer == "openclaw":
            return openclaw_group.commands["setup" if action == "install" else action]
        return {"hermes": _hermes, "wally": _wally}[host.installer]


install_cmd = _HostCommands("install", help="Set up one host using its native installation options.")
uninstall_cmd = _HostCommands("uninstall", help="Remove managed entries for hosts with an automatic uninstaller.")
doctor_cmd = _HostCommands("doctor", help="Check native provider installations with the host diagnostics.")
