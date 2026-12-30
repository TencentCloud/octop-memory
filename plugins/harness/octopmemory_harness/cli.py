"""``octop-memory-harness`` — run the terminal installer locally.

The scripts the Octop server used to stream at ``/mcp/memory/setup`` are rendered here
instead, so the client experience no longer depends on the server serving client code.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from . import installer


def _run_script(script: str, *, suffix: str, env: dict[str, str]) -> int:
    fd, raw_path = tempfile.mkstemp(prefix="octop-memory-harness-", suffix=suffix)
    path = Path(raw_path)
    try:
        # Windows PowerShell 5.1 needs the BOM to read the UTF-8 installer.
        with os.fdopen(fd, "w", encoding="utf-8-sig" if suffix == ".ps1" else "utf-8") as handle:
            handle.write(script)
        if suffix == ".ps1":
            cmd = [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(path),
            ]
        else:
            cmd = ["sh", str(path)]
        return subprocess.run(cmd, env=env, check=False).returncode
    finally:
        path.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="octop-memory-harness",
        description="为 Claude Code / CodeBuddy CLI / Codex / Cursor / Kiro / DSH / Antigravity 配置 octop-memory。",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    install = sub.add_parser("install", help="安装宿主支持的 hooks 或 MCP 条目")
    install.add_argument(
        "--url",
        required=True,
        help="MCP 地址，例如 https://memory.example.com/mcp/",
    )
    install.add_argument(
        "--token",
        default=None,
        help="该接入端专用的 MCP token（omcp_…），也可以先设 OCTOP_MEMORY_TOKEN",
    )
    install.add_argument("--terminals", default=os.environ.get("OCTOP_TERMINALS", ""), help="选择此凭据对应的一个终端")
    install.add_argument("--project", default="", help="只装到某个项目目录（默认全局）")

    uninstall = sub.add_parser("uninstall", help="卸载 hooks 与 MCP 条目")
    uninstall.add_argument("--terminals", default="")
    uninstall.add_argument("--project", default="")

    args = parser.parse_args(argv)
    env = dict(os.environ)

    if args.command == "install":
        if args.terminals and args.terminals not in installer.TERMINALS:
            parser.error("每枚 token 只安装到一个终端，请用 --terminals 指定一个终端名称")
        token = args.token or env.get("OCTOP_MEMORY_TOKEN", "")
        if not token:
            parser.error("缺少 token：用 --token 或 OCTOP_MEMORY_TOKEN 提供")
        # CodeBuddy needs the Python that runs this installer. The shell's
        # python3 may be an older system interpreter and uvx environments expire.
        env["OCTOP_INSTALLER_PYTHON"] = getattr(sys, "_base_executable", None) or sys.executable
        env["OCTOP_MEMORY_TOKEN"] = token
        env["OCTOP_TERMINALS"] = args.terminals
        env["OCTOP_PROJECT_DIR"] = args.project
        if os.name == "nt":
            script = installer.render_setup_ps1(
                mcp_url=args.url,
                terminals=args.terminals,
                project=args.project,
            )
        else:
            script = installer.render_setup_script(
                mcp_url=args.url,
                terminals=args.terminals,
                project=args.project,
            )
    else:
        env["OCTOP_TERMINALS"] = args.terminals
        env["OCTOP_PROJECT_DIR"] = args.project
        if os.name == "nt":
            script = installer.render_uninstall_ps1(
                terminals=args.terminals,
                project=args.project,
            )
        else:
            script = installer.render_uninstall_script(
                terminals=args.terminals,
                project=args.project,
            )

    return _run_script(
        script,
        suffix=".ps1" if os.name == "nt" else ".sh",
        env=env,
    )


if __name__ == "__main__":
    sys.exit(main())
