def _strip_claude_settings(settings):
    """清掉 settings 里我们写的 hook 条目（返回是否有改动）。"""
    st = _load(settings)
    if st is None:
        return False
    hooks = st.setdefault("hooks", {})
    changed = False
    for event in list(hooks):
        kept = [
            group
            for group in (hooks.get(event) or [])
            if not any(_is_our_handler(h) for h in _handlers_of(group))
        ]
        if len(kept) != len(hooks.get(event) or []):
            changed = True
        if kept:
            hooks[event] = kept
        else:
            hooks.pop(event, None)
            changed = True
    if changed:
        _dump(settings, st)
        print(f"  ✓ 已从 Claude Code settings 去掉 octop hooks → {settings}")
    else:
        print(f"  · Claude Code settings 无 octop hooks → {settings}")
    return changed


def _strip_mcp_local():
    """去掉 Claude Code local scope（``~/.claude.json`` 的 projects[<项目>]）里的 octop 条目。"""
    key = os.path.realpath(str(PROJECT_DIR))
    path = home / ".claude.json"
    cfg = _load(path)
    if not isinstance(cfg, dict):
        return
    projects = cfg.get("projects")
    if not isinstance(projects, dict):
        print(f"  · {path} 里没有按项目存的 MCP 条目")
        return
    bucket = projects.get(key)
    servers = bucket.get("mcpServers") if isinstance(bucket, dict) else None
    if not isinstance(servers, dict):
        print(f"  · {path} 的项目 {key} 无 octop-memory* MCP 条目")
        return
    ours = _octop_servers(servers)
    if not ours:
        print(f"  · {path} 的项目 {key} 无 octop-memory* MCP 条目")
        return
    for name in ours:
        servers.pop(name, None)
    if servers:
        bucket["mcpServers"] = servers
    else:
        bucket.pop("mcpServers", None)
    _dump(path, cfg)
    print(f"  ✓ 已移除 Claude Code local scope 的 MCP 服务 {', '.join(ours)}（项目 {key}）")


def undo_claude_code():
    if IN_PROJECT:
        _strip_claude_settings(_project(".claude", "settings.local.json"))
        _strip_mcp_local()
        _remove_owned(_hooks_target("claude-code"), "claude-code", "项目 Claude Code hooks")
        return
    _strip_claude_settings(home / ".claude" / "settings.json")
    _strip_mcp(home / ".claude.json")
    _remove_owned(_hooks_target("claude-code"), "claude-code", "Claude Code hooks 目录")
