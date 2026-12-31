"""Check local background review opt-in and switches across Codex extraction modes."""

import json
import os
import shutil
import sys
from pathlib import Path

import pytest
import test_codex_install as base

codex_install = base.codex_install


@pytest.fixture
def background(codex_install, monkeypatch, tmp_path):
    for key in ("OCTOP_CODEX_BACKGROUND_MODEL", "OCTOP_CODEX_PANEL_SYNC", "OCTOP_INSTALLER_PYTHON"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("OCTOP_CODEX_EXTRACTION", "codex-background")
    cli = tmp_path / "codex CLI" / ("codex.exe" if os.name == "nt" else "codex")
    cli.parent.mkdir()
    cli.touch(mode=0o700)
    monkeypatch.setenv("PATH", os.pathsep.join([str(cli.parent), os.environ["PATH"]]))
    return codex_install


def _install(codex):
    exec(base.installer._MERGE_PY, {})
    return json.loads((codex / "hooks/config.json").read_text(encoding="utf-8"))


def _tools(codex):
    return base._read_toml(codex)["mcp_servers"]["octop-memory"]["enabled_tools"]


def test_background_defaults_and_reinstall_keep_foreground_tools_and_trust(background, monkeypatch):
    settings = _install(background)
    assert settings["codexExtraction"] == "codex-background"
    assert settings["codexBackgroundModel"] == "gpt-6-sol"
    assert settings["codexBackgroundBin"] == shutil.which("codex")
    assert settings["codexBackgroundPython"] == sys.executable
    assert _tools(background) == ["memory_get", "memory_save"]
    original = (background / "config.toml").read_bytes()
    monkeypatch.setenv("OCTOP_CODEX_BACKGROUND_MODEL", "example/model-2.1:small")
    monkeypatch.setenv("OCTOP_INSTALLER_PYTHON", str(Path(sys.executable).resolve()))
    custom = _install(background)
    assert custom["codexBackgroundModel"] == "example/model-2.1:small"
    assert custom["codexBackgroundPython"] == str(Path(sys.executable).resolve())
    monkeypatch.delenv("OCTOP_CODEX_BACKGROUND_MODEL")
    monkeypatch.delenv("OCTOP_CODEX_EXTRACTION")
    assert _install(background) == custom
    assert (background / "config.toml").read_bytes() == original
    monkeypatch.setenv("OCTOP_TOKEN", "another-credential")
    assert "codexExtraction" not in _install(background)
    exec(base.installer._UNINSTALL_PY, {})
    assert not (background / "hooks/config.json").exists()
    assert base._read_toml(background) == {}


@pytest.mark.parametrize("mode", ["server", "codex", "octop"])
def test_background_switches_keep_original_modes_independent(background, monkeypatch, mode):
    monkeypatch.setenv("OCTOP_CODEX_REVIEW_URL", "https://octop.example/api/memory-mcp/codex-review")
    monkeypatch.setenv("OCTOP_CODEX_EXTRACTION", "codex")
    monkeypatch.setenv("OCTOP_CODEX_PANEL_SYNC", "1")
    assert _install(background)["codexPanelSync"] is True
    monkeypatch.setenv("OCTOP_CODEX_EXTRACTION", "codex-background")
    with pytest.raises(ValueError, match="OCTOP_CODEX_PANEL_SYNC"):
        _install(background)
    monkeypatch.delenv("OCTOP_CODEX_PANEL_SYNC")
    settings = _install(background)
    assert not {"codexPanelSync", "codexReviewUrl", "mcpServer"}.intersection(settings)
    assert _tools(background) == ["memory_get", "memory_save"]
    monkeypatch.setenv("OCTOP_CODEX_EXTRACTION", mode)
    monkeypatch.setenv("OCTOP_CODEX_BACKGROUND_MODEL", "--ignored")
    monkeypatch.setattr(shutil, "which", lambda name: None)
    settings = _install(background)
    assert settings.get("codexExtraction", "server") == mode
    assert not any(key.startswith("codexBackground") for key in settings)
    assert ("codexReviewUrl" in settings) == (mode == "octop")
    assert ("memory_propose" in _tools(background)) == (mode == "codex")


@pytest.mark.parametrize("model", ["", "--help", "two words", "shell&echo", "a\nb", "x" * 513])
def test_invalid_background_model_does_not_modify_hooks(background, monkeypatch, model):
    monkeypatch.setenv("OCTOP_CODEX_BACKGROUND_MODEL", model)
    with pytest.raises(ValueError, match="OCTOP_CODEX_BACKGROUND_MODEL"):
        _install(background)
    assert not (background / "hooks").exists()


def test_only_writable_background_requires_codex_cli(background, monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(ValueError, match="codex CLI"):
        _install(background)
    monkeypatch.setenv("OCTOP_CODEX_READ_ONLY", "1")
    settings = _install(background)
    assert settings["readOnly"] is True
    assert not any(key.startswith("codex") for key in settings)
    assert _tools(background) == ["memory_get"]
