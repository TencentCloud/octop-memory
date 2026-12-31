def _codex_global_hooks_present():
    config_dir = home / ".codex"
    return any(
        path.exists() and _codex_owns_hook(path.read_text(encoding="utf-8"), _global_root("codex"))
        for path in (config_dir / "config.toml", config_dir / "hooks.json")
    )


_CODEX_HOOKS = _turn_hooks("codex")


def _toml_string(value):
    return json.dumps(value, ensure_ascii=False)


def _codex_read_only():
    return os.environ.get("OCTOP_CODEX_READ_ONLY") == "1"


def _codex_background_settings(existing):
    import sys

    default = existing.get("codexBackgroundModel", "gpt-6-sol")
    model = os.environ.get("OCTOP_CODEX_BACKGROUND_MODEL", default)
    if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,511}", model):
        raise ValueError("OCTOP_CODEX_BACKGROUND_MODEL must be a valid Codex model ID")
    codex = shutil.which("codex")
    if not codex:
        raise ValueError("codex-background requires the codex CLI on PATH")
    # A GUI hook may have a different PATH. The CLI installer also supplies a
    # stable base interpreter when its own virtual environment is temporary.
    python = os.environ.get("OCTOP_INSTALLER_PYTHON") or sys.executable
    return {
        "codexExtraction": "codex-background",
        "codexBackgroundModel": model,
        "codexBackgroundBin": os.path.abspath(codex),
        "codexBackgroundPython": os.path.abspath(python),
    }


def _codex_hook_commands(scripts_dir):
    return {
        event: hook_command(scripts_dir / "codex" / f"{script}.mjs")
        for event, script in _CODEX_HOOKS
    }


def _codex_upsert_hooks(text, scripts_dir, commands):
    blocks = _toml_blocks(text)
    for event, command in commands.items():
        header = f"[[hooks.{event}.hooks]]"
        if any(
            _codex_table_header(block) == header and _codex_owns_hook(block, scripts_dir)
            for block in blocks
        ):
            continue
        # Append missing groups and keep existing group indexes, which Codex uses for trust.
        text = (
            text.rstrip()
            + f"\n\n[[hooks.{event}]]\n\n{header}\n"
            + f'command = {_toml_string(command)}\ntype = "command"\n'
        ).lstrip("\n")
    return text


def _codex_upsert_json_hooks(path, settings, scripts_dir, commands):
    hooks = settings.setdefault("hooks", {})
    modified = False
    for event, command in commands.items():
        groups = hooks.setdefault(event, [])
        if not _codex_owns_hook(groups, scripts_dir):
            groups.append({"hooks": [{"type": "command", "command": command}]})
            modified = True
    if modified:
        _dump(path, settings)


def _codex_update_mcp(text, scripts_dir, client_extraction):
    blocks = _toml_blocks(text)
    servers = {}
    for block in blocks:
        table = _codex_mcp_table(block)
        if table and not table["suffix"]:
            servers[table["key"].strip("\"'")] = block

    name = next((name for name, block in servers.items() if _codex_mcp_managed(block, scripts_dir)), None)
    if name is None:
        for existing_name, block in servers.items():
            if not existing_name.startswith("octop-memory"):
                continue
            # The endpoint alone does not identify a space. Adopt only a legacy
            # helper already paired with this install's local credential.
            if any(
                line.lstrip().startswith("http_headers_helper")
                and "config.json" in line
                and _codex_mentions_dir(line, scripts_dir)
                for line in block[1:]
            ):
                name = existing_name
                break

    if name is None:
        name = "octop-memory"
        index = 2
        while name in servers:
            name = f"octop-memory-{index}"
            index += 1

    helper = hook_command(scripts_dir / "codex" / "mcp-headers.mjs")
    tools = ["memory_get"] if _codex_read_only() else ["memory_get", "memory_save"]
    if client_extraction:
        tools.extend(["memory_propose", "memory_codex_related"])
    fields = {
        "url": _toml_string(ENTRY_URL),
        "http_headers_helper": _toml_string(helper),
        "enabled_tools": json.dumps(tools),
    }
    lines = [f"{key} = {value}\n" for key, value in fields.items()]
    if name in servers:
        block = servers[name]
        trailing = []
        in_tool_list = False
        for line in block[1:]:
            key, _, value = line.partition("=")
            if in_tool_list:
                in_tool_list = not line.lstrip().startswith("]")
            elif key.strip() == "enabled_tools":
                value = value.partition("#")[0].strip()
                in_tool_list = value.startswith("[") and not value.endswith("]")
            elif key.strip() not in fields:
                trailing.append(line)
        block[:] = [block[0].rstrip("\r\n") + "\n", *lines, *trailing]
        return "".join("".join(part) for part in blocks), name
    return (text.rstrip() + f"\n\n[mcp_servers.{name}]\n" + "".join(lines)).lstrip("\n"), name


def do_codex():
    """Keep the existing hooks format and register tools in Codex's TOML config."""
    scripts_dir = _hooks_target("codex")
    config = _project(".codex", "config.toml") if IN_PROJECT else home / ".codex" / "config.toml"
    hooks_json = config.with_name("hooks.json")
    text = config.read_text(encoding="utf-8") if config.exists() else ""
    has_inline = any(
        _codex_table_header(block).startswith("[[hooks.")
        or (_codex_table_header(block) == "[hooks]" and any(
                line.strip() and not line.lstrip().startswith("#") for line in block[1:]
        ))
        for block in _toml_blocks(text)
    )
    use_json = hooks_json.exists() and not has_inline
    settings = _load(hooks_json) if use_json else None
    if use_json and (
        not isinstance(settings, dict) or not isinstance(settings.get("hooks", {}), dict)
    ):
        raise ValueError(f"Codex hooks 配置无效：{hooks_json}")

    existing = _load(scripts_dir / "config.json") or {}
    same_credential = existing.get("url") == HOOK_URL and existing.get("token") == TOKEN
    default = existing.get("codexExtraction", "server") if existing.get("url") == HOOK_URL else "server"
    # A new credential may address another space. Background model use is opt-in.
    if default == "codex-background" and not same_credential:
        default = "server"
    mode = os.environ.get("OCTOP_CODEX_EXTRACTION", default)
    if mode not in ("server", "codex", "octop", "codex-background"):
        raise ValueError("OCTOP_CODEX_EXTRACTION must be server, codex, octop or codex-background")
    review_settings = {}
    background = mode == "codex-background" and not _codex_read_only()
    sync_default = "1" if not background and same_credential and existing.get("codexPanelSync") else "0"
    panel_sync = os.environ.get("OCTOP_CODEX_PANEL_SYNC", sync_default) == "1" and not _codex_read_only()
    if background:
        if panel_sync:
            raise ValueError("codex-background is local only and cannot use OCTOP_CODEX_PANEL_SYNC=1")
        review_settings = _codex_background_settings(existing if same_credential else {})
    if (mode == "octop" or panel_sync) and not _codex_read_only():
        from urllib.parse import urlsplit
        url = os.environ.get("OCTOP_CODEX_REVIEW_URL") or (
            existing.get("codexReviewUrl") if existing.get("url") == HOOK_URL and existing.get("token") == TOKEN else ""
        )
        parsed = urlsplit(url or "")
        secure = parsed.scheme == "https" or (parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1"))
        if not secure or not parsed.hostname or parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment or parsed.path != "/api/memory-mcp/codex-review":
            raise ValueError("OCTOP_CODEX_REVIEW_URL requires the Octop HTTPS (or loopback) codex-review endpoint")
        review_settings = {"codexExtraction": mode, "codexReviewUrl": url}
    if panel_sync:
        review_settings["codexPanelSync"] = True
    commands = _codex_hook_commands(scripts_dir)
    updated = text if use_json else _codex_upsert_hooks(text, scripts_dir, commands)
    client_extraction = mode == "codex" and not _codex_read_only()
    registered, server_name = _codex_update_mcp(updated, scripts_dir, client_extraction or panel_sync)
    _validate_codex_toml(registered)
    if client_extraction or panel_sync:
        review_settings.update({"codexExtraction": mode, "mcpServer": server_name})
    if _codex_read_only():
        review_settings["readOnly"] = True
    _install_hooks(scripts_dir, "codex", review_settings)
    if registered != text:
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_text(registered, encoding="utf-8")
    if use_json:
        _codex_upsert_json_hooks(hooks_json, settings, scripts_dir, commands)
    print(f"  ✓ Codex hooks → {hooks_json if use_json else config}")
    if _codex_read_only():
        print("      · 只读：召回开启，跳过会话上报")
    elif background:
        print(f"      · Codex 后台提炼使用 {review_settings['codexBackgroundModel']}，会额外消耗 Codex 额度")
    elif client_extraction:
        print(f"      · 安装后请在当前 Codex 对话查找 {server_name} 的 memory_propose")
    if registered != updated:
        tools = "memory_get" if _codex_read_only() else "memory_get、memory_save"
        if client_extraction:
            tools += "、memory_propose"
        print(f"  ✓ Codex MCP（{tools}）→ {config}")
    print("      · 若当前对话缺少工具：桌面端打开命令菜单（⌘K / Ctrl+K），搜索 MCP，在服务器标题旁重启；CLI 退出并恢复原会话。回到同一对话复查")
    print("      · 首次在 Codex 中查看并信任新增 hooks")
    if IN_PROJECT:
        print("      · 项目级：仓库需被 Codex 信任后才加载这条配置（未信任只加载 skills）")
        _warn_global_also_installed("codex", _codex_global_hooks_present)


def _validate_codex_toml(text):
    try:
        import tomllib
    except ModuleNotFoundError:
        # Python 3.10 still runs the terminal installer.
        return
    tomllib.loads(text)
