def undo_cursor():
    path = _project(".cursor", "hooks.json") if IN_PROJECT else home / ".cursor" / "hooks.json"
    marker = str(_hooks_target("cursor"))
    cfg = _load(path)
    if cfg is not None:
        hooks = cfg.setdefault("hooks", {})
        changed = False
        for event in list(hooks):
            entries = hooks.get(event) or []
            kept = [entry for entry in entries if not _mentions_dir(entry, marker)]
            if len(kept) != len(entries):
                changed = True
            if kept:
                hooks[event] = kept
            else:
                hooks.pop(event, None)
                changed = True
        if changed:
            cfg["hooks"] = hooks
            _dump(path, cfg)
            print(f"  ✓ 已从 Cursor hooks.json 去掉 octop hooks → {path}")
        else:
            print(f"  · Cursor hooks.json 无 octop hooks → {path}")
    else:
        print(f"  · Cursor hooks.json 不存在 → {path}")
    _remove_owned(_hooks_target("cursor"), "cursor", "Cursor hooks 目录")
    if IN_PROJECT:
        return
    # setup 不为 Cursor 写 MCP，但检索常靠 ~/.cursor/mcp.json 里的 octop-memory*
    _strip_mcp(home / ".cursor" / "mcp.json")
