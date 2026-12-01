"""Guard the dashboard's wheel packaging and its read-only default."""

from __future__ import annotations

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_wheel_does_not_exclude_dashboard() -> None:
    config = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    wheel = config["tool"]["hatch"]["build"]["targets"]["wheel"]
    excluded = " ".join(wheel.get("exclude", []))
    assert "dashboard" not in excluded
    assert "dashboard" in config["project"]["optional-dependencies"]


def test_dashboard_static_assets_live_inside_the_package() -> None:
    static = ROOT / "src" / "octop_memory" / "adapters" / "dashboard" / "static" / "index.html"
    assert static.is_file()


def test_dashboard_cli_exposes_allow_write_flag() -> None:
    import pytest

    pytest.importorskip("click")
    pytest.importorskip("fastapi")
    from octop_memory.adapters.cli.dashboard import dashboard_cmd

    flags = {opt for param in dashboard_cmd.params for opt in param.opts}
    assert "--allow-write" in flags
