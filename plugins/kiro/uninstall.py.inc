def undo_kiro():
    hooks_dir = _project(".kiro", "hooks") if IN_PROJECT else _global_root("kiro")
    for name in ("memory-recall-on-start.json", "memory-save-on-stop.json"):
        path = hooks_dir / name
        if path.exists():
            path.unlink()
            print(f"  ✓ 已删除 Kiro hook 文件 → {path}")
        else:
            print(f"  · Kiro hook 文件不存在 → {path}")
    if IN_PROJECT:
        _strip_mcp(_project(".kiro", "settings", "mcp.json"))
        _remove_owned(_hooks_target("kiro"), "kiro", "项目 Kiro hooks")
        return
    _strip_mcp(home / ".kiro" / "settings" / "mcp.json")
    _remove_owned(_hooks_target("kiro"), "kiro", "Kiro hooks 目录")
