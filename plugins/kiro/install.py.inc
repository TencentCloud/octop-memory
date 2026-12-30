def _kiro_global_hooks_present():
    return (home / ".kiro" / "hooks" / "memory-recall-on-start.json").exists()


SEARCH_PROMPT = (
    "回答前，先用 memory_search 检索与本轮相关的记忆（query 用用户本次输入，corpus=atom，"
    "max_results=5），把命中内容当作背景；与本次工作无关就忽略，不要重复检索同一个查询。"
)
"""Kiro 的召回提示词——Kiro 不会把 runCommand 的 stdout 注进上下文，只能让模型自己调工具。

上报**没有**对应的提示词：让模型"总结这段会话"只会把复述写进 L0，原始会话要由 hook 脚本
（整段 ``messages.jsonl``）提交，见 ``do_kiro``。
"""


def do_kiro():
    """Kiro 的 hook 只有 runCommand / askAgent 两种动作，没有 mcp_tool。

    因此：

    * 召回（UserPromptSubmit）用**提示词**（``agent``）：Kiro 不会把 runCommand 的 stdout
      注入上下文，只能让模型经 Kiro 的 MCP 客户端调 ``memory_search``；
    * 上报（Stop）**始终用 command hook** 跑脚本，把整段
      ``~/.kiro/sessions/<workspace>/<sessionId>/messages.jsonl`` 提交进 L0 —— Kiro 侧
      最有价值的就是**原始的用户/助手消息**，绝不能让模型自己总结。

    项目级安装跳过 Kiro 的 MCP 条目（``.kiro/settings/mcp.json`` 自带凭据、会随 git 提交）；
    hooks（只有命令、没有凭据）照常写进项目。
    """
    before, after = TURN_EVENTS["kiro"]
    scripts_dir = _hooks_target("kiro")
    if IN_PROJECT:
        hooks_dir = _project(".kiro", "hooks")
        print("  · Kiro 的 MCP 条目（.kiro/settings/mcp.json）含凭据、会随 git 提交：项目模式跳过")
        print("      · 需要 Kiro 的 MCP 就用全局安装（不带 project 的 /mcp/memory/setup）")
        _warn_global_also_installed("kiro", _kiro_global_hooks_present)
    else:
        _merge_mcp(home / ".kiro" / "settings" / "mcp.json", transport="streamable_http")
        hooks_dir = _global_root("kiro")
    _install_hooks(scripts_dir, "kiro")

    recall = hooks_dir / "memory-recall-on-start.json"
    _dump(
        recall,
        {
            "version": "v1",
            "hooks": [
                {
                    "name": f"octop memory ({before})",
                    "trigger": before,
                    "enabled": True,
                    "timeout": 30,
                    "action": {"type": "agent", "prompt": SEARCH_PROMPT},
                }
            ],
        },
    )
    print(f"  ✓ Kiro 召回 hook（agent 提示词）已写入 {recall}")

    save = hooks_dir / "memory-save-on-stop.json"
    action = {"type": "command", "command": hook_command(f"{scripts_dir}/kiro/stop-capture.mjs")}
    _dump(
        save,
        {
            "version": "v1",
            "hooks": [
                {
                    "name": f"octop memory ({after})",
                    "trigger": after,
                    "enabled": True,
                    "timeout": 120,
                    "action": action,
                }
            ],
        },
    )
    print(f"  ✓ Kiro 上报 hook（command 脚本提交整段 messages.jsonl）已写入 {save}")
