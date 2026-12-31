"""Install CodeBuddy CLI recall and capture without taking over other hooks or credentials."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path, PureWindowsPath

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PLUGIN_ROOT))

from octopmemory_harness import installer  # noqa: E402

URL = "http://127.0.0.1:1/mcp/"


def _run(home, *, project=None, token=None, check=True):
    args = ["uninstall"] if token is None else ["install", "--url", URL]
    args += ["--terminals", "codebuddy"]
    if project:
        args += ["--project", str(project)]
    env = {key: value for key, value in os.environ.items() if not key.startswith("OCTOP_")}
    env.update(HOME=str(home), USERPROFILE=str(home), OCTOP_MEMORY_TOKEN=token or "")
    # Disable controlling-tty prompts even when invoked from an interactive shell.
    result = subprocess.run(
        [sys.executable, "-c", "from octopmemory_harness import main; raise SystemExit(main())", *args],
        check=False,
        cwd=PLUGIN_ROOT,
        start_new_session=True,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=20,
    )
    if check:
        assert result.returncode == 0, result.stderr
    if token:
        assert token.encode() not in result.stdout + result.stderr
    return result


@pytest.mark.parametrize("project_scope", [False, True])
def test_codebuddy_preserves_approval_and_other_commands(tmp_path, project_scope):
    home = tmp_path / "user's home"
    project = tmp_path / "project" if project_scope else None
    settings = (project / ".codebuddy/settings.local.json") if project else (home / ".codebuddy/settings.json")
    settings.parent.mkdir(parents=True)
    approval = {"matcher": "Bash", "hooks": [{"type": "command", "command": "approve-tool"}]}
    personal = {"type": "command", "command": "sh /custom/codebuddy/stop-capture.sh"}
    original = {
        "hooks": {
            "PreToolUse": [approval],
            "Stop": [{"hooks": [personal]}],
            "UserPromptSubmit": [{"hooks": [{"type": "command", "command": "custom-prompt"}]}],
        },
        "permissions": {"allow": []},
    }
    settings.write_text(json.dumps(original))
    for token in ("fixture-first", "fixture-rotated"):
        _run(home, project=project, token=token)
    config = json.loads(settings.read_text(encoding="utf-8"))
    handlers = {}
    for event, name in (("UserPromptSubmit", "user-prompt-recall"), ("Stop", "stop-capture")):
        (handler,) = config["hooks"][event].pop()["hooks"]
        handlers[event] = handler
        assert handler["type"] == "command" and handler["timeout"] == 5
        shell, script = shlex.split(handler["command"])
        assert shell == "sh" and script.endswith(f"/codebuddy/{name}.sh")
        wrapper = Path(script)
        directory = wrapper.parent.parent
        assert directory.is_relative_to(home / ".codebuddy")
        assert b"\r" not in wrapper.read_bytes()
        contents = wrapper.read_text(encoding="utf-8")
        assert f"codebuddy/{name}.mjs" in contents
        base_python = Path(getattr(sys, "_base_executable", None) or sys.executable)
        assert f"export OCTOP_PYTHON={shlex.quote(base_python.as_posix())}" in contents
    assert config == original
    manifest = json.loads(installer._host_manifest("codebuddy"))
    assert set(manifest) == {
        *installer._LIB_FILES,
        "codebuddy/stop-capture.mjs",
        "codebuddy/user-prompt-recall.mjs",
        "lib/prompt-recall.mjs",
    }
    assert all((directory / name).is_file() for name in manifest)
    private = directory / "config.json"
    assert json.loads(private.read_text()) == {"url": URL, "token": "fixture-rotated", "tokenHeader": "Authorization"}
    if os.name != "nt":
        assert private.stat().st_mode & 0o077 == 0
    for path in tmp_path.rglob("*"):
        if path.is_file() and path != private:
            assert b"fixture-rotated" not in path.read_bytes()
    if project:
        assert not (home / ".codebuddy/settings.json").exists()
        assert [path for path in project.rglob("*") if path.is_file()] == [settings]
    # Preserve unrelated commands even when users group ours with theirs.
    for event, handler in handlers.items():
        config["hooks"][event][0]["hooks"].append(handler)
    settings.write_text(json.dumps(config))
    for _ in range(2):
        _run(home, project=project)
    assert json.loads(settings.read_text()) == original
    assert not directory.exists()


def test_codebuddy_project_connections_are_independent(tmp_path):
    home = tmp_path / "home"
    projects = [tmp_path / "alpha", tmp_path / "beta"]
    targets = []
    for project in projects:
        project.mkdir()
        _run(home, project=project, token=f"fixture-{project.name}")
        settings = json.loads((project / ".codebuddy/settings.local.json").read_text(encoding="utf-8"))
        assert set(settings["hooks"]) == {"Stop", "UserPromptSubmit"}
        command = settings["hooks"]["Stop"][0]["hooks"][0]["command"]
        targets.append(Path(shlex.split(command)[1]).parent.parent)
    assert targets[0] != targets[1]
    assert all(target.parent == home / ".codebuddy/octop-memory-projects" for target in targets)
    assert json.loads((targets[0] / "config.json").read_text())["token"] == "fixture-alpha"
    _run(home, project=projects[0])
    assert not targets[0].exists()
    assert json.loads((targets[1] / "config.json").read_text())["token"] == "fixture-beta"


@pytest.mark.parametrize("original", ['{"hooks":{"PreToolUse":', '{"hooks":{"UserPromptSubmit":{}}}'])
def test_codebuddy_malformed_settings_do_not_replace_approvals_or_install_a_token(tmp_path, original):
    settings = tmp_path / ".codebuddy/settings.json"
    settings.parent.mkdir()
    settings.write_text(original)
    assert _run(tmp_path, token="fixture-secret", check=False).returncode != 0
    assert settings.read_text() == original
    assert not (settings.parent / "octop-memory").exists()


def test_codebuddy_powershell_uses_git_bash_for_hooks():
    for script in (
        installer.render_setup_ps1(mcp_url=URL, terminals="codebuddy"),
        installer.render_uninstall_ps1(terminals="codebuddy"),
    ):
        assert "7 = 'codebuddy'" in script and "__FILES_CODEBUDDY_LITERAL__" not in script
        assert installer._host_manifest("codebuddy") in script
    scope = {}
    exec(installer._HOOKS_PY, scope)
    root = PureWindowsPath(r"C:\Users\Test User\.codebuddy\octop-memory")
    command = scope["_codebuddy_command"](root, "stop-capture")
    assert shlex.split(command) == ["sh", "C:/Users/Test User/.codebuddy/octop-memory/codebuddy/stop-capture.sh"]


def test_codebuddy_only_removes_owned_session_state(tmp_path):
    result = _run(tmp_path, token="fixture-state")
    assert b"codebuddy/state/" in result.stdout
    state = tmp_path / ".codebuddy/octop-memory/codebuddy/state"
    state.mkdir()
    tracked = ["a" * 64 + ".json", "f00d" * 16 + ".json.940.tmp"]
    personal = ["saved.json", "a" * 63 + ".json", "z" * 64 + ".json", "a" * 64 + ".json.backup.tmp"]
    for name in tracked + personal:
        (state / name).write_text("{}")
    _run(tmp_path)
    assert {path.name for path in state.iterdir()} == set(personal)


def test_powershell_manifests_stay_out_of_environment(tmp_path, monkeypatch):
    # PowerShell passes a JSON payload so individual environment variables need
    # not hold a manifest exceeding the Windows limit of 32,767 characters.
    payload = {
        "OCTOP_TERMINALS": "codebuddy",
        "OCTOP_PROJECT_DIR": "",
        "OCTOP_URL": URL,
        "OCTOP_TOKEN": "fixture-test",
        "OCTOP_SERVER_NAME": "octop-memory",
        "OCTOP_HOOK_WRAPPER": "cmd",
        "OCTOP_FILES_CODEBUDDY": installer._host_manifest("codebuddy"),
        "OCTOP_FILES_CODEX": installer._host_manifest("codex"),
    }
    for host in ("CC", "DSH", "CODEX", "KIRO", "CURSOR"):
        payload[f"OCTOP_{host}_DIR"] = str(tmp_path / host)
    data = tmp_path / "payload.json"
    data.write_text(json.dumps(payload))
    stable = tmp_path / "Python Runtime" / "python.exe"
    for script in (installer._MERGE_PY, installer._UNINSTALL_PY):
        env = {
            "HOME": str(tmp_path),
            "USERPROFILE": str(tmp_path),
            "OCTOP_ENV_FILE": str(data),
            "OCTOP_INSTALLER_PYTHON": str(stable),
        }
        monkeypatch.setattr(os, "environ", env)
        exec(script, {})
        assert not any(key.startswith("OCTOP_FILES_") for key in env)
        wrapper = tmp_path / ".codebuddy/octop-memory/codebuddy/stop-capture.sh"
        if script == installer._MERGE_PY:
            assert f"export OCTOP_PYTHON={shlex.quote(stable.as_posix())}" in wrapper.read_text(encoding="utf-8")
        else:
            assert not wrapper.exists()
