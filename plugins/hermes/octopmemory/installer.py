"""Installer CLI for the OctopMemory Hermes provider package."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import click
from octopmemory import RemoteHermesAdapter, remote_configured, remote_credentials, remote_settings
from octopmemory.install_lib import (
    DEFAULT_HERMES_HOME,
    PLUGIN_ID,
    REQUIRED_PLUGIN_FILES,
    activate_provider,
    hermes_venv_python,
    missing_plugin_files,
    python_can_import_octop_memory,
    python_site_packages,
    read_memory_provider,
)

import octop_memory


@click.group()
def main() -> None:
    """Install / inspect the OctopMemory Hermes provider."""


@main.command(name="install")
@click.option(
    "--hermes-home",
    type=click.Path(file_okay=False, path_type=Path),
    default=DEFAULT_HERMES_HOME,
    show_default=True,
    help="Hermes home directory containing config.yaml.",
)
@click.option(
    "--hermes-source",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Hermes source checkout. Defaults to <hermes-home>/hermes-agent.",
)
@click.option(
    "--source-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="This provider's source directory. Defaults to the directory installer.py lives in.",
)
@click.option("--force", is_flag=True, default=False, help="Replace an existing octopmemory provider directory.")
@click.option("--url", help="Use remote HTTP MCP with OCTOP_MEMORY_TOKEN. Omit to preserve the current mode.")
@click.option("--local", is_flag=True, help="Remove the remote connection and use local SQLite again.")
@click.option(
    "--write-pth/--no-write-pth",
    default=True,
    show_default=True,
    help="Best-effort: add the installed octop_memory package location to Hermes venv via a .pth file.",
)
def install_cmd(
    hermes_home: Path,
    hermes_source: Path | None,
    source_dir: Path | None,
    force: bool,
    url: str | None,
    local: bool,
    write_pth: bool,
) -> None:
    """Install this provider package into Hermes and activate it."""
    hermes_home = hermes_home.expanduser().resolve()
    hermes_source = (hermes_source or hermes_home / "hermes-agent").expanduser().resolve()
    source_dir = (source_dir or Path(__file__).resolve().parent).expanduser().resolve()
    dest = hermes_source / "plugins" / "memory" / PLUGIN_ID

    _validate_source_dir(source_dir)
    if dest.is_symlink() or source_dir.is_relative_to(dest.resolve()) or dest.resolve().is_relative_to(source_dir):
        raise click.UsageError("Provider destination must be separate from the source and cannot be a symlink.")
    if url is not None and local:
        raise click.UsageError("Choose either --url or --local.")
    existing_remote = remote_configured(hermes_home)
    remote = url is not None or (existing_remote and not local)
    connection = remote_credentials(hermes_home)
    token = os.environ.get("OCTOP_MEMORY_TOKEN", "")
    if existing_remote and (local or url is not None) and not force:
        raise click.UsageError("Replacing the Hermes remote connection requires --force.")
    if remote or existing_remote:
        _check_connection_path(connection, removing=local)
    if remote:
        if not _supports_remote(source_dir):
            raise click.UsageError("Upgrade the Hermes plugin source before using remote memory.")
        try:
            from octop_memory.adapters.remote import RemoteMemory

            if url is not None:
                RemoteMemory.validate(url, token)
                remote_settings(hermes_home)
            else:
                RemoteHermesAdapter(hermes_home, primary=True)
        except (ImportError, RuntimeError, ValueError, OSError, TypeError, OverflowError) as exc:
            raise click.ClickException(
                "Check remote adapter support, --url, OCTOP_MEMORY_TOKEN, octopmemory.json and the connection file."
            ) from exc
    if dest.exists():
        if not force:
            raise click.UsageError(f"provider directory already exists: {dest}; pass --force to replace it")
        shutil.rmtree(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(
        source_dir,
        dest,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "installer.py"),
    )

    hermes_home.mkdir(parents=True, exist_ok=True)
    if url is not None:
        try:
            connection.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            RemoteMemory.write_file(connection, url, token)
        except (OSError, RuntimeError, ValueError) as exc:
            raise click.ClickException("Cannot write the private Hermes connection file.") from exc
    elif local and existing_remote:
        connection.unlink(missing_ok=True)
        connection.parent.rmdir()
    config_path = hermes_home / "config.yaml"
    backup_path = activate_provider(config_path)

    click.echo(f"installed {source_dir} -> {dest}")
    if backup_path is not None:
        click.echo(f"backed up {config_path} -> {backup_path}")
    click.echo(f"set memory.provider = {PLUGIN_ID}")
    click.echo("Using remote HTTP MCP." if remote else "Using local SQLite.")

    if write_pth:
        _write_octop_memory_path_hint(hermes_source)

    click.echo("")
    doctor = "octop-memory doctor hermes" if os.getenv("OCTOP_HERMES_UNIFIED_CLI") else "octop-memory-hermes doctor"
    click.echo(f"Verify with {doctor} --hermes-home {hermes_home} --hermes-source {hermes_source}")


@main.command(name="doctor")
@click.option(
    "--hermes-home",
    type=click.Path(file_okay=False, path_type=Path),
    default=DEFAULT_HERMES_HOME,
    show_default=True,
)
@click.option(
    "--hermes-source",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help="Hermes source checkout. Defaults to <hermes-home>/hermes-agent.",
)
def doctor_cmd(hermes_home: Path, hermes_source: Path | None) -> None:
    """Check whether the OctopMemory Hermes provider is installed and active."""
    hermes_home = hermes_home.expanduser().resolve()
    hermes_source = (hermes_source or hermes_home / "hermes-agent").expanduser().resolve()
    plugin_dir = hermes_source / "plugins" / "memory" / PLUGIN_ID
    config_path = hermes_home / "config.yaml"
    failed: list[str] = []

    def ok(msg: str) -> None:
        click.echo(f"  [OK]   {msg}")

    def fail(msg: str) -> None:
        click.echo(f"  [FAIL] {msg}")
        failed.append(msg)

    def warn(msg: str) -> None:
        click.echo(f"  [WARN] {msg}")

    click.echo(f"Checking {config_path} ...")
    if not config_path.exists():
        fail(f"Hermes config not found: {config_path}")
    else:
        provider = read_memory_provider(config_path.read_text(encoding="utf-8"))
        if provider == PLUGIN_ID:
            ok(f"memory.provider = {PLUGIN_ID}")
        elif provider is None:
            fail("memory.provider is unset (run `octop-memory-hermes install`)")
        else:
            fail(f"memory.provider = {provider!r}, not {PLUGIN_ID!r}")

    click.echo(f"\nChecking {plugin_dir} ...")
    if not plugin_dir.exists():
        fail(f"provider directory missing: {plugin_dir}")
    else:
        ok(f"provider directory exists ({plugin_dir})")
        for name in REQUIRED_PLUGIN_FILES:
            path = plugin_dir / name
            if path.exists():
                ok(f"{name} exists")
            else:
                fail(f"{name} missing: {path}")

    remote = remote_configured(hermes_home)
    if remote:
        if not _supports_remote(plugin_dir):
            fail("Installed provider lacks remote memory support.")
        try:
            RemoteHermesAdapter(hermes_home, primary=True)
        except (ImportError, RuntimeError, ValueError, OSError, TypeError, OverflowError):
            fail("Check remote adapter support, octopmemory.json and the private connection file.")
        else:
            ok("Remote HTTP MCP connection configured (offline check).")
    else:
        ok("Local SQLite mode.")

    click.echo("\nChecking Hermes Python environment ...")
    hermes_python = hermes_venv_python(hermes_source)
    if not hermes_python.exists():
        warn(f"Hermes venv python not found: {hermes_python}")
    elif python_can_import_octop_memory(hermes_python, remote=remote):
        ok("Hermes Python can import octop_memory")
    else:
        required = "octop_memory.adapters.remote" if remote else "octop_memory"
        fail(f"Hermes Python cannot import {required}: {hermes_python}")

    click.echo("")
    if failed:
        click.echo(f"{len(failed)} check(s) failed.")
        raise click.exceptions.Exit(1)
    click.echo("All required checks passed.")


def _supports_remote(directory: Path) -> bool:
    # Never execute user-supplied provider code inside the installer.
    init = directory / "__init__.py"
    return init.is_file() and b"class RemoteHermesAdapter" in init.read_bytes()


def _check_connection_path(path: Path, *, removing: bool) -> None:
    if any(p.is_symlink() for p in (path.parent.parent, path.parent, path)):
        raise click.UsageError("Refusing a symlink in the Hermes connection path.")
    if path.parent.exists() and not path.parent.is_dir():
        raise click.UsageError("Expected a directory for the private Hermes connection.")
    if path.exists() and not path.is_file():
        raise click.UsageError("Expected a regular file for the private Hermes connection.")
    if removing and any(child != path for child in path.parent.iterdir()):
        raise click.UsageError("Move unrelated files out of the remote connection directory first.")


def _validate_source_dir(source_dir: Path) -> None:
    missing = missing_plugin_files(source_dir)
    if missing:
        missing_text = ", ".join(missing)
        raise click.UsageError(f"invalid OctopMemory Hermes provider source {source_dir}; missing: {missing_text}")


def _write_octop_memory_path_hint(hermes_source: Path) -> None:
    hermes_python = hermes_venv_python(hermes_source)
    if not hermes_python.exists():
        return
    package_root = Path(octop_memory.__file__).resolve().parents[1]
    site_packages = python_site_packages(hermes_python)
    if site_packages is None or not site_packages.resolve().is_relative_to(hermes_source.resolve() / "venv"):
        click.echo("Skipped Python path hint outside the Hermes virtual environment.")
        return
    pth = site_packages / "octopmemory-octop-memory.pth"
    if pth.is_symlink():
        click.echo("Skipped an existing symlink for the Python path hint.")
        return
    pth.write_text(str(package_root) + "\n", encoding="utf-8")
    click.echo(f"added {package_root} to Hermes Python path ({pth})")


if __name__ == "__main__":
    main()
