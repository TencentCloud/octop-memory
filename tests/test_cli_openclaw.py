"""Tests for ``octop-memory openclaw`` setup / doctor / uninstall."""

from __future__ import annotations

import json
from pathlib import Path

from click.testing import CliRunner

from octop_memory.adapters.cli import openclaw_cmd
from octop_memory.adapters.cli.openclaw_cmd import openclaw_group

# ---------------------------------------------------------------------------
# setup
# ---------------------------------------------------------------------------


class TestSetup:
    def test_creates_config_when_missing(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setattr(openclaw_cmd, "DEFAULT_OPENCLAW_HOME", tmp_path / ".openclaw")
        cfg_path = tmp_path / "openclaw.json"
        runner = CliRunner()
        result = runner.invoke(
            openclaw_group,
            ["setup", "--openclaw-config", str(cfg_path), "--namespace", "openclaw__test"],
        )
        assert result.exit_code == 0, result.output
        assert cfg_path.exists()
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert cfg["plugins"]["slots"]["memory"] == "octopmemory"
        entry = cfg["plugins"]["entries"]["octopmemory"]
        assert entry["enabled"] is True
        assert entry["hooks"]["allowConversationAccess"] is True
        assert entry["config"]["namespace"] == "openclaw__test"
        # db_path is always explicit, under the openclaw home (sandbox-visible).
        assert entry["config"]["db_path"] == str(cfg_path.parent / "octopmemory" / "openclaw__test" / "memory.sqlite")
        assert entry["config"]["mode"] == "self-hosted"
        assert entry["config"]["capture"]["host_files_watcher"] is True
        assert entry["config"]["host_files_root"] == str((tmp_path / ".openclaw" / "workspace").resolve())
        assert entry["config"]["host_files_allow"] == ["topics/*.md", "projects/*.md"]

    def test_bridge_defaults_to_running_environment(self, tmp_path: Path) -> None:
        """Without --bridge-python, setup must point the bridge at the env
        running this command (console script preferred), never bare python3."""
        import sys

        cfg_path = tmp_path / "openclaw.json"
        runner = CliRunner()
        result = runner.invoke(openclaw_group, ["setup", "--openclaw-config", str(cfg_path)])
        assert result.exit_code == 0, result.output
        bridge = json.loads(cfg_path.read_text(encoding="utf-8"))["plugins"]["entries"]["octopmemory"]["config"][
            "bridge"
        ]
        script = Path(sys.executable).with_name("octopmemory-bridge")
        if script.exists():
            assert bridge["command"] == str(script)
            assert "python" not in bridge
        else:
            assert bridge["python"] == sys.executable

    def test_bridge_python_flag_overrides_autodetect(self, tmp_path: Path) -> None:
        cfg_path = tmp_path / "openclaw.json"
        runner = CliRunner()
        result = runner.invoke(
            openclaw_group,
            ["setup", "--openclaw-config", str(cfg_path), "--bridge-python", "/opt/py/bin/python"],
        )
        assert result.exit_code == 0, result.output
        bridge = json.loads(cfg_path.read_text(encoding="utf-8"))["plugins"]["entries"]["octopmemory"]["config"][
            "bridge"
        ]
        assert bridge == {"python": "/opt/py/bin/python", "log_level": "info"}

    def test_dry_run_does_not_write(self, tmp_path: Path) -> None:
        cfg_path = tmp_path / "openclaw.json"
        runner = CliRunner()
        result = runner.invoke(
            openclaw_group,
            ["setup", "--openclaw-config", str(cfg_path), "--dry-run"],
        )
        assert result.exit_code == 0
        assert not cfg_path.exists()
        # Stdout has the would-be JSON.
        assert '"octopmemory"' in result.output

    def test_preserves_existing_keys(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setattr(openclaw_cmd, "DEFAULT_OPENCLAW_HOME", tmp_path / ".openclaw")
        cfg_path = tmp_path / "openclaw.json"
        cfg_path.write_text(
            json.dumps(
                {
                    "agents": {"defaults": {"compaction": {"reserveTokensFloor": 8192}}},
                    "plugins": {"slots": {"contextEngine": "legacy"}},
                }
            ),
            encoding="utf-8",
        )
        runner = CliRunner()
        result = runner.invoke(
            openclaw_group,
            ["setup", "--openclaw-config", str(cfg_path)],
        )
        assert result.exit_code == 0
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        # Existing keys preserved.
        assert cfg["agents"]["defaults"]["compaction"]["reserveTokensFloor"] == 8192
        assert cfg["plugins"]["slots"]["contextEngine"] == "legacy"
        # New key added.
        assert cfg["plugins"]["slots"]["memory"] == "octopmemory"
        # Namespace is always written explicitly (aligned with setup.ts).
        assert cfg["plugins"]["entries"]["octopmemory"]["config"]["namespace"] == "openclaw__default"
        assert cfg["plugins"]["entries"]["octopmemory"]["config"]["capture"]["host_files_watcher"] is True
        assert cfg["plugins"]["entries"]["octopmemory"]["config"]["host_files_root"] == str(
            (tmp_path / ".openclaw" / "workspace").resolve()
        )

    def test_workspace_enables_host_files_watcher(self, tmp_path: Path) -> None:
        cfg_path = tmp_path / "openclaw.json"
        ws = tmp_path / "ws"
        ws.mkdir()
        runner = CliRunner()
        result = runner.invoke(
            openclaw_group,
            ["setup", "--openclaw-config", str(cfg_path), "--workspace", str(ws)],
        )
        assert result.exit_code == 0
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        plugin_cfg = cfg["plugins"]["entries"]["octopmemory"]["config"]
        assert plugin_cfg["capture"]["host_files_watcher"] is True
        assert plugin_cfg["host_files_root"] == str(ws.resolve())

    def test_no_host_files_watcher_flag(self, tmp_path: Path) -> None:
        cfg_path = tmp_path / "openclaw.json"
        runner = CliRunner()
        result = runner.invoke(
            openclaw_group,
            ["setup", "--openclaw-config", str(cfg_path), "--no-host-files-watcher"],
        )
        assert result.exit_code == 0, result.output
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        plugin_cfg = cfg["plugins"]["entries"]["octopmemory"]["config"]
        assert plugin_cfg["capture"]["host_files_watcher"] is False
        assert "host_files_root" not in plugin_cfg

    def test_openclaw_profile_changes_default_workspace(self, tmp_path: Path, monkeypatch) -> None:
        monkeypatch.setattr(openclaw_cmd, "DEFAULT_OPENCLAW_HOME", tmp_path / ".openclaw")
        monkeypatch.setenv("OPENCLAW_PROFILE", "work")
        cfg_path = tmp_path / "openclaw.json"
        runner = CliRunner()
        result = runner.invoke(openclaw_group, ["setup", "--openclaw-config", str(cfg_path)])
        assert result.exit_code == 0, result.output
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        plugin_cfg = cfg["plugins"]["entries"]["octopmemory"]["config"]
        assert plugin_cfg["host_files_root"] == str((tmp_path / ".openclaw" / "workspace-work").resolve())

    def test_host_files_allow_accepts_repeated_and_csv_values(self, tmp_path: Path) -> None:
        cfg_path = tmp_path / "openclaw.json"
        runner = CliRunner()
        result = runner.invoke(
            openclaw_group,
            [
                "setup",
                "--openclaw-config",
                str(cfg_path),
                "--host-files-allow",
                "areas/*.md,runbooks/*.md",
                "--host-files-allow",
                "topics/deep/*.md",
            ],
        )
        assert result.exit_code == 0, result.output
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        plugin_cfg = cfg["plugins"]["entries"]["octopmemory"]["config"]
        assert plugin_cfg["host_files_allow"] == ["areas/*.md", "runbooks/*.md", "topics/deep/*.md"]

    def test_no_agent_end_hook_flag(self, tmp_path: Path) -> None:
        cfg_path = tmp_path / "openclaw.json"
        runner = CliRunner()
        result = runner.invoke(
            openclaw_group,
            ["setup", "--openclaw-config", str(cfg_path), "--no-agent-end-hook"],
        )
        assert result.exit_code == 0
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert cfg["plugins"]["entries"]["octopmemory"]["config"]["capture"]["agent_end_hook"] is False

    def test_setup_writes_recall_mode(self, tmp_path: Path) -> None:
        cfg_path = tmp_path / "openclaw.json"
        runner = CliRunner()
        result = runner.invoke(
            openclaw_group,
            ["setup", "--openclaw-config", str(cfg_path), "--recall-mode", "off"],
        )
        assert result.exit_code == 0, result.output
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        plugin_cfg = cfg["plugins"]["entries"]["octopmemory"]["config"]
        assert plugin_cfg["profile"] == "balanced"
        assert plugin_cfg["recall"]["mode"] == "off"

    def test_setup_profile_privacy_defaults(self, tmp_path: Path) -> None:
        cfg_path = tmp_path / "openclaw.json"
        runner = CliRunner()
        result = runner.invoke(
            openclaw_group,
            ["setup", "--openclaw-config", str(cfg_path), "--profile", "privacy"],
        )
        assert result.exit_code == 0, result.output
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        plugin_cfg = cfg["plugins"]["entries"]["octopmemory"]["config"]
        assert plugin_cfg["profile"] == "privacy"
        assert plugin_cfg["recall"]["raw_policy"] == "never"
        assert plugin_cfg["capture"]["host_files_watcher"] is False
        assert plugin_cfg["capture"]["include_roles"] == ["user"]
        assert plugin_cfg["privacy"]["store_raw_content"] is False

    def test_setup_explicit_workspace_overrides_profile(self, tmp_path: Path) -> None:
        cfg_path = tmp_path / "openclaw.json"
        ws = tmp_path / "ws"
        ws.mkdir()
        runner = CliRunner()
        result = runner.invoke(
            openclaw_group,
            ["setup", "--openclaw-config", str(cfg_path), "--profile", "privacy", "--workspace", str(ws)],
        )
        assert result.exit_code == 0, result.output
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        plugin_cfg = cfg["plugins"]["entries"]["octopmemory"]["config"]
        assert plugin_cfg["capture"]["host_files_watcher"] is True
        assert plugin_cfg["host_files_root"] == str(ws.resolve())

    def test_setup_rejects_invalid_profile(self, tmp_path: Path) -> None:
        cfg_path = tmp_path / "openclaw.json"
        runner = CliRunner()
        result = runner.invoke(
            openclaw_group,
            ["setup", "--openclaw-config", str(cfg_path), "--profile", "bad"],
        )
        assert result.exit_code != 0
        assert "Invalid value" in result.output

    def test_setup_rejects_invalid_recall_mode(self, tmp_path: Path) -> None:
        cfg_path = tmp_path / "openclaw.json"
        runner = CliRunner()
        result = runner.invoke(
            openclaw_group,
            ["setup", "--openclaw-config", str(cfg_path), "--recall-mode", "bad"],
        )
        assert result.exit_code != 0
        assert "Invalid value" in result.output

    def test_invalid_json_existing_config_aborts(self, tmp_path: Path) -> None:
        cfg_path = tmp_path / "openclaw.json"
        cfg_path.write_text("not json{", encoding="utf-8")
        runner = CliRunner()
        result = runner.invoke(
            openclaw_group,
            ["setup", "--openclaw-config", str(cfg_path)],
        )
        # Click UsageError → exit code 2.
        assert result.exit_code != 0
        assert "not valid JSON" in result.output


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------


class TestDoctor:
    def test_fails_when_openclaw_config_missing(self, tmp_path: Path) -> None:
        runner = CliRunner()
        result = runner.invoke(
            openclaw_group,
            [
                "doctor",
                "--openclaw-config",
                str(tmp_path / "missing.json"),
                "--extensions-dir",
                str(tmp_path / "extensions"),
            ],
        )
        assert result.exit_code == 1
        assert "openclaw config not found" in result.output

    def test_passes_when_set_up_correctly(self, tmp_path: Path) -> None:
        cfg_path = tmp_path / "openclaw.json"
        ext_dir = tmp_path / "extensions"
        plugin_dir = ext_dir / "octopmemory"
        (plugin_dir / "dist").mkdir(parents=True)
        (plugin_dir / "dist" / "index.js").write_text("// built", encoding="utf-8")
        (plugin_dir / "openclaw.plugin.json").write_text(
            json.dumps({"id": "octopmemory", "kind": "memory"}),
            encoding="utf-8",
        )
        cfg_path.write_text(
            json.dumps(
                {
                    "plugins": {
                        "slots": {"memory": "octopmemory"},
                        "entries": {
                            "octopmemory": {
                                "enabled": True,
                                "hooks": {"allowConversationAccess": True},
                            }
                        },
                    }
                }
            ),
            encoding="utf-8",
        )

        runner = CliRunner()
        result = runner.invoke(
            openclaw_group,
            ["doctor", "--openclaw-config", str(cfg_path), "--extensions-dir", str(ext_dir)],
        )
        assert result.exit_code == 0, result.output
        assert "All required checks passed" in result.output

    def test_fails_when_conversation_access_missing(self, tmp_path: Path) -> None:
        cfg_path = tmp_path / "openclaw.json"
        ext_dir = tmp_path / "extensions"
        plugin_dir = ext_dir / "octopmemory"
        (plugin_dir / "dist").mkdir(parents=True)
        (plugin_dir / "dist" / "index.js").write_text("// built", encoding="utf-8")
        (plugin_dir / "openclaw.plugin.json").write_text(
            json.dumps({"id": "octopmemory", "kind": "memory"}),
            encoding="utf-8",
        )
        cfg_path.write_text(
            json.dumps(
                {
                    "plugins": {
                        "slots": {"memory": "octopmemory"},
                        "entries": {"octopmemory": {"enabled": True}},
                    }
                }
            ),
            encoding="utf-8",
        )
        runner = CliRunner()
        result = runner.invoke(
            openclaw_group,
            ["doctor", "--openclaw-config", str(cfg_path), "--extensions-dir", str(ext_dir)],
        )
        assert result.exit_code == 1
        assert "allowConversationAccess" in result.output

    def test_finds_plugin_installed_via_plugin_manager(self, tmp_path: Path) -> None:
        # `openclaw plugins install` puts the package under
        # ~/.openclaw/npm/projects/<hash>/node_modules/@octop-memory/openclaw
        # rather than the extensions dir; doctor must accept that layout.
        openclaw_home = tmp_path / ".openclaw"
        cfg_path = openclaw_home / "openclaw.json"
        plugin_dir = openclaw_home / "npm" / "projects" / "abc123" / "node_modules" / "@octop-memory" / "openclaw"
        (plugin_dir / "dist").mkdir(parents=True)
        (plugin_dir / "dist" / "index.js").write_text("// built", encoding="utf-8")
        (plugin_dir / "openclaw.plugin.json").write_text(
            json.dumps({"id": "octopmemory", "kind": "memory"}),
            encoding="utf-8",
        )
        cfg_path.write_text(
            json.dumps(
                {
                    "plugins": {
                        "slots": {"memory": "octopmemory"},
                        "entries": {
                            "octopmemory": {
                                "enabled": True,
                                "hooks": {"allowConversationAccess": True},
                            }
                        },
                    }
                }
            ),
            encoding="utf-8",
        )
        runner = CliRunner()
        result = runner.invoke(
            openclaw_group,
            [
                "doctor",
                "--openclaw-config",
                str(cfg_path),
                "--extensions-dir",
                str(openclaw_home / "extensions"),
            ],
        )
        assert result.exit_code == 0, result.output
        assert "All required checks passed" in result.output

    def test_fails_on_disabled_entry(self, tmp_path: Path) -> None:
        cfg_path = tmp_path / "openclaw.json"
        ext_dir = tmp_path / "extensions"
        plugin_dir = ext_dir / "octopmemory"
        plugin_dir.mkdir(parents=True)
        (plugin_dir / "openclaw.plugin.json").write_text(
            json.dumps({"id": "octopmemory", "kind": "memory"}),
            encoding="utf-8",
        )
        cfg_path.write_text(
            json.dumps(
                {
                    "plugins": {
                        "slots": {"memory": "octopmemory"},
                        "entries": {"octopmemory": {"enabled": False}},
                    }
                }
            ),
            encoding="utf-8",
        )
        runner = CliRunner()
        result = runner.invoke(
            openclaw_group,
            ["doctor", "--openclaw-config", str(cfg_path), "--extensions-dir", str(ext_dir)],
        )
        assert result.exit_code == 1
        assert "enabled = false" in result.output


# ---------------------------------------------------------------------------
# uninstall
# ---------------------------------------------------------------------------


class TestUninstall:
    def test_removes_slot_binding(self, tmp_path: Path) -> None:
        cfg_path = tmp_path / "openclaw.json"
        cfg_path.write_text(
            json.dumps({"plugins": {"slots": {"memory": "octopmemory"}}}),
            encoding="utf-8",
        )
        runner = CliRunner()
        # `--yes` short-circuits the click confirmation prompt.
        result = runner.invoke(
            openclaw_group,
            ["uninstall", "--openclaw-config", str(cfg_path), "--yes"],
        )
        assert result.exit_code == 0
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert "memory" not in cfg.get("plugins", {}).get("slots", {})

    def test_noop_when_already_unset(self, tmp_path: Path) -> None:
        cfg_path = tmp_path / "openclaw.json"
        cfg_path.write_text(json.dumps({"plugins": {"slots": {}}}), encoding="utf-8")
        runner = CliRunner()
        result = runner.invoke(
            openclaw_group,
            ["uninstall", "--openclaw-config", str(cfg_path), "--yes"],
        )
        assert result.exit_code == 0
        assert "no-op" in result.output


# ---------------------------------------------------------------------------
# print-config
# ---------------------------------------------------------------------------


class TestPrintConfig:
    def test_emits_valid_json(self) -> None:
        runner = CliRunner()
        result = runner.invoke(openclaw_group, ["print-config", "--namespace", "myns"])
        assert result.exit_code == 0
        data = json.loads(result.output)
        assert data["plugins"]["slots"]["memory"] == "octopmemory"
        cfg = data["plugins"]["entries"]["octopmemory"]["config"]
        assert cfg["profile"] == "balanced"
        assert cfg["namespace"] == "myns"
        assert cfg["recall"]["mode"] == "tool_hint"

    def test_print_config_profile_archive(self) -> None:
        runner = CliRunner()
        result = runner.invoke(openclaw_group, ["print-config", "--profile", "archive"])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        cfg = data["plugins"]["entries"]["octopmemory"]["config"]
        assert cfg["profile"] == "archive"
        assert cfg["recall"]["raw_policy"] == "always"
        assert cfg["capture"]["include_tool_results"] is True
        assert cfg["compaction"]["soft_threshold_tokens"] == 3000


# HTTP MCP is opt-in. Tests only use temporary OpenClaw homes and fake tokens.
_REMOTE_URL = "https://memory.example.com/mcp/"
_REMOTE_TOKEN = "omcp_example_fixture"
_REMOTE_ARGS = ["--url", _REMOTE_URL]


def _setup(path: Path, *flags: str, token: str = _REMOTE_TOKEN):
    from octop_memory.adapters.cli.host_cmd import install_cmd

    return CliRunner().invoke(
        install_cmd,
        ["openclaw", "--openclaw-config", str(path), *flags],
        env={"OCTOP_MEMORY_TOKEN": token},
    )


def _plugin_cfg(path: Path) -> dict:
    return json.loads(path.read_text())["plugins"]["entries"]["octopmemory"]["config"]


def _remove(path: Path) -> None:
    result = CliRunner().invoke(openclaw_group, ["uninstall", "--openclaw-config", str(path), "--yes"])
    assert result.exit_code == 0, result.output
    assert _REMOTE_TOKEN not in result.output


class TestOpenClawRemote:
    def test_remote_defaults_and_dry_run(self, tmp_path: Path) -> None:
        import os

        path = tmp_path / "openclaw.json"
        preview = _setup(path, *_REMOTE_ARGS, "--dry-run")
        assert preview.exit_code == 0, preview.output
        assert not list(tmp_path.iterdir())
        result = _setup(path, *_REMOTE_ARGS)
        assert result.exit_code == 0, result.output
        assert _REMOTE_TOKEN not in result.output + preview.output + path.read_text()
        assert _REMOTE_URL not in result.output + preview.output + path.read_text()
        cfg = _plugin_cfg(path)
        assert cfg == json.loads(preview.output)["plugins"]["entries"]["octopmemory"]["config"]
        assert cfg["backend"] == "remote"
        assert "db_path" not in cfg and "host_files_root" not in cfg and "llm" not in cfg
        assert cfg["recall"]["mode"] == "hybrid"
        assert cfg["capture"]["host_files_watcher"] is False
        assert cfg["capture"]["agent_end_hook"] is True
        assert cfg["capture"]["extract_on_agent_end"] is True
        assert cfg["capture"]["min_message_chars"] == 0
        conn = Path(cfg["remote_config"])
        assert conn == tmp_path.resolve() / "octopmemory/remote.json"
        assert json.loads(conn.read_text()) == {"url": _REMOTE_URL, "token": _REMOTE_TOKEN}
        if os.name == "posix":
            assert conn.stat().st_mode & 0o077 == 0
        for f in conn.parent.iterdir():
            if f != conn:
                assert _REMOTE_TOKEN not in f.read_text()

    def test_rotation_and_local_restore(self, tmp_path: Path) -> None:
        path = tmp_path / "openclaw.json"
        db = tmp_path / "custom.sqlite"
        db.write_bytes(b"existing store remains untouched")
        assert _setup(path, "--db-path", str(db), "--namespace", "my_agent", "--recall-mode", "off").exit_code == 0
        original = json.loads(path.read_text())
        entry = original["plugins"]["entries"]["octopmemory"]
        entry["hooks"]["allowPromptModification"] = False
        entry["config"]["llm"] = {"api_key": "llm_secret_fixture"}
        entry["config"]["privacy"]["redact_patterns"] = ["example"]
        original["other"] = {"secret": "unrelated_secret_fixture"}
        path.write_text(json.dumps(original))
        preview = _setup(path, *_REMOTE_ARGS, "--dry-run")
        assert preview.exit_code == 0
        assert "secret_fixture" not in preview.output
        assert _setup(path, *_REMOTE_ARGS, "--no-extract", "--no-agent-end-hook").exit_code == 0
        conn = Path(_plugin_cfg(path)["remote_config"])
        assert _setup(path, *_REMOTE_ARGS, token="rotated").exit_code == 0
        assert json.loads(conn.read_text())["token"] == "rotated"
        assert _setup(path, token="").exit_code == 0
        cfg = _plugin_cfg(path)
        assert cfg["backend"] == "remote" and "db_path" not in cfg
        assert cfg["namespace"] == "my_agent" and cfg["recall"]["mode"] == "off"
        assert cfg["capture"]["extract_on_agent_end"] is False and cfg["capture"]["agent_end_hook"] is False
        assert cfg["privacy"]["redact_patterns"] == ["example"]
        assert "secret_fixture" not in "".join(p.read_text() for p in conn.parent.iterdir())
        assert _setup(path, "--local").exit_code == 0
        assert json.loads(path.read_text()) == original
        assert db.read_bytes() == b"existing store remains untouched" and not conn.exists()

    def test_remote_setup_rejects_invalid_inputs_without_writing(self, tmp_path: Path) -> None:
        path = tmp_path / "openclaw.json"
        for flags in (
            ["--url", "http://memory.example.com/mcp/"],
            ["--url", "https://user:secret_fixture@memory.example.com/mcp/"],
            [*_REMOTE_ARGS, "--local"],
            [*_REMOTE_ARGS, "--db-path", str(tmp_path / "memory.db")],
            [*_REMOTE_ARGS, "--workspace", str(tmp_path / "workspace")],
            [*_REMOTE_ARGS, "--host-files-allow", "notes/*.md"],
        ):
            result = _setup(path, *flags)
            assert result.exit_code != 0
            assert "secret_fixture" not in result.output and _REMOTE_TOKEN not in result.output
        assert _setup(path, *_REMOTE_ARGS, token="").exit_code != 0
        assert not list(tmp_path.iterdir())

    def test_does_not_overwrite_unmanaged_credentials(self, tmp_path: Path) -> None:
        path = tmp_path / "openclaw.json"
        conn = tmp_path / "octopmemory/remote.json"
        conn.parent.mkdir()
        conn.write_text("do not replace")
        assert _setup(path, *_REMOTE_ARGS).exit_code != 0
        assert conn.read_text() == "do not replace" and not path.exists()
        conn.unlink()
        target = tmp_path / "other.json"
        target.write_text("protected")
        conn.symlink_to(target)
        assert _setup(path, *_REMOTE_ARGS).exit_code != 0
        assert target.read_text() == "protected" and not path.exists()

    def test_remote_uninstall_disables_hooks_and_keeps_local_restore(self, tmp_path: Path) -> None:
        path = tmp_path / "openclaw.json"
        assert _setup(path, "--namespace", "restored").exit_code == 0
        assert _setup(path, *_REMOTE_ARGS, "--namespace", "other").exit_code == 0
        conn = Path(_plugin_cfg(path)["remote_config"])
        _remove(path)
        assert not conn.exists()
        cfg = json.loads(path.read_text())
        assert "memory" not in cfg["plugins"]["slots"]
        assert cfg["plugins"]["entries"]["octopmemory"]["enabled"] is False
        assert _setup(path).exit_code != 0
        assert json.loads(path.read_text()) == cfg
        assert _setup(path, "--local").exit_code == 0
        assert _plugin_cfg(path)["namespace"] == "restored"
        assert "remote_config" not in _plugin_cfg(path)

    def test_external_credential_edits_are_preserved(self, tmp_path: Path) -> None:
        path = tmp_path / "openclaw.json"
        assert _setup(path, *_REMOTE_ARGS).exit_code == 0
        conn = Path(_plugin_cfg(path)["remote_config"])
        conn.write_text("changed outside setup")
        assert _setup(path, *_REMOTE_ARGS).exit_code != 0
        _remove(path)
        assert conn.read_text() == "changed outside setup"
        assert _setup(path, "--local").exit_code == 0
        assert conn.read_text() == "changed outside setup"

    def test_distinct_profiles_keep_distinct_credentials(self, tmp_path: Path) -> None:
        first, second = tmp_path / "openclaw.json", tmp_path / "openclaw-team.json"
        assert _setup(first, *_REMOTE_ARGS, "--profile", "privacy").exit_code == 0
        assert _plugin_cfg(first)["privacy"]["store_raw_content"] is False
        assert _setup(second, *_REMOTE_ARGS, token="other").exit_code == 0
        primary = Path(_plugin_cfg(first)["remote_config"])
        other = Path(_plugin_cfg(second)["remote_config"])
        assert primary != other
        assert json.loads(primary.read_text())["token"] == _REMOTE_TOKEN
        assert json.loads(other.read_text())["token"] == "other"
        _remove(second)
        assert primary.exists() and not other.exists()

    def test_postgres_and_restrictive_settings_survive_remote_cycle(self, tmp_path: Path) -> None:
        path = tmp_path / "openclaw.json"
        original = {
            "backend": "postgres",
            "namespace": "existing",
            "capture": {"agent_end_hook": False, "min_message_chars": 100},
            "bridge": {"command": "/example/bridge"},
        }
        path.write_text(json.dumps({"plugins": {"entries": {"octopmemory": {"config": original}}}}))
        assert _setup(path, *_REMOTE_ARGS).exit_code == 0
        assert _plugin_cfg(path)["capture"]["agent_end_hook"] is False
        assert _plugin_cfg(path)["capture"]["min_message_chars"] == 100
        assert _setup(path, "--local").exit_code == 0
        assert _plugin_cfg(path) == original

    def test_failed_publish_preserves_existing_connection(self, tmp_path: Path, monkeypatch) -> None:
        path = tmp_path / "openclaw.json"
        assert _setup(path, *_REMOTE_ARGS).exit_code == 0
        before = {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
        write = openclaw_cmd._write_private

        def fail_main(target, data):
            if target == path:
                raise OSError("test publication failed")
            write(target, data)

        monkeypatch.setattr(openclaw_cmd, "_write_private", fail_main)
        assert _setup(path, *_REMOTE_ARGS, token="rotated").exit_code != 0
        assert {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()} == before

    def test_doctor_checks_matching_plugin_and_private_credentials(self, tmp_path: Path) -> None:
        path = tmp_path / "openclaw.json"
        assert _setup(path, *_REMOTE_ARGS).exit_code == 0
        manifest = tmp_path / "extensions/octopmemory/openclaw.plugin.json"
        manifest.parent.mkdir(parents=True)
        manifest.write_text(json.dumps({"id": "octopmemory", "kind": "memory"}))
        args = ["doctor", "--openclaw-config", str(path), "--extensions-dir", str(tmp_path / "extensions")]
        runner = CliRunner()
        stale = runner.invoke(openclaw_group, args)
        assert stale.exit_code != 0 and "lacks HTTP MCP support" in stale.output
        src = Path(__file__).resolve().parents[1] / "plugins/openclaw/octopmemory/openclaw.plugin.json"
        manifest.write_bytes(src.read_bytes())
        result = runner.invoke(openclaw_group, args)
        assert result.exit_code == 0, result.output
        assert "offline check only" in result.output and _REMOTE_TOKEN not in result.output
        enabled = path.read_text()
        disabled = json.loads(enabled)
        disabled["plugins"]["entries"]["octopmemory"]["hooks"]["allowPromptModification"] = False
        path.write_text(json.dumps(disabled))
        result = runner.invoke(openclaw_group, args)
        assert result.exit_code != 0 and "allowPromptModification=false" in result.output
        assert "allowPromptModification" in _setup(path, "--dry-run").output
        path.write_text(enabled)
        Path(_plugin_cfg(path)["remote_config"]).unlink()
        assert runner.invoke(openclaw_group, args).exit_code != 0
        assert _setup(path).exit_code != 0
        assert _plugin_cfg(path)["backend"] == "remote"
