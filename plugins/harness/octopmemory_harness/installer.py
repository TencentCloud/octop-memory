"""Render standalone POSIX and PowerShell installers for the terminal adapters.

Both shells embed one Python program per operation. Each adapter contributes
a private implementation in plugins/<host>/install.py.inc or uninstall.py.inc
and optionally common.py.inc. The registry supplies the menu order, labels,
directories and hook manifests. The resulting script can run on a different
machine without an octop-memory checkout or an installed Python package.

The legacy CLI accepts one terminal per credential on installation and a
comma-separated terminal list on removal. Interactive installs can prefill
a project. Non-interactive calls use OCTOP_PROJECT_DIR (empty for global).
"""

from __future__ import annotations

import base64
import json
from pathlib import Path

from .registry import HOOKS_DIRS, HOST_FILES, LABELS, TERMINALS, TURN_EVENTS, read_fragment

_HOOKS_SRC = Path(__file__).with_name("hook_scripts")
# Every host gets the host-agnostic transport module next to its own entry scripts.
_LIB_FILES = ("lib/octop-memory-client.mjs", "lib/octop_ingest.py", "lib/transcript.py")


_SELECT_PY = r"""
import sys

# 交互式终端清单：↑/↓ 移动 · 空格 选择 · a 全选 · 回车 确认。
# 键位与绘制都走 /dev/tty，stdout 只用来回传结果（shell 捕获）。
# 任何一步不可用（无 tty / 无 termios / 空选择）就返回非 0，让 shell 回退到数字输入。

def main() -> int:
    items = [item.split("|", 1) for item in sys.argv[1:] if "|" in item]
    if not items:
        return 3
    try:
        import termios
        import tty as ttymod

        tty_in = open("/dev/tty", "rb", buffering=0)
        tty_out = open("/dev/tty", "w")
        fd = tty_in.fileno()
        saved = termios.tcgetattr(fd)
    except Exception:
        return 3

    chosen = [False] * len(items)
    cursor = 0

    def render(first: bool = False) -> None:
        if not first:
            tty_out.write("\033[%dA" % (len(items) + 1))
        for index, (_, label) in enumerate(items):
            box = "◉" if chosen[index] else "◯"
            pointer = "❯" if index == cursor else " "
            tty_out.write("\033[2K%s %s %s\r\n" % (pointer, box, label))
        hint = "  ↑/↓ 移动 · 空格 选择 · a 全选 · 回车 确认"
        if not any(chosen):
            hint = "  ↑/↓ 移动 · 空格 选择 · a 全选 · 回车 确认（还没选）"
        tty_out.write("\033[2K%s\r\n" % hint)
        tty_out.flush()

    def read_key() -> str:
        key = tty_in.read(1)
        if key == b"\x1b":
            rest = tty_in.read(2)
            return {b"[A": "up", b"[B": "down"}.get(rest, "other")
        if key in (b"\r", b"\n"):
            return "enter"
        if key == b" ":
            return "space"
        if key in (b"a", b"A"):
            return "all"
        if key == b"\x03":
            return "abort"
        if key in (b"k", b"j"):
            return "up" if key == b"k" else "down"
        return "other"

    try:
        ttymod.setraw(fd)
        tty_out.write("要配置哪些终端？（可多选）\r\n")
        render(first=True)
        while True:
            key = read_key()
            if key == "up":
                cursor = (cursor - 1) % len(items)
            elif key == "down":
                cursor = (cursor + 1) % len(items)
            elif key == "space":
                chosen[cursor] = not chosen[cursor]
            elif key == "all":
                turn_on = not all(chosen)
                chosen = [turn_on] * len(items)
            elif key == "enter":
                if not any(chosen):
                    continue  # 一个都没选时不确认，提示留在屏幕上
                break
            elif key == "abort":
                return 130
            render()
    except Exception:
        return 3
    finally:
        try:
            termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        except Exception:
            pass
        tty_out.write("\r\n")

    print(",".join(value for (value, _), on in zip(items, chosen) if on))
    return 0


sys.exit(main())
""".strip()


# Historical environment names are part of the standalone script contract.
# CodeBuddy takes its root from the installer manifest, not a shell variable.
_DIRECTORY_KEYS = {
    host: "OCTOP_" + ("CC" if host == "claude-code" else host.upper().replace("-", "_")) + "_DIR"
    for host in HOOKS_DIRS
    if host != "codebuddy"
}


def _fragments(action: str) -> str:
    """Inline the versioned host adapters so downloaded scripts run without this package."""
    return "\n\n".join(read_fragment(host, action) for host in TERMINALS)


def _dispatch(action: str) -> str:
    """Generate a closed mapping. Runtime input can only select a registered host."""
    prefix = "do" if action == "install" else "undo"
    entries = [f"    {host!r}: {prefix}_{host.replace('-', '_')}," for host in TERMINALS]
    return "\n".join(["ADAPTERS = {", *entries, "}"])


_ANTIGRAVITY_PY = Path(__file__).with_name("antigravity.py").read_text(encoding="utf-8")
_AGY_RELAY = Path(__file__).with_name("antigravity_stdio.py").read_text(encoding="utf-8")

# Inline the optional worker in the installer program, like the Antigravity
# relay. Adding it to OCTOP_FILES_CODEX would exceed Linux's 128 KiB per string.
_CODEX_WORKER = {
    name: base64.b64encode((_HOOKS_SRC / name).read_bytes()).decode("ascii")
    for name in ("codex/background.mjs", "lib/codex_background.py", "lib/codex_review.py")
}


_SHARED_PY = r'''
import hashlib
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess


def _load_hook_files():
    """Keep large PowerShell manifests in memory, outside the Windows environment."""
    payload = {}
    if os.environ.get("OCTOP_ENV_FILE"):
        with open(os.environ["OCTOP_ENV_FILE"], encoding="utf-8") as handle:
            payload = json.load(handle)
        for key, value in payload.items():
            if not key.startswith("OCTOP_FILES_"):
                os.environ.setdefault(key, str(value))
    files = {}
    for host in map(str.strip, os.environ["OCTOP_TERMINALS"].split(",")):
        if host in HOOK_HOSTS:
            key = "OCTOP_FILES_" + host.upper().replace("-", "_")
            files[host] = json.loads(os.environ[key] if key in os.environ else payload[key])
    return files


def _turn_hooks(host):
    before, after = TURN_EVENTS[host]
    return ((before, "user-prompt-recall"), (after, "stop-capture"))


def _global_root(host):
    key = DIRECTORY_KEYS.get(host)
    return pathlib.Path(os.environ[key] if key else HOOK_DIRS[host]).expanduser()


def _hooks_target(host):
    """Project installs own their scripts/config under a per-project user directory.

    Global installs keep the host's own hooks dir; project installs must not share
    that config.json, or installing project B silently repoints project A's token.
    """
    base = _global_root(host)
    if not IN_PROJECT:
        return base
    key = hashlib.sha1(os.path.realpath(PROJECT).encode("utf-8")).hexdigest()[:16]
    return base.parent / "octop-memory-projects" / key


def _restrict(path):
    """Credential files stay 0600 / owner-only even when the process umask is 022."""
    try:
        if os.name == "nt":
            subprocess.run(
                ["icacls", str(path), "/inheritance:r", "/grant:r", f"{os.environ.get('USERNAME', '')}:F"],
                capture_output=True,
                check=False,
            )
        else:
            os.chmod(path, 0o600)
    except OSError:
        pass


def _dump(path, data, private=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if private:
        _restrict(path)


def _strings(value):
    """递归取出 JSON 结构里的所有字符串（判断「这条是不是我们写的」用）。"""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _mentions_dir(value, directory):
    """JSON / TOML 文本里是否引用了这个目录（统一成正斜杠再比，Windows 反斜杠也认）。"""
    needle = str(directory).replace("\\", "/")
    return any(needle in text.replace("\\", "/") for text in _strings(value))


def _octop_servers(servers):
    """配置里已有的 octop memory 服务名——``local`` / ``prod`` / ``test`` 这类后缀都算。"""
    return [name for name in servers if str(name).replace("_", "-").startswith("octop-memory")]
'''


_HOOKS_PY = "\n".join(
    (
        f"HOOK_DIRS = {HOOKS_DIRS!r}",
        f"HOOK_HOSTS = {tuple(HOST_FILES)!r}",
        f"TURN_EVENTS = {TURN_EVENTS!r}",
        f"DIRECTORY_KEYS = {_DIRECTORY_KEYS!r}",
        _SHARED_PY,
        _fragments("common"),
    )
)


_INITIALIZE_PY = r'''
HOOK_FILES = _load_hook_files()
home = pathlib.Path(os.path.expanduser("~"))


PROJECT = (os.environ.get("OCTOP_PROJECT_DIR") or "").strip()
PROJECT_DIR = pathlib.Path(PROJECT).expanduser() if PROJECT else None
IN_PROJECT = PROJECT_DIR is not None
PROJECT = str(PROJECT_DIR) if IN_PROJECT else ""


def _project(*parts):
    """项目级安装里某个文件/目录的绝对路径（全局模式不会被调用）。"""
    return PROJECT_DIR.joinpath(*parts)
'''


_INSTALL_PY = r'''
import base64


# hook 包装脚本按平台生成：POSIX 用 ``.sh``（sh 执行），Windows 用 ``.cmd``（系统 shell
# 执行）。安装器用 OCTOP_HOOK_WRAPPER 明确指定（PS 安装器=cmd，sh 安装器=sh）；单独跑本
# 脚本时按平台猜。
HOOK_WRAPPER = os.environ.get("OCTOP_HOOK_WRAPPER", "").strip().lower()
if HOOK_WRAPPER not in ("sh", "cmd"):
    HOOK_WRAPPER = "cmd" if os.name == "nt" else "sh"


def _load(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception as exc:  # noqa: BLE001 - a broken config must not break setup
        print(f"  ! {path} 不是合法 JSON（{exc}）；跳过该文件")
        return None


def _install_hooks(target, host, settings=None, *, state="octop-transcript-state.json"):
    """把共享传输模块 + 该宿主的入口脚本写进这个终端自己的 hooks 目录。

    脚本与 ``config.json`` 始终留在用户目录（项目级安装也一样）：项目里只写「注册」，
    凭据不会出现在仓库里。``config.json`` 的形状就是连接配置本身
    （``url`` / ``token`` / ``tokenHeader``），DSH 原生插件也用它当兜底。
    """
    target.mkdir(parents=True, exist_ok=True)
    files = HOOK_FILES[host]
    if host == "codex" and (settings or {}).get("codexExtraction") == "codex-background":
        files = {**files, **CODEX_WORKER}
    for rel, blob in files.items():
        path = target / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(base64.b64decode(blob))
    config = {
        "url": HOOK_URL,
        "token": TOKEN,
        "tokenHeader": TOKEN_HEADER,
    }
    if settings:
        config.update(settings)
    _dump(target / "config.json", config, private=True)
    print(f"  ✓ hook 脚本（{host} 专用，含共享传输模块）+ config.json → {target}")
    scratch = "%TEMP%" if os.name == "nt" else "$TMPDIR"
    print(
        f"      · 日志/增量状态：{target}/octop-hook.log、{target}/{state}"
        f"（该目录不可写时退到 {scratch}/octop-hooks 并打印告警）"
    )


def _entry(transport=None):
    # 接入端专用 MCP token 是唯一凭据：``Authorization: Bearer <token>``。
    # token 绑定一个专家，「谁问的 / 落到哪个专家」全由它表达，不再有第二个身份头。
    headers = {
        "Authorization": f"Bearer {TOKEN}",
    }
    entry = {"type": transport or "http", "url": ENTRY_URL, "headers": headers}
    return entry


def _merge_mcp(path, transport=None):
    """登记 MCP 服务：端点一致就复用已有条目，已有别的 octop 条目就不重复添加。

    服务名由客户端的配置说了算（同一个 ``octop-memory`` 可以带不同环境后缀、也可以被改名），
    这里只按端点判断；召回/上报 hook 调的地址来自 ``config.json``，与名字无关。
    """
    entry = _entry(transport)
    cfg = _load(path)
    if cfg is None:
        return
    servers = cfg.setdefault("mcpServers", {})
    ours = _octop_servers(servers)
    reused = next(
        (name for name in ours if (servers.get(name) or {}).get("url") == entry["url"]), ""
    )
    if reused:
        existing = servers.get(reused) or {}
        headers = dict(existing.get("headers") or {})
        headers.update(entry["headers"])
        if headers != (existing.get("headers") or {}):
            servers[reused] = {**existing, "headers": headers}
            _dump(path, cfg, private=True)
            print(f"  ✓ MCP 服务 {reused}（已存在，已更新为本轮 token）→ {path}")
        else:
            _restrict(path)
            print(f"  ✓ MCP 服务 {reused}（已存在且端点/凭据一致，复用）→ {path}")
        return
    if ours:
        print(f"  · {path} 已有 octop 服务：{', '.join(ours)}（端点与本次 {URL} 不同，保持原样）")
        print("      · 模型侧用哪个服务由你决定；召回/上报 hook 用 config.json 里的地址")
        return
    servers[NAME] = entry
    _dump(path, cfg, private=True)
    print(f"  ✓ MCP 服务 {NAME} → {path}")


URL = os.environ["OCTOP_URL"]
HOOK_URL = os.environ.get("OCTOP_HOOK_URL") or URL   # hooks 实际 POST 的地址（直连）
TOKEN = os.environ["OCTOP_TOKEN"]
# 接入端专用 MCP token 只有一个方言：``Authorization: Bearer <token>``（身份由 token 表达）。
TOKEN_HEADER = "Authorization"
ENTRY_URL = URL
NAME = os.environ["OCTOP_SERVER_NAME"]
NODE = os.environ.get("OCTOP_NODE") or "node"  # 安装时解析出的绝对路径（非 login shell 也能跑）


def _warn_global_also_installed(host, present):
    if not IN_PROJECT or not present():
        return
    print(f"      ! 全局也装过 {host} 的 octop hooks：两处都注册会双触发")
    print("      · 只要项目级就先跑全局卸载（不带 project 的 /mcp/memory/uninstall）")


def hook_command(script_path):
    """一条 command hook 的 ``command``：**独立包装脚本**的路径（写它、返回它）。

    不把 node 绝对路径 / ``NODE_OPTIONS`` / 失败兜底那一长串直接塞进 JSON-TOML 字符串 ——
    里面的引号与 ``$`` 很容易把配置写坏，也难读（用户反馈过这一点）。包装脚本负责：

    * 用安装时解析出的 node **绝对路径**跑 ``.mjs``（hook 由终端派生，非 login shell 里
      没有 nvm 的 node，裸 ``node`` 会找不到）；
    * ``OCTOP_USE_SYSTEM_CA=1`` 时导出 ``NODE_OPTIONS=--use-system-ca``（Node 22.15+）：
      Node 自带的证书库不认企业根（macOS 钥匙串 / Windows 证书库里有、Node 没有），
      不加这行 hook 里的 fetch 会失败；已有 ``NODE_OPTIONS`` 时追加，不覆盖；
    * 失败时把原因打到 stderr —— command hook 的非 0 退出是**静默**的。
    """
    mjs = pathlib.Path(str(script_path))
    if HOOK_WRAPPER == "cmd":
        return _cmd_hook_command(mjs)
    return _sh_hook_command(mjs)


def _sh_hook_command(mjs, *, python=None):
    """POSIX：写 ``.sh`` 包装脚本，配置里只引用它的路径。"""
    wrapper = mjs.with_suffix(".sh")
    lines = [
        "#!/bin/sh",
        "# octop memory hook（安装器生成，勿手改）：配置里只引用本文件路径",
    ]
    if os.environ.get("OCTOP_USE_SYSTEM_CA") == "1":
        lines.append('export NODE_OPTIONS="${NODE_OPTIONS:+$NODE_OPTIONS }--use-system-ca"')
    if python:
        # PowerShell may have resolved Python via py -3, without a python3 executable on PATH.
        executable = shlex.quote(pathlib.Path(python).as_posix())
        lines.append(f'[ -n "$OCTOP_PYTHON" ] || export OCTOP_PYTHON={executable}')
        lines.append("export PYTHONDONTWRITEBYTECODE=1")
    run = f"{shlex.quote(pathlib.Path(NODE).as_posix())} {shlex.quote(mjs.as_posix())}"
    failure = 'echo "octop-memory: hook 执行失败（node 路径不对或脚本报错）" >&2'
    lines.append(f"{run} || {failure}")
    wrapper.parent.mkdir(parents=True, exist_ok=True)
    with wrapper.open("w", encoding="utf-8", newline="\n") as output:
        output.write("\n".join(lines) + "\n")
    wrapper.chmod(0o755)
    return shlex.quote(str(wrapper))


def _cmd_hook_command(mjs):
    """Windows：写 ``.cmd`` 包装脚本，配置里只引用它的路径。

    Windows 的客户端把 hook 命令交给系统 shell，``cmd.exe`` 能直接跑 ``.cmd`` —— 不要求装
    Git Bash，也不用把带空格/引号的 node 绝对路径塞进 JSON-TOML。

    文件内容是 **ASCII**（英文提示）：cmd.exe 按系统 ANSI 代码页读批处理文件，中文提示在
    cp936 / cp65001 之间会乱码；落盘编码用 ``mbcs``，路径里的中文用户名才不会被读错。
    """
    wrapper = mjs.with_suffix(".cmd")
    lines = [
        "@echo off",
        "rem octop memory hook (generated by installer; config only references this file)",
        "setlocal",
    ]
    if os.environ.get("OCTOP_USE_SYSTEM_CA") == "1":
        lines += [
            "if defined NODE_OPTIONS (",
            '  set "NODE_OPTIONS=%NODE_OPTIONS% --use-system-ca"',
            ") else (",
            '  set "NODE_OPTIONS=--use-system-ca"',
            ")",
        ]
    lines.append(f'"{NODE}" "{mjs}"')
    lines.append("if errorlevel 1 echo octop-memory: hook failed (node path or script error) 1>&2")
    wrapper.parent.mkdir(parents=True, exist_ok=True)
    wrapper.write_text("\r\n".join(lines) + "\r\n", encoding=_wrapper_encoding())
    return '"' + str(wrapper) + '"'


def _wrapper_encoding():
    """包装脚本的落盘编码：cmd.exe 读系统 ANSI（``mbcs``），POSIX 用 UTF-8。"""
    return "mbcs" if os.name == "nt" else "utf-8"
'''


_REMOVE_PY = r'''
def _load(path):
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"  ! 读不了 {path}：{exc}")
        return None


_OWNED_EXTRA = ("config.json", "manifest.json", "octop-hook.log", "octop-transcript-state.json")


def _remove_owned(target, host, label):
    """Delete only files this installer wrote; never rmtree a host-shared hooks dir."""
    if not target.exists():
        print(f"  · {label} 不存在，跳过 → {target}")
        return
    owned = set(HOOK_FILES.get(host, {}))
    for rel in list(owned):
        stem = rel[:-4] if rel.endswith(".mjs") else rel
        owned.update(f"{stem}{ext}" for ext in (".mjs", ".sh", ".cmd"))
    names = owned | set(_OWNED_EXTRA)
    if host == "codex":
        names.update(CODEX_WORKER)
        names.update(("octop-codex-background.sqlite3", "octop-codex-background.lock"))
    removed = 0
    for rel in sorted(names):
        path = target / rel
        if path.is_file():
            path.unlink()
            removed += 1
    for folder in sorted(
        (d for d in target.rglob("*") if d.is_dir()), key=lambda p: len(p.parts), reverse=True
    ):
        try:
            folder.rmdir()
        except OSError:
            pass
    try:
        if not any(target.iterdir()):
            target.rmdir()
    except OSError:
        pass
    print(f"  ✓ 已删除 {label} 中本插件的 {removed} 个文件（其它 hooks 保留）→ {target}")


def _strip_mcp(path):
    cfg = _load(path)
    if cfg is None:
        return
    servers = cfg.get("mcpServers") or {}
    ours = _octop_servers(servers)
    if not ours:
        print(f"  · {path} 无 octop-memory* MCP 条目")
        return
    for name in ours:
        servers.pop(name, None)
    cfg["mcpServers"] = servers
    _dump(path, cfg)
    print(f"  ✓ 已移除 MCP 服务 {', '.join(ours)} → {path}")
'''


_MERGE_PY = "\n\n".join(
    (
        f"AGY_RELAY = {_AGY_RELAY!r}",
        f"CODEX_WORKER = {_CODEX_WORKER!r}",
        _ANTIGRAVITY_PY,
        _HOOKS_PY,
        _INITIALIZE_PY,
        _INSTALL_PY,
        _fragments("install"),
        _dispatch("install"),
        r"""
terminal = os.environ["OCTOP_TERMINALS"].strip()
print(f"· {terminal}")
ADAPTERS[terminal]()

if terminal not in ("antigravity", "codebuddy"):
    print("  · hook 角色：用户提交时召回（CC / Codex 的 UserPromptSubmit，Cursor 的 beforeSubmitPrompt）；")
    print("    回合结束时上报会话 transcript（Stop / Cursor 的 stop）")
    print(f"  · hooks 直连 {HOOK_URL}；客户端 MCP 条目 {ENTRY_URL}（只用 Authorization: Bearer <MCP token>）")
    print("  · DSH 用原生插件 dsh-octop-memory 在进程内召回/上报（不装 hooks 桥接）")
print("  · octop memory 接入完成（可重复执行，不会影响其它 MCP/hook 条目）")
""".strip(),
    )
)


_UNINSTALL_PY = "\n\n".join(
    (
        _ANTIGRAVITY_PY,
        _HOOKS_PY,
        _INITIALIZE_PY,
        f"CODEX_WORKER = {tuple(_CODEX_WORKER)!r}",
        _REMOVE_PY,
        _fragments("uninstall"),
        _dispatch("uninstall"),
        r"""
for terminal in os.environ["OCTOP_TERMINALS"].split(","):
    terminal = terminal.strip()
    if not terminal:
        continue
    print(f"· {terminal}")
    ADAPTERS[terminal]()

print("  · octop memory 卸载完成（可重复执行；服务端已有记忆不会删除）")
print("  · 请重开终端/IDE 后生效")
""".strip(),
    )
)


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _host_manifest(host: str) -> str:
    """``{relative path: base64}`` for one host: its entries + the shared lib modules."""
    files = (*_LIB_FILES, *HOST_FILES[host])
    payload = {name: _b64((_HOOKS_SRC / name).read_text(encoding="utf-8")) for name in files}
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _server_name(mcp_url: str) -> str:
    """``octop-memory-local`` for a loopback endpoint, ``octop-memory`` otherwise."""
    host = mcp_url.split("//", 1)[-1].split("/", 1)[0].split(":", 1)[0].lower()
    return "octop-memory-local" if host in ("127.0.0.1", "localhost", "::1") else "octop-memory"


def _sh_single_quote(value: str) -> str:
    """Always return a single-quoted shell literal (safe for script embedding).

    Unlike ``shlex.quote`` (which may leave safe tokens unquoted), this keeps the
    ``VAR='…'`` form used throughout the installer and escapes embedded quotes.
    """
    return "'" + str(value).replace("'", "'\"'\"'") + "'"


def _ps_single_quote(value: str) -> str:
    """PowerShell single-quoted literal: ``'…'``, embedded ``'`` doubled (no interpolation)."""
    return "'" + str(value).replace("'", "''") + "'"


def _ps_home_rel(path: str) -> str:
    r"""``~/.claude/hooks`` → ``.claude\hooks``（PowerShell 里 Join-Path $HOME 的相对段）。"""
    return path.replace("~/", "", 1).replace("/", "\\")


# The two shells use the same probes, menu slots, labels and payloads. Most
# terminals expose both ~/.<id> and a command named <id>.
def _probes(host: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    if host == "claude-code":
        return (".claude.json", ".claude"), ("claude",)
    if host == "antigravity":
        return (".gemini/antigravity", ".gemini/antigravity-cli", ".gemini/antigravity-ide"), ("agy",)
    if host == "codebuddy":
        return (".codebuddy",), ("codebuddy", "cbc")
    return ("." + host,), (host,)


def _hint(host: str, *, uninstall: bool) -> str:
    if host == "dsh":
        detail = (
            "清原生插件 + profile 登记 + ~/.dsh/hooks 桥接/preset"
            if uninstall
            else "装原生插件 dsh-octop-memory，进程内召回/上报"
        )
    elif host == "antigravity":
        detail = "MCP + PreInvocation / Stop"
    elif host in HOOKS_DIRS:
        detail = ("清 " if uninstall else "hook 装到 ") + HOOKS_DIRS[host]
        if uninstall:
            detail += {
                "claude-code": " + settings/MCP",
                "kiro": " + MCP",
                "codex": " + config.toml 中的 octop hooks",
                "cursor": " + hooks.json；顺带去掉 mcp.json 里的 octop-memory*",
            }.get(host, "")
        elif host in ("codex", "cursor"):
            filename = "config.toml" if host == "codex" else "hooks.json"
            detail += f"，配置写 ~/.{host}/{filename}"
    else:
        return LABELS[host]
    return f"{LABELS[host]}　（{detail}）"


def _sh_detection(*, uninstall: bool) -> str:
    lines = ["DETECTED=''"]
    for slot, host in enumerate(TERMINALS, 1):
        paths, commands = _probes(host)
        tests = [f'[ {"-e" if path.endswith(".json") else "-d"} "$HOME/{path}" ]' for path in paths]
        tests.extend(f"command -v {command} >/dev/null 2>&1" for command in commands)
        lines.extend(
            [
                f"have_{slot}=0",
                f"if {' || '.join(tests)}; then",
                f"  have_{slot}=1",
                f'  DETECTED="$DETECTED {host}"',
                "fi",
            ]
        )
    fallback = "cursor" if uninstall else "claude-code"
    lines.append(f"""[ -n "$DETECTED" ] || DETECTED='{fallback}'""")
    return "\n".join(lines)


def _sh_menu(*, uninstall: bool) -> str:
    lines = []
    for slot, host in enumerate(TERMINALS, 1):
        label = _sh_single_quote(f"  {slot}) {_hint(host, uninstall=uninstall)}")
        lines.append(f'[ "$have_{slot}" = 1 ] && echo {label}')
    return "\n".join(lines)


def _sh_choices() -> str:
    return "\n".join(
        f'    [ "$have_{slot}" = 1 ] && set -- "$@" {_sh_single_quote(host + "|" + LABELS[host])}'
        for slot, host in enumerate(TERMINALS, 1)
    )


def _sh_remove_cases() -> str:
    return "\n".join(
        f"""                {slot}) _add=''; if [ "$have_{slot}" = 1 ]; then _add={host}; fi ;;"""
        for slot, host in enumerate(TERMINALS, 1)
    )


def _manifests() -> dict[str, str]:
    return {"OCTOP_FILES_" + host.upper().replace("-", "_"): _host_manifest(host) for host in HOST_FILES}


def _sh_payload() -> str:
    values = {key: HOOKS_DIRS[host] for host, key in _DIRECTORY_KEYS.items()}
    values.update(_manifests())
    return "\n".join(f"{key}={_sh_single_quote(value)} \\" for key, value in values.items())


def _ps_slots(*, uninstall: bool) -> str:
    names, detected, hints = [], [], []
    for slot, host in enumerate(TERMINALS, 1):
        paths, commands = _probes(host)
        tests = [f"(Test-Path (Join-Path $HOME {_ps_single_quote(path)}))" for path in paths]
        tests.extend(f"(Test-Terminal {_ps_single_quote(command)})" for command in commands)
        names.append(f"    {slot} = {_ps_single_quote(host)}")
        detected.append(f"    {slot} = {' -or '.join(tests)}")
        hints.append(f"    {slot} = {_ps_single_quote(_hint(host, uninstall=uninstall))}")
    return "\n".join(
        [
            "  $slotName = @{",
            *names,
            "  }",
            "  $slotDetected = @{",
            *detected,
            "  }",
            "  $slotHint = @{",
            *hints,
            "  }",
        ]
    )


def _ps_payload() -> str:
    lines = [
        f"    {key} = (Join-Path $HOME {_ps_single_quote(_ps_home_rel(HOOKS_DIRS[host]))})"
        for host, key in _DIRECTORY_KEYS.items()
    ]
    lines.extend(f"    {key} = {_ps_single_quote(value)}" for key, value in _manifests().items())
    return "\n".join(lines)


def render_setup_script(
    *,
    mcp_url: str,
    hook_url: str = "",
    agent_id: str = "",
    terminals: str = "",
    default_token: str = "",
    project: str = "",
) -> str:
    """Render the interactive installer (POSIX ``sh``).

    ``mcp_url`` is the address registered into the client MCP entries; ``hook_url`` is what
    the hooks POST to, defaulting to ``mcp_url`` (a deployment that fronts the MCP mount
    with an ingress can point the entries elsewhere).

    ``default_token`` is an **optional prefill** for the installation's MCP token — callers pass
    an empty string, because the installer must never ship a credential of its own. The
    script falls back to ``OCTOP_MEMORY_TOKEN`` first and only then uses this value.
    ``terminals`` selects the single terminal for this credential.

    ``agent_id`` is accepted for backwards compatibility and **ignored**: the MCP token is
    bound to one expert, so there is no expert id to install (and no ``X-Octop-Agent-Id``).

    ``project`` is the **prefill** path for a project-scoped install (the interactive
    default). Non-interactive runs read ``OCTOP_PROJECT_DIR`` — the environment wins, and an
    explicitly empty value forces a global install. Omitted = global.
    """
    hook_url = hook_url or mcp_url
    token_literal = _sh_single_quote(default_token) if default_token else "''"
    # Query-string prefills must be shell-safe (same escaping as DEFAULT_TOKEN).
    url_literal = _sh_single_quote(mcp_url)
    hook_url_literal = _sh_single_quote(hook_url)
    terminals_literal = _sh_single_quote(terminals) if terminals else "''"
    project_literal = _sh_single_quote(project) if project else "''"
    default_token_line = f"DEFAULT_TOKEN={token_literal}" if default_token else ""
    default_token_block = (
        f"""if [ -z "$TOKEN" ] && [ -n {token_literal} ]; then
  TOKEN={token_literal}
  echo "  · token：用安装链接预填的值（个人 MCP token）"
fi"""
        if default_token
        else ""
    )
    return f"""#!/bin/sh
# octop memory — 本地终端接入（hooks 发往 {hook_url}；可重复执行）
set -eu

# Git Bash / MSYS 上也能跑，但 Windows 原生（不需要 Git Bash）请用 PowerShell 版：
#   irm "{mcp_url}?os=windows" | iex
case "$(uname -s 2>/dev/null)" in
  MINGW*|MSYS*|CYGWIN*) echo "  ! 检测到 Windows（Git Bash/MSYS）：推荐用原生安装器 irm \\"{mcp_url}?os=windows\\" | iex；这里按 sh 方式继续" >&2 ;;
esac

# hook 包装脚本用 .sh（与 sh 环境一致）；Windows 原生安装器走 ?os=windows 的 PowerShell 版
OCTOP_HOOK_WRAPPER=sh
export OCTOP_HOOK_WRAPPER

URL={url_literal}
HOOK_URL={hook_url_literal}
{default_token_line}
DEFAULT_TERMINALS={terminals_literal}
DEFAULT_PROJECT={project_literal}

{_sh_detection(uninstall=False)}

echo "octop memory 接入 → {mcp_url}"
echo "检测到："
{_sh_menu(uninstall=False)}

# 有 controlling tty 才交互：curl | sh 时 stdin 是脚本本身，读它会把脚本吃掉；
# 没有 tty（CI/cron）时依赖环境变量，缺什么就明确报错而不是盲读 stdin。
HAS_TTY=0
if (true </dev/tty) 2>/dev/null; then HAS_TTY=1; fi

ask() {{  # ask <提示> <默认值>
  if [ "$HAS_TTY" = 1 ]; then
    printf '%s' "$1" > /dev/tty 2>/dev/null || true
    read -r _answer < /dev/tty || _answer=''
  else
    _answer=''
  fi
  if [ -n "$_answer" ]; then printf '%s' "$_answer"; else printf '%s' "$2"; fi
}}

# One credential is installed into one terminal.
TERMINALS="${{OCTOP_TERMINALS:-$DEFAULT_TERMINALS}}"
if [ -z "$TERMINALS" ] && [ "$HAS_TTY" = 1 ]; then
  _first="${{DETECTED# }}"
  _first="${{_first%% *}}"
  TERMINALS="$(ask "请选择一个终端（名称或编号，默认 $_first）: " "$_first")"
  case "$TERMINALS" in
    {" ".join(f"{slot}) TERMINALS={host} ;;" for slot, host in enumerate(TERMINALS, 1))}
  esac
fi
case "$TERMINALS" in
  {"|".join(TERMINALS)}) ;;
  *) echo "每枚 token 只安装到一个终端，请用 --terminals 指定一个终端名称。" >&2; exit 1 ;;
esac

# ---- 2.5) 安装范围：全局（默认）还是只装到某个项目
# 项目级只在项目里写「注册」（hooks 命令 / MCP 条目）；hook 脚本与 config.json（含 token）
# 始终留在本机用户目录，项目里不出现脚本。Kiro 的 MCP 条目自带凭据、DSH 没有项目级配置，
# 这两个在项目模式会被跳过（见合并脚本里的提示）。
# ?project= 预填只在**交互式**生效（变成默认答案）；非交互只认 OCTOP_PROJECT_DIR ——
# 显式置空 = 强制全局。
if [ "${{OCTOP_PROJECT_DIR+x}}" = x ]; then
  PROJECT_DIR="$OCTOP_PROJECT_DIR"
else
  PROJECT_DIR=''
fi
if [ -z "$PROJECT_DIR" ] && [ "$HAS_TTY" = 1 ]; then
  echo "安装范围："
  echo "  1) 全局（所有项目生效，默认）"
  echo "  2) 只装到某个项目（项目里只写注册；脚本和凭据留在本机）"
  _default_scope=1
  if [ -n "$DEFAULT_PROJECT" ]; then _default_scope=2; fi
  _scope="$(ask "选择 [1/2]: " "$_default_scope")"
  case "$_scope" in
    2|p|P|project|项目)
      _project_default="${{DEFAULT_PROJECT:-$PWD}}"
      PROJECT_DIR="$(ask "项目根目录 [$_project_default]: " "$_project_default")"
      ;;
  esac
fi
if [ -n "$PROJECT_DIR" ]; then
  case "$PROJECT_DIR" in
    "~") PROJECT_DIR="$HOME" ;;
    "~/"*) PROJECT_DIR="$HOME/${{PROJECT_DIR#\\~/}}" ;;
  esac
  if [ ! -d "$PROJECT_DIR" ]; then
    echo "  ! 项目目录不存在（或不是目录）：$PROJECT_DIR" >&2
    exit 1
  fi
  PROJECT_DIR="$(cd "$PROJECT_DIR" && pwd -P)"
  if [ ! -w "$PROJECT_DIR" ]; then
    echo "  ! 项目目录不可写：$PROJECT_DIR" >&2
    exit 1
  fi
  echo "  · 安装范围：项目级 → $PROJECT_DIR"
  echo "      · 项目里只写注册（hooks 命令 / MCP 条目）；hook 脚本与 token 留在本机用户目录"
  echo "      · 不入仓库：Claude Code 走 ~/.claude.json 的 local scope 与 .claude/settings.local.json"
  echo "      · Codex / Cursor / CodeBuddy 的项目文件里只有命令（不含凭据）"
  echo "      · 跳过：Kiro 的 .kiro/settings/mcp.json（含凭据）、DSH（没有项目级配置）"
  if [ ! -d "$PROJECT_DIR/.git" ]; then
    echo "      · 提示：不是 git 仓库根目录（项目级配置仍可用，只是不会进版本库）"
  fi
fi
export OCTOP_PROJECT_DIR="$PROJECT_DIR"

# ---- 3) 凭据：接入端专用 MCP token（omcp_…），条目与 hooks 共用同一份
TOKEN="${{OCTOP_MEMORY_TOKEN:-}}"
{default_token_block}
if [ -z "$TOKEN" ] && [ "$HAS_TTY" = 1 ]; then
  stty -echo < /dev/tty 2>/dev/null || true
  printf '此终端专用的 MCP token（omcp_…，不回显）: ' > /dev/tty
  read -r _t < /dev/tty || _t=''
  stty echo < /dev/tty 2>/dev/null || true
  printf '\\n' > /dev/tty
  [ -n "$_t" ] && TOKEN="$_t"
fi
[ -n "$TOKEN" ] || {{ echo "缺少 MCP token：非交互运行时请设 OCTOP_MEMORY_TOKEN=<omcp_…>" >&2; exit 1; }}
TOKEN_HEADER='Authorization'
if [ "$TERMINALS" = codebuddy ]; then
  echo "  · CodeBuddy CLI 召回和上报 hooks → $HOOK_URL"
else
  echo "  · 客户端 MCP 条目与 hooks：${{URL}}（只用 Authorization: Bearer <MCP token>）"
fi

command -v node >/dev/null 2>&1 || echo "  ! 未找到 node：hook 需要它，请先安装 Node.js" >&2
command -v python3 >/dev/null 2>&1 || {{ echo "  ! 未找到 python3：无法合并终端配置" >&2; exit 1; }}

# ---- 3.5) 解析 node 绝对路径：hook 由终端派生，常在非 login shell 里跑，
# nvm 的 node 不在 PATH —— 写裸 node 会静默失败（command hook 非 0 退出不报错）。
NODE_BIN="${{OCTOP_NODE:-}}"
if [ -z "$NODE_BIN" ] && command -v node >/dev/null 2>&1; then
  NODE_BIN="$(command -v node)"
fi
if [ -z "$NODE_BIN" ] && [ -d "$HOME/.nvm/versions/node" ]; then
  _ver="$(ls -1 "$HOME/.nvm/versions/node" 2>/dev/null | sort | tail -n 1)"
  [ -n "$_ver" ] && [ -x "$HOME/.nvm/versions/node/$_ver/bin/node" ] && NODE_BIN="$HOME/.nvm/versions/node/$_ver/bin/node"
fi
for _cand in /opt/homebrew/bin/node /usr/local/bin/node "$HOME/.volta/bin/node" /usr/bin/node; do
  if [ -z "$NODE_BIN" ] && [ -x "$_cand" ]; then NODE_BIN="$_cand"; fi
done
if [ -z "$NODE_BIN" ] || [ ! -x "$NODE_BIN" ]; then
  NODE_BIN=node
  echo "  ! 找不到 node 的绝对路径：hook 里只能写裸 node，非 login shell 下可能静默失败" >&2
else
  echo "  · node: $NODE_BIN"
fi
export OCTOP_NODE="$NODE_BIN"

# Node 22.15+ 的 --use-system-ca 读操作系统证书库。企业根不在 Node 自带库里时，
# 不加这个前缀，hook 和下面的端点自检都会 TypeError: fetch failed。
USE_SYSTEM_CA=0
if "$NODE_BIN" --use-system-ca -e 'process.exit(0)' >/dev/null 2>&1; then
  USE_SYSTEM_CA=1
  echo "  · node 使用系统证书库（--use-system-ca）"
else
  echo "  ! 当前 node 不支持 --use-system-ca（需要 22.15+）：企业根证书下 hook 的 fetch 可能失败" >&2
fi
export OCTOP_USE_SYSTEM_CA="$USE_SYSTEM_CA"
if [ "$USE_SYSTEM_CA" = 1 ]; then
  NODE_OPTIONS="${{NODE_OPTIONS:+$NODE_OPTIONS }}--use-system-ca"
  export NODE_OPTIONS
fi

# ---- 4) 先验证这份凭据在该端点可用（免得装完才发现 401）
if [ "$NODE_BIN" != node ] || command -v node >/dev/null 2>&1; then
  OCTOP_URL="$HOOK_URL" OCTOP_TOKEN="$TOKEN" \\
  "$NODE_BIN" --input-type=module -e '
const cfg = {{ url: process.env.OCTOP_URL, token: process.env.OCTOP_TOKEN }};
const headers = {{ "Content-Type": "application/json", Accept: "application/json, text/event-stream",
  Authorization: `Bearer ${{cfg.token}}` }};
try {{
  const r = await fetch(cfg.url, {{ method: "POST", headers, signal: AbortSignal.timeout(8000), body: JSON.stringify({{ jsonrpc: "2.0", id: 1, method: "tools/list" }}) }});
  console.log(`  · 端点自检（hook 直连）：HTTP ${{r.status}}${{r.status === 200 ? "" : "（凭据或地址不对，请检查）"}}`);
}} catch (e) {{
  console.log(`  · 端点自检失败：${{e}}（安装仍继续，请自行确认地址）`);
}}
' 2>/dev/null || true
fi

# ---- 5) 各终端各自安装 hook 脚本 / 插件 + 合并其配置
OCTOP_URL="$URL" OCTOP_HOOK_URL="$HOOK_URL" OCTOP_TOKEN="$TOKEN" \\
OCTOP_SERVER_NAME='{_server_name(mcp_url)}' \\
OCTOP_TERMINALS="$TERMINALS" \\
OCTOP_PROJECT_DIR="$PROJECT_DIR" \\
{_sh_payload()}
python3 - <<'OCTOP_PY'
{_MERGE_PY}
OCTOP_PY

echo "  · 重开终端/IDE（Kiro 重载 hooks；Codex 首次需在 codex 里信任该 hook；DSH 重启后加载插件）后生效"
"""


def render_uninstall_script(*, terminals: str = "", project: str = "") -> str:
    """Render the interactive uninstaller (counterpart of ``render_setup_script``).

    No token / agent prompts — only chooses which terminals to scrub (and whether to scrub
    the global install or one project's registrations). Safe to re-run; leaves non-octop
    hooks and MCP servers alone.

    ``project`` is the **prefill** for a project-scoped uninstall (the interactive default);
    non-interactive runs read ``OCTOP_PROJECT_DIR`` (an explicitly empty value = global).
    """
    terminals_literal = _sh_single_quote(terminals) if terminals else "''"
    project_literal = _sh_single_quote(project) if project else "''"
    return f"""#!/bin/sh
# octop memory — 卸载本地终端接入（与 /mcp/memory/setup 相对；可重复执行）
set -eu

DEFAULT_TERMINALS={terminals_literal}
DEFAULT_PROJECT={project_literal}

{_sh_detection(uninstall=True)}

echo "octop memory 卸载"
echo "检测到："
{_sh_menu(uninstall=True)}

HAS_TTY=0
if (true </dev/tty) 2>/dev/null; then HAS_TTY=1; fi

TERMINALS="${{OCTOP_TERMINALS:-$DEFAULT_TERMINALS}}"
if [ -z "$TERMINALS" ] && [ "$HAS_TTY" = 1 ]; then
  _picked=''
  if command -v python3 >/dev/null 2>&1; then
    set --
{_sh_choices()}
    _picked="$(python3 - "$@" 2>/dev/null <<'OCTOP_SELECT'
{_SELECT_PY}
OCTOP_SELECT
)" || _picked=''
  fi
  if [ -n "$_picked" ]; then
    TERMINALS="$_picked"
  else
    _attempt=0
    while [ -z "$TERMINALS" ] && [ "$_attempt" -lt 3 ]; do
      _attempt=$((_attempt + 1))
      printf '要卸载哪些？(可多选：1,2 / 1 3 / 12 / a=全部，回车=全部检测到的): ' > /dev/tty
      read -r _pick < /dev/tty || _pick=''
      _chosen=''
      case "$_pick" in
        ''|a|A|all|ALL|全部) _chosen="$DETECTED" ;;
        *)
          for _n in $(printf '%s' "$_pick" | tr ',' ' '); do
            case "$_n" in
              [0-9][0-9]*) _items="$(printf '%s' "$_n" | fold -w1 | tr '\\n' ' ')" ;;
              *) _items="$_n" ;;
            esac
            for _i in $_items; do
              case "$_i" in
{_sh_remove_cases()}
                *) _add='' ;;
              esac
              if [ -z "$_add" ]; then
                echo "  ? 已忽略：${{_i}}" >&2
              else
                case ",$_chosen," in *",$_add,"*) ;; *) _chosen="$_chosen,$_add" ;; esac
              fi
            done
          done
          ;;
      esac
      TERMINALS="$(printf '%s' "$_chosen" | sed 's/^,//')"
      [ -n "$TERMINALS" ] || echo "  ! 没有选中任何终端，请重选" >&2
    done
  fi
fi

[ -n "$TERMINALS" ] || {{ echo "没有可卸载的终端：非交互请设 OCTOP_TERMINALS=cursor" >&2; exit 1; }}

# ---- 卸载范围：全局（默认）还是只清某个项目里的注册
# ?project= 预填只在**交互式**生效（变成默认答案）；非交互只认 OCTOP_PROJECT_DIR。
if [ "${{OCTOP_PROJECT_DIR+x}}" = x ]; then
  PROJECT_DIR="$OCTOP_PROJECT_DIR"
else
  PROJECT_DIR=''
fi
if [ -z "$PROJECT_DIR" ] && [ "$HAS_TTY" = 1 ]; then
  echo "卸载范围："
  echo "  1) 全局（默认）"
  echo "  2) 只清某个项目里的注册（用户目录里的脚本保留）"
  _default_scope=1
  if [ -n "$DEFAULT_PROJECT" ]; then _default_scope=2; fi
  printf '选择 [1/2]（默认 %s）: ' "$_default_scope" > /dev/tty
  read -r _scope < /dev/tty || _scope=''
  if [ -z "$_scope" ]; then _scope="$_default_scope"; fi
  case "$_scope" in
    2|p|P|project|项目)
      if [ -n "$DEFAULT_PROJECT" ]; then
        printf '项目根目录 [%s]: ' "$DEFAULT_PROJECT" > /dev/tty
        read -r PROJECT_DIR < /dev/tty || PROJECT_DIR=''
        if [ -z "$PROJECT_DIR" ]; then PROJECT_DIR="$DEFAULT_PROJECT"; fi
      else
        printf '项目根目录: ' > /dev/tty
        read -r PROJECT_DIR < /dev/tty || PROJECT_DIR=''
      fi
      if [ -z "$PROJECT_DIR" ]; then
        echo "  ! 项目根目录不能为空" >&2
        exit 1
      fi
      ;;
  esac
fi
if [ -n "$PROJECT_DIR" ]; then
  case "$PROJECT_DIR" in
    "~") PROJECT_DIR="$HOME" ;;
    "~/"*) PROJECT_DIR="$HOME/${{PROJECT_DIR#\\~/}}" ;;
  esac
  if [ ! -d "$PROJECT_DIR" ]; then
    echo "  ! 项目目录不存在（或不是目录）：$PROJECT_DIR" >&2
    exit 1
  fi
  PROJECT_DIR="$(cd "$PROJECT_DIR" && pwd -P)"
  if [ ! -w "$PROJECT_DIR" ]; then
    echo "  ! 项目目录不可写：$PROJECT_DIR" >&2
    exit 1
  fi
  echo "  · 卸载范围：项目级 → ${{PROJECT_DIR}}（用户目录里的 hook 脚本保留）"
fi
export OCTOP_PROJECT_DIR="$PROJECT_DIR"

command -v python3 >/dev/null 2>&1 || {{ echo "  ! 未找到 python3" >&2; exit 1; }}

{_sh_payload()}
OCTOP_TERMINALS="$TERMINALS" \\
OCTOP_PROJECT_DIR="$PROJECT_DIR" \\
python3 - <<'OCTOP_PY'
{_UNINSTALL_PY}
OCTOP_PY
"""


_PS_SELF_CHECK_JS = r"""
const cfg = { url: process.env.OCTOP_CHECK_URL, token: process.env.OCTOP_CHECK_TOKEN };
const headers = { "Content-Type": "application/json", Accept: "application/json, text/event-stream",
  Authorization: `Bearer ${cfg.token}` };
try {
  const r = await fetch(cfg.url, { method: "POST", headers, signal: AbortSignal.timeout(8000), body: JSON.stringify({ jsonrpc: "2.0", id: 1, method: "tools/list" }) });
  console.log(`  · 端点自检（hook 直连）：HTTP ${r.status}${r.status === 200 ? "" : "（凭据或地址不对，请检查）"}`);
} catch (e) {
  console.log(`  · 端点自检失败：${e}（安装仍继续，请自行确认地址）`);
}
""".strip()
"""Windows 安装器的端点自检脚本（与 sh 安装器同一段，环境变量名不同以免和合并逻辑抢）。"""


_SETUP_PS_TEMPLATE = r"""# octop memory — Windows 终端接入（hooks 发往 __HOOK_URL_TEXT__；可重复执行）
#   用法（PowerShell）：irm "<octop>/mcp/memory/setup?os=windows" | iex
#   非交互（CI/批量）：先设 $env:OCTOP_MEMORY_TOKEN / $env:OCTOP_TERMINALS
#
# 与 POSIX 安装器共用同一套终端宿主和同一份「合并配置」python 程序；差别只在两处：
#   * 交互走 PowerShell 的 Read-Host（Windows 没有 POSIX 的终端控制这套做法）；
#   * 默认生成 .cmd 包装脚本，CodeBuddy CLI 固定使用 Git Bash 执行 .sh。
if ($PSVersionTable.PSVersion.Major -lt 5) { throw '需要 PowerShell 5.1 或更高版本' }
& {
  $ErrorActionPreference = 'Stop'

  $URL = __URL_LITERAL__
  $HOOK_URL = __HOOK_URL_LITERAL__
  $DEFAULT_TOKEN = __DEFAULT_TOKEN_LITERAL__
  $DEFAULT_TERMINALS = __DEFAULT_TERMINALS_LITERAL__
  $DEFAULT_PROJECT = __DEFAULT_PROJECT_LITERAL__


  $interactive = $true
  try { $interactive = -not [Console]::IsInputRedirected } catch { $interactive = $true }

  function Test-Terminal([string]$Name) {
    return [bool](Get-Command $Name -ErrorAction SilentlyContinue)
  }

  function Read-Secret([string]$Prompt) {
    $secure = Read-Host $Prompt -AsSecureString
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try { return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr) }
    finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr) }
  }

  # ---- 1) 检测本机装了哪些终端（配置目录或命令任一命中）
__SLOTS__
  $detected = @()
  foreach ($key in 1..$slotName.Count) { if ($slotDetected[$key]) { $detected += $slotName[$key] } }
  if ($detected.Count -eq 0) { $detected = @('claude-code') }

  Write-Host "octop memory 接入 → $URL"
  Write-Host '检测到：'
  foreach ($key in 1..$slotName.Count) {
    if ($slotDetected[$key]) { Write-Host ("  {0}) {1}" -f $key, $slotHint[$key]) }
  }

  # One credential is installed into one terminal.
  $terminals = $env:OCTOP_TERMINALS
  if (-not $terminals) { $terminals = $DEFAULT_TERMINALS }
  if (-not $terminals -and $interactive) {
    $pick = Read-Host "请选择一个终端（名称或编号，默认 $($detected[0])）"
    if (-not $pick) { $terminals = $detected[0] }
    elseif ($pick -match '^[0-9]+$' -and $slotName.ContainsKey([int]$pick)) { $terminals = $slotName[[int]$pick] }
    else { $terminals = $pick }
  }
  if ($terminals -cnotin $slotName.Values) {
    throw '每枚 token 只安装到一个终端，请用 --terminals 指定一个终端名称。'
  }

  # ---- 2.5) 安装范围：全局（默认）还是只装到某个项目
  # 项目级只在项目里写「注册」（hooks 命令 / MCP 条目）；hook 脚本与 config.json（含 token）
  # 始终留在本机用户目录。Kiro 的 MCP 条目自带凭据、DSH 没有项目级配置，这两个在项目模式
  # 会被跳过（见合并脚本里的提示）。
  # ?project= 预填只在**交互式**生效（变成默认答案）；非交互只认 OCTOP_PROJECT_DIR。
  # 显式设置（哪怕是空串）就以环境变量为准：空串 = 强制全局，不再交互提问。
  $projectSet = $null -ne $env:OCTOP_PROJECT_DIR
  $projectDir = ''
  if ($projectSet) { $projectDir = $env:OCTOP_PROJECT_DIR }
  if (-not $projectSet -and $interactive) {
    Write-Host '安装范围：'
    Write-Host '  1) 全局（所有项目生效，默认）'
    Write-Host '  2) 只装到某个项目（项目里只写注册；脚本和凭据留在本机）'
    $defaultScope = '1'
    if ($DEFAULT_PROJECT) { $defaultScope = '2' }
    $scope = Read-Host "选择 [1/2]（回车=$defaultScope）"
    if (-not $scope) { $scope = $defaultScope }
    if ($scope -in @('2', 'p', 'P', 'project', '项目')) {
      $defaultProject = $DEFAULT_PROJECT
      if (-not $defaultProject) { $defaultProject = (Get-Location).Path }
      $projectDir = Read-Host "项目根目录 [$defaultProject]"
      if (-not $projectDir) { $projectDir = $defaultProject }
    }
  }
  if ($projectDir) {
    if ($projectDir -eq '~' -or $projectDir -eq '~/' -or $projectDir -eq '~\') { $projectDir = $HOME }
    elseif ($projectDir -match '^~[\\/]') { $projectDir = Join-Path $HOME $projectDir.Substring(2) }
    if (-not (Test-Path -LiteralPath $projectDir -PathType Container)) { throw "项目目录不存在（或不是目录）：$projectDir" }
    $projectDir = (Resolve-Path -LiteralPath $projectDir).Path
    $probe = Join-Path $projectDir ('.octop-write-probe-' + [guid]::NewGuid().ToString('N'))
    try {
      [System.IO.File]::WriteAllText($probe, '')
      Remove-Item -LiteralPath $probe -Force
    }
    catch { throw "项目目录不可写：$projectDir" }
    Write-Host "  · 安装范围：项目级 → $projectDir"
    Write-Host '      · 项目里只写注册（hooks 命令 / MCP 条目）；hook 脚本与 token 留在本机用户目录'
    Write-Host '      · 不入仓库：Claude Code 走 ~\.claude.json 的 local scope 与 .claude\settings.local.json'
    Write-Host '      · Codex / Cursor / CodeBuddy 的项目文件里只有命令（不含凭据）'
    Write-Host '      · 跳过：Kiro 的 .kiro\settings\mcp.json（含凭据）、DSH（没有项目级配置）'
    if (-not (Test-Path -LiteralPath (Join-Path $projectDir '.git'))) {
      Write-Host '      · 提示：不是 git 仓库根目录（项目级配置仍可用，只是不会进版本库）'
    }
  }

  # ---- 3) 凭据：接入端专用 MCP token（omcp_…），条目与 hooks 共用同一份
  $localNote = ''
  $isLocal = @('127.0.0.1', 'localhost') -contains ([Uri]$HOOK_URL).Host
  if ($isLocal) { $localNote = '（本机实例）' }
  $token = $env:OCTOP_MEMORY_TOKEN
  if (-not $token -and $DEFAULT_TOKEN) {
    $token = $DEFAULT_TOKEN
    Write-Host '  · token：用安装链接预填的值（个人 MCP token）'
  }
  if (-not $token -and $interactive) {
    $token = Read-Secret '此终端专用的 MCP token（omcp_…，不回显）: '
  }
  if (-not $token) { throw '缺少 MCP token：非交互运行时请先设 $env:OCTOP_MEMORY_TOKEN=<omcp_…>' }
  Write-Host "  · hook 直连：$HOOK_URL$localNote"
  if ($terminals -ne 'codebuddy') {
    Write-Host "  · 客户端 MCP 条目：$URL（只用 Authorization: Bearer <MCP token>）"
  }

  # ---- 4) 解析 node 绝对路径（hook 由终端派生，非 login shell 里没有 PATH 上的 node）
  $nodeBin = $env:OCTOP_NODE
  if (-not $nodeBin) {
    $nodeCmd = Get-Command node -ErrorAction SilentlyContinue
    if ($nodeCmd) { $nodeBin = $nodeCmd.Source }
  }
  if (-not $nodeBin) {
    $candidates = @()
    if ($env:ProgramFiles) { $candidates += (Join-Path $env:ProgramFiles 'nodejs\node.exe') }
    if (${env:ProgramFiles(x86)}) { $candidates += (Join-Path ${env:ProgramFiles(x86)} 'nodejs\node.exe') }
    if ($env:LOCALAPPDATA) { $candidates += (Join-Path $env:LOCALAPPDATA 'Programs\nodejs\node.exe') }
    foreach ($cand in $candidates) {
      if (-not $nodeBin -and (Test-Path $cand)) { $nodeBin = $cand }
    }
  }
  if (-not $nodeBin) {
    $nodeBin = 'node'
    Write-Host '  ! 未找到 node：hook 需要它，请先安装 Node.js' -ForegroundColor Yellow
  }
  else { Write-Host "  · node: $nodeBin" }

  # 合并配置要用 python3；Windows 上常见的命令是 py -3 / python
  $python = $null
  foreach ($spec in @('py -3', 'python', 'python3')) {
    $parts = $spec.Split(' ')
    $exe = Get-Command $parts[0] -ErrorAction SilentlyContinue
    if (-not $exe) { continue }
    $pre = @()
    if ($parts.Count -gt 1) { $pre = $parts[1..($parts.Count - 1)] }
    & $exe.Source @pre -c 'import sys; raise SystemExit(0)' 2>$null
    if ($LASTEXITCODE -eq 0) { $python = @($exe.Source) + $pre; break }
  }
  if (-not $python) { throw '未找到 python3：无法合并终端配置（安装 Python 3 时请勾选 Add python.exe to PATH）' }

  # Node 22.15+ 的 --use-system-ca 读系统证书库：hook 的 fetch 走企业根证书时需要它
  $useSystemCa = 0
  $nodeOk = $false
  if ($nodeBin) { $nodeOk = (Test-Path $nodeBin) -or [bool](Get-Command $nodeBin -ErrorAction SilentlyContinue) }
  if ($nodeOk) {
    try {
      & $nodeBin --use-system-ca -e 'process.exit(0)' 2>$null
      if ($LASTEXITCODE -eq 0) {
        $useSystemCa = 1
        Write-Host '  · node 使用系统证书库（--use-system-ca）'
      }
      else {
        Write-Host '  ! 当前 node 不支持 --use-system-ca（需要 22.15+）：企业根证书下 hook 的 fetch 可能失败' -ForegroundColor Yellow
      }
    }
    catch { Write-Host '  ! node 无法执行：跳过端点自检，hook 可能跑不起来' -ForegroundColor Yellow }
  }

  # ---- 5) 端点自检（warn-only）：先确认这份 token 在该端点可用，免得装完才发现 401
  if ($nodeOk) {
    $env:OCTOP_CHECK_URL = $HOOK_URL
    $env:OCTOP_CHECK_TOKEN = $token
    $check = @'
__SELF_CHECK_JS__
'@
    try { & $nodeBin --input-type=module -e $check } catch { }
  }

  # ---- 6) 各终端安装 hook / 插件 + 合并配置（调用与 sh 安装器同一份 python 程序）
  $payload = @{
    OCTOP_URL = $URL
    OCTOP_HOOK_URL = $HOOK_URL
    OCTOP_TOKEN = $token
    OCTOP_SERVER_NAME = __SERVER_NAME_LITERAL__
    OCTOP_TERMINALS = $terminals
    OCTOP_PROJECT_DIR = [string]$projectDir
__PAYLOAD__
    OCTOP_NODE = $nodeBin
    OCTOP_USE_SYSTEM_CA = [string]$useSystemCa
    OCTOP_HOOK_WRAPPER = 'cmd'
  }
  $envFile = [System.IO.Path]::GetTempFileName()
  $mergeFile = [System.IO.Path]::GetTempFileName()
  try {
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($envFile, ($payload | ConvertTo-Json -Compress), $utf8)
    $merge = @'
__MERGE_PY__
'@
    [System.IO.File]::WriteAllText($mergeFile, $merge, $utf8)
    $env:OCTOP_ENV_FILE = $envFile
    $pyArgs = @()
    if ($python.Count -gt 1) { $pyArgs = $python[1..($python.Count - 1)] }
    $pythonExe = $python[0]
    & $pythonExe @pyArgs $mergeFile
    if ($LASTEXITCODE -ne 0) { throw "配置合并失败（python 退出码 $LASTEXITCODE）" }
  }
  finally {
    Remove-Item -LiteralPath $envFile -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $mergeFile -ErrorAction SilentlyContinue
  }
  # 别把安装器的临时环境变量留在当前 PowerShell 会话里
  Remove-Item Env:OCTOP_ENV_FILE -ErrorAction SilentlyContinue
  Remove-Item Env:OCTOP_CHECK_URL, Env:OCTOP_CHECK_TOKEN -ErrorAction SilentlyContinue

  Write-Host '  · 重开终端/IDE（Kiro 重载 hooks；Codex 首次需在 codex 里信任该 hook；DSH 重启后加载插件）后生效'
}
"""


def render_setup_ps1(
    *,
    mcp_url: str,
    hook_url: str = "",
    agent_id: str = "",
    terminals: str = "",
    default_token: str = "",
    project: str = "",
) -> str:
    """Render the Windows (PowerShell) installer — counterpart of ``render_setup_script``.

    Entry point is ``irm "<octop>/mcp/memory/setup?os=windows" | iex``. The terminals,
    hook roles and the "merge config" python program are the same as the POSIX installer;
    what Windows adds is:

    * interaction through ``Read-Host`` (no ``/dev/tty`` / ``stty``);
    * command wrappers use ``.cmd`` by default and Git Bash for CodeBuddy;
    * config + manifests passed through a temp JSON (``OCTOP_ENV_FILE``) — the Windows
      environment block has a hard length limit.

    ``default_token`` / ``project`` keep the same "optional prefill" meaning as in
    ``render_setup_script``; non-interactive runs read ``OCTOP_PROJECT_DIR``.

    ``agent_id`` is accepted for backwards compatibility and **ignored** — the MCP token is
    bound to one expert, so the installer writes no expert id and no ``X-Octop-Agent-Id``.
    """
    hook_url = hook_url or mcp_url
    replacements = {
        "__URL_LITERAL__": _ps_single_quote(mcp_url),
        "__HOOK_URL_LITERAL__": _ps_single_quote(hook_url),
        "__HOOK_URL_TEXT__": hook_url,
        "__DEFAULT_TOKEN_LITERAL__": _ps_single_quote(default_token) if default_token else "''",
        "__DEFAULT_PROJECT_LITERAL__": _ps_single_quote(project) if project else "''",
        "__DEFAULT_TERMINALS_LITERAL__": _ps_single_quote(terminals) if terminals else "''",
        "__SLOTS__": _ps_slots(uninstall=False),
        "__PAYLOAD__": _ps_payload(),
        "__SERVER_NAME_LITERAL__": _ps_single_quote(_server_name(mcp_url)),
        "__SELF_CHECK_JS__": _PS_SELF_CHECK_JS,
        "__MERGE_PY__": _MERGE_PY,
    }
    script = _SETUP_PS_TEMPLATE
    for placeholder, value in replacements.items():
        script = script.replace(placeholder, value)
    return script


_UNINSTALL_PS_TEMPLATE = r"""# octop memory — Windows 卸载本地终端接入（与 /mcp/memory/setup 相对；可重复执行）
#   用法（PowerShell）：irm "<octop>/mcp/memory/uninstall?os=windows" | iex
#   非交互：先设 $env:OCTOP_TERMINALS=cursor
if ($PSVersionTable.PSVersion.Major -lt 5) { throw '需要 PowerShell 5.1 或更高版本' }
& {
  $ErrorActionPreference = 'Stop'

  $DEFAULT_TERMINALS = __DEFAULT_TERMINALS_LITERAL__
  $DEFAULT_PROJECT = __DEFAULT_PROJECT_LITERAL__

  $interactive = $true
  try { $interactive = -not [Console]::IsInputRedirected } catch { $interactive = $true }

  function Test-Terminal([string]$Name) {
    return [bool](Get-Command $Name -ErrorAction SilentlyContinue)
  }

__SLOTS__
  $detected = @()
  foreach ($key in 1..$slotName.Count) { if ($slotDetected[$key]) { $detected += $slotName[$key] } }
  if ($detected.Count -eq 0) { $detected = @('cursor') }

  Write-Host 'octop memory 卸载'
  Write-Host '检测到：'
  foreach ($key in 1..$slotName.Count) {
    if ($slotDetected[$key]) { Write-Host ("  {0}) {1}" -f $key, $slotHint[$key]) }
  }

  $terminals = $env:OCTOP_TERMINALS
  if (-not $terminals) { $terminals = $DEFAULT_TERMINALS }
  if (-not $terminals -and $interactive) {
    $attempt = 0
    while (-not $terminals -and $attempt -lt 3) {
      $attempt++
      $pick = Read-Host '要卸载哪些？(可多选：1,2 / 1 3 / 12 / a=全部，回车=全部检测到的)'
      $chosen = @()
      if (-not $pick -or $pick -match '^(?i)(a|all|全部)$') {
        $chosen = @($detected)
      }
      else {
        $tokens = @()
        foreach ($token in ($pick -replace '[,\s]+', ' ').Split(' ')) {
          if (-not $token) { continue }
          if ($token -match '^[0-9]{2,}$') {
            foreach ($char in $token.ToCharArray()) { $tokens += [string]$char }
          }
          else { $tokens += $token }
        }
        foreach ($token in $tokens) {
          $index = 0
          if (-not [int]::TryParse($token, [ref]$index) -or -not $slotDetected[$index]) {
            Write-Host "  ? 已忽略：$token"
            continue
          }
          $name = $slotName[$index]
          if ($chosen -notcontains $name) { $chosen += $name }
        }
      }
      if ($chosen.Count -gt 0) { $terminals = ($chosen -join ',') }
      else { Write-Host '  ! 没有选中任何终端，请重选（a=全部）' -ForegroundColor Yellow }
    }
  }
  if (-not $terminals) { throw '没有可卸载的终端：非交互请先设 $env:OCTOP_TERMINALS=cursor' }

  # ---- 卸载范围：全局（默认）还是只清某个项目里的注册
  # ?project= 预填只在**交互式**生效（变成默认答案）；非交互只认 OCTOP_PROJECT_DIR。
  # 显式设置（哪怕是空串）就以环境变量为准：空串 = 全局，不再交互提问。
  $projectSet = $null -ne $env:OCTOP_PROJECT_DIR
  $projectDir = ''
  if ($projectSet) { $projectDir = $env:OCTOP_PROJECT_DIR }
  if (-not $projectSet -and $interactive) {
    Write-Host '卸载范围：'
    Write-Host '  1) 全局（默认）'
    Write-Host '  2) 只清某个项目里的注册（用户目录里的脚本保留）'
    $defaultScope = '1'
    if ($DEFAULT_PROJECT) { $defaultScope = '2' }
    $scope = Read-Host "选择 [1/2]（回车=$defaultScope）"
    if (-not $scope) { $scope = $defaultScope }
    if ($scope -in @('2', 'p', 'P', 'project', '项目')) {
      $defaultProject = $DEFAULT_PROJECT
      if (-not $defaultProject) { $defaultProject = (Get-Location).Path }
      $projectDir = Read-Host "项目根目录 [$defaultProject]"
      if (-not $projectDir) { $projectDir = $defaultProject }
    }
  }
  if ($projectDir) {
    if ($projectDir -eq '~' -or $projectDir -eq '~/' -or $projectDir -eq '~\') { $projectDir = $HOME }
    elseif ($projectDir -match '^~[\\/]') { $projectDir = Join-Path $HOME $projectDir.Substring(2) }
    if (-not (Test-Path -LiteralPath $projectDir -PathType Container)) { throw "项目目录不存在（或不是目录）：$projectDir" }
    $projectDir = (Resolve-Path -LiteralPath $projectDir).Path
    Write-Host "  · 卸载范围：项目级 → $projectDir（用户目录里的 hook 脚本保留）"
  }

  $python = $null
  foreach ($spec in @('py -3', 'python', 'python3')) {
    $parts = $spec.Split(' ')
    $exe = Get-Command $parts[0] -ErrorAction SilentlyContinue
    if (-not $exe) { continue }
    $pre = @()
    if ($parts.Count -gt 1) { $pre = $parts[1..($parts.Count - 1)] }
    & $exe.Source @pre -c 'import sys; raise SystemExit(0)' 2>$null
    if ($LASTEXITCODE -eq 0) { $python = @($exe.Source) + $pre; break }
  }
  if (-not $python) { throw '未找到 python3：无法清理终端配置' }

  $payload = @{
    OCTOP_TERMINALS = $terminals
    OCTOP_PROJECT_DIR = [string]$projectDir
__PAYLOAD__
  }
  $envFile = [System.IO.Path]::GetTempFileName()
  $scriptFile = [System.IO.Path]::GetTempFileName()
  try {
    $utf8 = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllText($envFile, ($payload | ConvertTo-Json -Compress), $utf8)
    $code = @'
__UNINSTALL_PY__
'@
    [System.IO.File]::WriteAllText($scriptFile, $code, $utf8)
    $env:OCTOP_ENV_FILE = $envFile
    $pyArgs = @()
    if ($python.Count -gt 1) { $pyArgs = $python[1..($python.Count - 1)] }
    $pythonExe = $python[0]
    & $pythonExe @pyArgs $scriptFile
    if ($LASTEXITCODE -ne 0) { throw "卸载失败（python 退出码 $LASTEXITCODE）" }
  }
  finally {
    Remove-Item -LiteralPath $envFile -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $scriptFile -ErrorAction SilentlyContinue
  }
  Remove-Item Env:OCTOP_ENV_FILE -ErrorAction SilentlyContinue
}
"""


def render_uninstall_ps1(*, terminals: str = "", project: str = "") -> str:
    """Render the Windows uninstaller (counterpart of ``render_uninstall_script``).

    ``project`` is the **prefill** for a project-scoped uninstall; non-interactive runs read
    ``OCTOP_PROJECT_DIR`` (an explicitly empty value = global).
    """
    replacements = {
        "__DEFAULT_TERMINALS_LITERAL__": _ps_single_quote(terminals) if terminals else "''",
        "__DEFAULT_PROJECT_LITERAL__": _ps_single_quote(project) if project else "''",
        "__SLOTS__": _ps_slots(uninstall=True),
        "__PAYLOAD__": _ps_payload(),
        "__UNINSTALL_PY__": _UNINSTALL_PY,
    }
    script = _UNINSTALL_PS_TEMPLATE
    for placeholder, value in replacements.items():
        script = script.replace(placeholder, value)
    return script
