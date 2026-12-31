"""Cross-package contracts for the host catalog and the two installer interfaces."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import venv
from zipfile import ZipFile

import pytest
from click.testing import CliRunner

from octop_memory.adapters.cli import main
from octop_memory.adapters.hosts import host_adapters, plugin_root

TERMINALS = ("claude-code", "kiro", "dsh", "codex", "cursor", "antigravity", "codebuddy")
HOSTS = {*TERMINALS, "wally", "hermes", "openclaw"}
URL = "http://127.0.0.1:1/mcp/"


@pytest.fixture
def runner(tmp_path, monkeypatch):
    for name in tuple(os.environ):
        if name.startswith(("OCTOP_", "CODEX_", "HERMES_")):
            monkeypatch.delenv(name)
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(tmp_path))
    monkeypatch.setenv("OCTOP_MEMORY_CONFIG", str(tmp_path / "test-config.json"))
    return CliRunner()


def test_adapter_inventory_is_offline_and_matches_both_installers(runner, tmp_path):
    result = runner.invoke(main, ["adapters", "--json"])
    assert result.exit_code == 0, result.output
    inventory = {entry["id"]: entry for entry in json.loads(result.output)}
    assert set(inventory) == HOSTS
    assert inventory["antigravity"]["before_turn"] == "PreInvocation"
    assert inventory["antigravity"]["after_turn"] == "Stop"
    assert inventory["hermes"]["extraction"] == "remote-only"
    assert inventory["hermes"]["backends"] == inventory["openclaw"]["backends"] == ["local", "remote"]
    assert inventory["antigravity"]["backends"] == ["remote"]
    assert inventory["wally"]["transport"] == "http-mcp"
    assert inventory["openclaw"]["transport"] == "stdio-bridge"
    assert inventory["codex"]["extraction"] == "configurable"
    assert not list(tmp_path.iterdir())
    for action in ("install", "uninstall", "doctor"):
        help_output = runner.invoke(main, [action, "--help"])
        assert help_output.exit_code == 0
        for host, item in inventory.items():
            assert (f"  {host} " in help_output.output) == (action == "install" or item[action])


def test_codex_install_help_describes_local_background_opt_in(runner):
    result = runner.invoke(main, ["install", "codex", "--help"])
    assert result.exit_code == 0
    for term in ("OCTOP_CODEX_EXTRACTION", "codex-background", "OCTOP_CODEX_BACKGROUND_MODEL", "gpt-6-sol"):
        assert term in result.output
    assert "codex-background" not in runner.invoke(main, ["install", "cursor", "--help"]).output


def test_terminal_declarations_own_the_menu_scripts_and_entry_points():
    catalog = host_adapters()
    terminal_ids = [name for name, item in catalog.items() if item.installer == "terminal"]
    assert set(terminal_ids) == set(TERMINALS)
    root = plugin_root()
    for position, name in enumerate(TERMINALS, 1):
        folder = root / name
        manifest = json.loads((folder / "adapter.json").read_text(encoding="utf-8"))
        assert manifest["menu"] == position
        for action, prefix in (("install", "do"), ("uninstall", "undo")):
            text = (folder / f"{action}.py.inc").read_text(encoding="utf-8")
            assert f"def {prefix}_{name.replace('-', '_')}(" in text
            compile(text, name, "exec")
        for script in manifest.get("scripts", ()):
            assert (root / "harness" / "octopmemory_harness" / "hook_scripts" / script).is_file()


@pytest.mark.parametrize("name", TERMINALS)
def test_only_selected_terminal_is_forwarded_with_no_token_in_child_argv(runner, monkeypatch, name):
    commands = []

    def run(command, *, env, check):
        commands.append((command, env.get("OCTOP_MEMORY_TOKEN")))
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", run)
    result = runner.invoke(
        main, ["install", name, "--url", URL, "--token", "fixture-private", "--project", "two words"]
    )
    assert result.exit_code == 0, result.output
    assert "fixture-private" not in result.output
    assert runner.invoke(main, ["uninstall", name, "--project", "two words"]).exit_code == 0
    (setup, token), (remove, _) = commands
    assert token == "fixture-private" and "fixture-private" not in setup
    assert setup[4:] == ["install", "--terminals", name, "--project", "two words", "--url", URL]
    assert remove[4:] == ["uninstall", "--terminals", name, "--project", "two words"]


def test_install_cleanup_and_legacy_upgrade_share_project_ownership(runner, tmp_path, monkeypatch):
    project = tmp_path / "project with spaces"
    settings = project / ".codebuddy" / "settings.local.json"
    settings.parent.mkdir(parents=True)
    original = {"permissions": {"deny": ["test"]}, "hooks": {"Stop": [{"hooks": [{"command": "user-script"}]}]}}
    settings.write_text(json.dumps(original))
    env = os.environ.copy()
    env.update(PYTHONPATH=str(plugin_root() / "harness"), OCTOP_MEMORY_TOKEN="fixture-old")
    legacy = [sys.executable, "-P", "-m", "octopmemory_harness"]
    target = ["--terminals", "codebuddy", "--project", str(project)]
    subprocess.run([*legacy, "install", *target, "--url", URL], env=env, check=True, capture_output=True)
    monkeypatch.setenv("OCTOP_MEMORY_TOKEN", "fixture-rotated")
    for _ in range(2):
        result = runner.invoke(main, ["install", "codebuddy", "--project", str(project), "--url", URL])
        assert result.exit_code == 0, result.output
    data = settings.read_text()
    assert "fixture-" not in data
    hooks = json.loads(data)["hooks"]
    assert len(hooks["UserPromptSubmit"]) == 1 and len(hooks["Stop"]) == 2
    [private] = (tmp_path / ".codebuddy" / "octop-memory-projects").glob("*/config.json")
    assert json.loads(private.read_text())["token"] == "fixture-rotated"
    subprocess.run([*legacy, "uninstall", *target], env=env, check=True, capture_output=True)
    assert json.loads(settings.read_text()) == original and not private.exists()


def test_legacy_openclaw_setup_has_an_equivalent_alias(runner, tmp_path):
    args = ["--openclaw-config", str(tmp_path / "openclaw.json"), "--dry-run"]
    old = runner.invoke(main, ["openclaw", "setup", *args])
    new = runner.invoke(main, ["install", "openclaw", *args])
    assert old.exit_code == new.exit_code == 0
    assert old.output == new.output and "octopmemory" in new.output


def test_hermes_native_install_preserves_config_and_protects_provider(runner, tmp_path):
    home = tmp_path / "hermes"
    home.mkdir()
    config = home / "config.yaml"
    config.write_text("test_marker: preserve\n")
    args = ["install", "hermes", "--hermes-home", str(home), "--no-write-pth"]
    result = runner.invoke(main, args)
    assert result.exit_code == 0, result.output
    provider = home / "hermes-agent/plugins/memory/octopmemory"
    assert (provider / "plugin.yaml").is_file()
    assert (provider / "__init__.py").read_bytes() == (plugin_root() / "hermes/octopmemory/__init__.py").read_bytes()
    assert "test_marker: preserve" in config.read_text() and "provider: octopmemory" in config.read_text()
    assert runner.invoke(main, args).exit_code != 0
    assert runner.invoke(main, ["doctor", "hermes", "--help"]).exit_code == 0


def test_wally_zip_matches_direct_install_and_respects_existing_files(runner, tmp_path):
    folder = tmp_path / "extensions/octop-memory-capture"
    archive = tmp_path / "wally.zip"
    base = ["install", "wally"]
    direct = [*base, "--data-dir", str(tmp_path)]
    bundle = [*base, "--zip", str(archive)]
    for args in (base, [*direct, *bundle[2:]]):
        assert runner.invoke(main, args).exit_code == 2
    for args in (bundle, direct, bundle, direct):
        assert runner.invoke(main, args).exit_code == 0
    with ZipFile(archive) as package:
        assert set(package.namelist()) == {"backend.py", "wally-extension.yaml"}
        for name in package.namelist():
            if os.name == "posix":
                assert (folder / name).stat().st_mode & 0o777 == 0o644
            assert package.read(name) == (folder / name).read_bytes() == (plugin_root() / "wally" / name).read_bytes()
    (folder / "backend.py").write_text("custom")
    (folder / "unrelated").write_text("preserve")
    assert runner.invoke(main, direct).exit_code != 0
    assert (folder / "backend.py").read_text() == "custom"
    assert runner.invoke(main, [*direct, "--force"]).exit_code == 0
    assert (folder / "unrelated").read_text() == "preserve"


def test_unknown_adapters_do_not_run_installers(runner, tmp_path):
    for args in (["install", "../../bad"], ["uninstall", "wally"], ["install", "codex", "--wrong"]):
        assert runner.invoke(main, args).exit_code == 2
    assert not list(tmp_path.iterdir())


@pytest.mark.skipif(os.name != "posix", reason="Hermes venv uses bin/python on POSIX")
def test_hermes_probe_uses_the_hosts_interpreter_and_ignores_parent_pythonpath(runner, tmp_path):
    home = tmp_path / "hermes"
    runtime = home / "hermes-agent" / "venv"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(runtime)
    opts = ["hermes", "--hermes-home", str(home)]
    # The installer subprocess has the CLI package on PYTHONPATH. That must
    # not make an unconfigured Hermes virtualenv appear to be working.
    assert runner.invoke(main, ["install", *opts, "--no-write-pth"]).exit_code == 0
    assert runner.invoke(main, ["doctor", *opts]).exit_code == 1
    assert runner.invoke(main, ["install", *opts, "--force"]).exit_code == 0
    [hint] = runtime.rglob("octopmemory-octop-memory.pth")
    assert hint.resolve().is_relative_to(runtime)
    assert runner.invoke(main, ["doctor", *opts]).exit_code == 0
