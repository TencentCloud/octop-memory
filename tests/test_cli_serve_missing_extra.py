"""`octop-memory serve` without the [server] extra prints an install hint."""

from __future__ import annotations

import sys

import pytest
from click.testing import CliRunner

from octop_memory.adapters.cli.server_cmd import serve


@pytest.mark.parametrize(
    "module",
    ["uvicorn", "octop_memory.server.app"],
)
def test_serve_without_server_extra_prints_install_hint(monkeypatch: pytest.MonkeyPatch, module: str) -> None:
    # A None entry in sys.modules makes `import <module>` raise ImportError,
    # which is what a missing optional dependency looks like at runtime.
    monkeypatch.setitem(sys.modules, module, None)

    result = CliRunner().invoke(serve, [])

    assert result.exit_code != 0
    assert 'pip install "octop-memory[server]"' in result.output
    assert "Traceback" not in result.output
