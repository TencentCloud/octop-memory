"""Protect the standalone installer contract shared by all terminal adapters."""

from __future__ import annotations

import ast
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from octopmemory_harness import installer

URL = "https://memory.example.test/mcp/"
LEGACY_SLOTS = ("claude-code", "kiro", "dsh", "codex", "cursor", "antigravity", "codebuddy")


@pytest.mark.parametrize("remove", [False, True])
def test_shells_embed_the_same_adapter_program_and_keep_menu_positions(remove):
    if remove:
        sh = installer.render_uninstall_script()
        ps = installer.render_uninstall_ps1()
        program = installer._UNINSTALL_PY
    else:
        sh = installer.render_setup_script(mcp_url=URL)
        ps = installer.render_setup_ps1(mcp_url=URL)
        program = installer._MERGE_PY
    assert installer.TERMINALS[: len(LEGACY_SLOTS)] == LEGACY_SLOTS
    assert program in sh and program in ps
    for number, host in enumerate(installer.TERMINALS, 1):
        assert f"{number} = '{host}'" in ps
        assert f"{number}) {installer.LABELS[host]}" in sh
    for host in installer.HOST_FILES:
        payload = installer._host_manifest(host)
        assert payload in sh and payload in ps
    # Fragments coexist in one script. A new adapter must not override an existing helper.
    methods = [node.name for node in ast.parse(program).body if isinstance(node, ast.FunctionDef)]
    assert len(set(methods)) == len(methods)
    if os.name == "posix":
        subprocess.run(["sh", "-n"], input=sh, text=True, check=True)


@pytest.fixture
def run(tmp_path, monkeypatch):
    # Only pass the chosen adapter's files to the embedded payload. No live
    # operating-system environment or network requests are needed.
    def execute(host, *, remove=False, project=None):
        env = {
            "HOME": str(tmp_path),
            "USERPROFILE": str(tmp_path),
            "OCTOP_URL": URL,
            "OCTOP_TOKEN": "temporary-fixture-token",
            "OCTOP_SERVER_NAME": "octop-memory",
            "OCTOP_TERMINALS": host,
            "OCTOP_PROJECT_DIR": str(project or ""),
            "OCTOP_HOOK_WRAPPER": "sh",
        }
        for name in host.split(","):
            if name in installer._DIRECTORY_KEYS:
                env[installer._DIRECTORY_KEYS[name]] = installer.HOOKS_DIRS[name]
            if name in installer.HOST_FILES:
                env["OCTOP_FILES_" + name.upper().replace("-", "_")] = installer._host_manifest(name)
        monkeypatch.setattr(os, "environ", env)
        scope = {}
        exec(installer._UNINSTALL_PY if remove else installer._MERGE_PY, scope)
        assert tuple(scope["ADAPTERS"]) == installer.TERMINALS
        return scope

    return execute


@pytest.mark.parametrize("host", ("claude-code", "cursor", "kiro"))
@pytest.mark.parametrize("project_scope", [True, False])
def test_reinstall_and_remove_keep_the_original_locations_and_other_hooks(tmp_path, run, host, project_scope):
    project = tmp_path / "my project" if project_scope else None
    scope = project or tmp_path
    locations = {
        "claude-code": ".claude/settings.local.json" if project else ".claude/settings.json",
        "cursor": ".cursor/hooks.json",
        "kiro": ".kiro/hooks/memory-save-on-stop.json",
    }
    original = {"hooks": {"OtherEvent": [{"command": "personal"}]}}
    settings = scope / locations[host]
    settings.parent.mkdir(parents=True)
    personal = settings.with_name("personal.json") if host == "kiro" else settings
    personal.write_text(json.dumps(original), encoding="utf-8")

    first = run(host, project=project)
    registered = settings.read_bytes()
    run(host, project=project)
    assert registered == settings.read_bytes()
    target = first["_hooks_target"](host)
    root = tmp_path / installer.HOOKS_DIRS[host].removeprefix("~/")
    if project:
        assert target.parent == root.parent / "octop-memory-projects"
        assert b"temporary-fixture-token" not in registered
    else:
        assert target == root
    assert (target / host / "stop-capture.sh").is_file()
    assert json.loads((target / "config.json").read_text())["token"] == "temporary-fixture-token"
    run(host, project=project, remove=True)
    assert not (target / "config.json").exists()
    assert json.loads(personal.read_text())["hooks"] == original["hooks"]


def test_native_dsh_registration_and_removal_without_network(tmp_path, monkeypatch, run, capsys):
    profile = tmp_path / ".dsh/profiles/default"
    profile.mkdir(parents=True)
    manifest = profile / "package.json"
    manifest.write_text('{"dsh":{"profile":{"bundles":["personal"]}}}')

    def npm(command, **kwargs):
        assert command[0] == "fixture-npm" and command[1] == "install"
        target = Path(command[command.index("--prefix") + 1]) / "node_modules/dsh-octop-memory"
        target.mkdir(parents=True)
        (target / "package.json").write_text("{}")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(shutil, "which", lambda name: "fixture-npm" if name == "npm" else None)
    monkeypatch.setattr(subprocess, "run", npm)
    for _ in range(2):
        run("dsh")
    assert "temporary-fixture-token" not in capsys.readouterr().out
    assert json.loads(manifest.read_text())["dsh"]["profile"]["bundles"] == ["personal", "dsh-octop-memory"]
    patch = profile / "cordis.patch.yml"
    assert patch.read_text().count("temporary-fixture-token") == 1
    run("dsh", remove=True)
    assert json.loads(manifest.read_text())["dsh"]["profile"]["bundles"] == ["personal"]
    assert not patch.exists()


def test_legacy_removal_accepts_multiple_adapter_names(run, tmp_path):
    for host in ("cursor", "kiro"):
        run(host)
    run("cursor,kiro", remove=True)
    for host in ("cursor", "kiro"):
        directory = tmp_path / installer.HOOKS_DIRS[host].removeprefix("~/")
        assert not (directory / "config.json").exists()
