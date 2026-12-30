def _claude_code_global_hooks_present():
    settings = _load(home / ".claude" / "settings.json") or {}
    return any(
        _is_our_group(entry)
        for entries in (settings.get("hooks") or {}).values()
        for entry in (entries or [])
    )


def _claude_hooks(hooks_dir):
    """Claude Code 的两条 command hook。

    - ``UserPromptSubmit`` → 召回脚本：**该事件不支持 ``mcp_tool``**（实测 2.1.263 静默跳过），
      所以用 command hook 跑脚本，脚本直接调 MCP ``memory_search``，stdout 被注入上下文。
    - ``Stop`` → 上报脚本：``Stop`` 触发时本轮还没落盘，脚本会**后台脱离**、等几秒再读
      transcript（见脚本头注释），hook 本身立即返回，不给每轮加延迟。
      ``SessionEnd`` 不能用：那里没有 MCP 客户端上下文（``mcp_tool hooks are not available
      for the 'SessionEnd' hook event``）。
    """
    search = {"type": "command", "command": hook_command(f"{hooks_dir}/claude-code/user-prompt-recall.mjs")}
    stop = {"type": "command", "command": hook_command(f"{hooks_dir}/claude-code/stop-capture.mjs")}
    # Claude Code 的 settings 校验要求事件下是 **matcher 组**，每组再套 ``hooks`` 数组
    # （``claude doctor`` 对「事件直接挂 handler」的简写形态报
    # `Hook matcher "hooks" must be an array of hook entries` 并静默忽略）。
    # 我们的 hook 对所有调用都生效，matcher 省略即可。
    before, after = TURN_EVENTS["claude-code"]
    return {
        before: [{"hooks": [search]}],
        after: [{"hooks": [stop]}],
    }


def _is_our_group(entry):
    """这个 hook 条目是不是我们写的（任一 handler 命中就算）。"""
    return any(_is_our_handler(handler) for handler in _handlers_of(entry))


def _upsert_groups(settings, event, groups):
    """Drop earlier entries that are ours (either形态), keep every other hook, add ours."""
    hooks = settings.setdefault("hooks", {})
    kept = [entry for entry in (hooks.get(event) or []) if not _is_our_group(entry)]
    hooks[event] = kept + list(groups)


def _merge_mcp_local(project):
    """Claude Code 的 local scope：``~/.claude.json`` 里按项目路径存 MCP 条目（不进仓库）。"""
    key = os.path.realpath(str(project))
    path = home / ".claude.json"
    cfg = _load(path)
    if cfg is None:
        return
    projects = cfg.get("projects")
    if not isinstance(projects, dict):
        projects = cfg["projects"] = {}
    bucket = projects.get(key)
    if not isinstance(bucket, dict):
        bucket = projects[key] = {}
    servers = bucket.get("mcpServers")
    if not isinstance(servers, dict):
        servers = bucket["mcpServers"] = {}
    entry = _entry()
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
            print(f"  ✓ MCP 服务 {reused}（local scope 已存在，已更新为本轮 token）→ {path}")
        else:
            _restrict(path)
            print(f"  ✓ MCP 服务 {reused}（local scope 已有且端点/凭据一致，复用）→ {path}")
        return
    if ours:
        print(f"  · 项目 {key} 已有别的 octop 服务：{', '.join(ours)}（端点不同，保持原样）")
        return
    servers[NAME] = entry
    _dump(path, cfg, private=True)
    print(f"  ✓ MCP 服务 {NAME}（Claude Code local scope，项目 {key}）→ {path}")
    print("      · 本机私有、按项目的条目：不进仓库，也不需要 .mcp.json 审批")


def do_claude_code():
    # 两条 hook 都是 command 脚本（召回 / 上报），任何模式都要装脚本 + config.json
    hooks_dir = _hooks_target("claude-code")
    _install_hooks(hooks_dir, "claude-code")
    if IN_PROJECT:
        # MCP 走 Claude 的 local scope（~/.claude.json 里按项目路径存，不进仓库）；
        # hooks 写 settings.local.json（本机私有，不提交），避免没装 octop 的同事
        # 每次提交都被一条指向不存在脚本的 hook 打扰。
        _merge_mcp_local(PROJECT_DIR)
        settings = _project(".claude", "settings.local.json")
        print("  ✓ Claude Code MCP 走 local scope（本机私有、按项目）；hooks → settings.local.json")
        print("      · settings.local.json 需要先信任该工作区，Claude Code 才会读取")
        _warn_global_also_installed("claude-code", _claude_code_global_hooks_present)
    else:
        _merge_mcp(home / ".claude.json")
        settings = home / ".claude" / "settings.json"
    st = _load(settings)
    if st is not None:
        for event, groups in _claude_hooks(hooks_dir).items():
            _upsert_groups(st, event, groups)
        # 早期版本挂过 SessionEnd（mcp_tool 在那里不可用，会持续报错）：清掉我们留下的那条
        _upsert_groups(st, "SessionEnd", [])
        if not st["hooks"].get("SessionEnd"):
            st["hooks"].pop("SessionEnd", None)
        _dump(settings, st)
        print("  ✓ Claude Code hooks（UserPromptSubmit → 召回脚本；Stop → 上报脚本，后台延迟等落盘）")
        print(f"      · → {settings}")
