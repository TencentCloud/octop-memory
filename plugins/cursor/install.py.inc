def _cursor_global_hooks_present():
    cfg = _load(home / ".cursor" / "hooks.json")
    return cfg is not None and _mentions_dir(cfg, _global_root("cursor"))


_CURSOR_HOOKS = _turn_hooks("cursor")


def _cursor_upsert(path, scripts_dir=None):
    """把两条 hook 挂进 ``~/.cursor/hooks.json``（幂等，其它事件与别人的 hook 一律保留）。"""
    cfg = _load(path)
    if cfg is None:
        return
    scripts_dir = scripts_dir or _global_root("cursor")
    cfg.setdefault("version", 1)
    hooks = cfg.setdefault("hooks", {})
    for event, script in _CURSOR_HOOKS:
        entries = [
            entry for entry in hooks.get(event) or [] if not _mentions_dir(entry, scripts_dir)
        ]
        entries.append({"command": hook_command(f"{scripts_dir}/cursor/{script}.mjs")})
        hooks[event] = entries
    _dump(path, cfg)


def do_cursor():
    """Cursor：hook 写在 ``~/.cursor/hooks.json``（``{"version":1,"hooks":{<event>:[{command}]}}``）。"""
    scripts_dir = _hooks_target("cursor")
    _install_hooks(scripts_dir, "cursor")
    hooks = _project(".cursor", "hooks.json") if IN_PROJECT else home / ".cursor" / "hooks.json"
    _cursor_upsert(hooks, scripts_dir)
    print(f"  ✓ Cursor hooks（beforeSubmitPrompt → 召回；stop → 上报）→ {hooks}")
    print("      · Cursor 的 MCP 服务由它自己的配置管理，这里不动")
    if IN_PROJECT:
        print("      · 项目级 hooks 需要 Cursor 版本支持 .cursor/hooks.json；没生效就改用全局安装")
        _warn_global_also_installed("cursor", _cursor_global_hooks_present)
