def undo_codex():
    path = _project(".codex", "config.toml") if IN_PROJECT else home / ".codex" / "config.toml"
    scripts_dir = _hooks_target("codex")
    hooks_path = path.with_name("hooks.json")
    if hooks_path.exists():
        cfg = _load(hooks_path)
        if cfg is not None:
            hooks = cfg.get("hooks", {})
            removed = False
            for event, groups in list(hooks.items()):
                kept_groups = []
                for group in groups:
                    handlers = group.get("hooks", [])
                    kept_handlers = [hook for hook in handlers if not _codex_owns_hook(hook, scripts_dir)]
                    if kept_handlers == handlers:
                        kept_groups.append(group)
                    elif kept_handlers:
                        kept_groups.append({**group, "hooks": kept_handlers})
                if kept_groups != groups:
                    removed = True
                    if kept_groups:
                        hooks[event] = kept_groups
                    else:
                        del hooks[event]
            if removed:
                _dump(hooks_path, cfg)
    if path.exists():
        text = path.read_text(encoding="utf-8")
        blocks, kept = _toml_blocks(text), []
        managed = set()
        for block in blocks:
            table = _codex_mcp_table(block)
            if table and not table["suffix"] and _codex_mcp_managed(block, scripts_dir):
                managed.add(table["key"].strip("\"'"))
        removed = 0
        for block in blocks:
            header = _codex_table_header(block)
            table = _codex_mcp_table(block)
            if table and table["key"].strip("\"'") in managed:
                removed += 1
                continue
            ours = _codex_owns_hook(block, scripts_dir)
            if ours and header.startswith("[[hooks.") and header.endswith(".hooks]]"):
                event = header[len("[[hooks.") : -len(".hooks]]")]
                if kept and kept[-1][0].strip() == f"[[hooks.{event}]]" and not "".join(kept[-1][1:]).strip():
                    kept.pop()
                removed += 1
                continue
            kept.append(block)
        if removed:
            path.write_text("".join("".join(block) for block in kept), encoding="utf-8")
            print(f"  ✓ 已从 Codex config.toml 去掉本次安装的 Octop hooks 和 MCP 服务 → {path}")
        else:
            print(f"  · Codex config.toml 无 octop hooks → {path}")
    else:
        print(f"  · Codex config.toml 不存在 → {path}")
    _remove_owned(_hooks_target("codex"), "codex", "Codex hooks 目录")
