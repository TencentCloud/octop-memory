def _codebuddy_settings():
    if IN_PROJECT:
        return _project(".codebuddy", "settings.local.json")
    return home / ".codebuddy" / "settings.json"


_CODEBUDDY_HOOKS = _turn_hooks("codebuddy")


def _codebuddy_command(directory, script):
    # CodeBuddy CLI executes hooks with Git Bash even when installed via PowerShell.
    wrapper = directory / "codebuddy" / (script + ".sh")
    return "sh " + shlex.quote(wrapper.as_posix())


def _codebuddy_config(path, directory, *, install=False):
    """Edit our exact commands only, including when grouped with another hook."""
    settings = _load(path) if path.exists() else {}
    hooks = settings.get("hooks", {}) if isinstance(settings, dict) else None
    if not isinstance(hooks, dict) or any(not isinstance(hooks.get(k, []), list) for k, _ in _CODEBUDDY_HOOKS):
        raise SystemExit(f"CodeBuddy CLI 配置格式错误，未修改 {path}")
    changed = False
    for event, script in _CODEBUDDY_HOOKS:
        command = _codebuddy_command(directory, script)
        groups = hooks.get(event, [])
        kept = []
        for group in groups:
            handlers = group.get("hooks") if isinstance(group, dict) else None
            if not isinstance(handlers, list):
                kept.append(group)
                continue
            others = [
                item for item in handlers
                if not (isinstance(item, dict) and item.get("type") == "command" and item.get("command") == command)
            ]
            if len(others) == len(handlers):
                kept.append(group)
            elif others:
                kept.append({**group, "hooks": others})
        if install:
            kept.append({"hooks": [{"type": "command", "command": command, "timeout": 5}]})
        if groups != kept:
            changed = True
            if kept:
                hooks[event] = kept
            else:
                del hooks[event]
    if hooks:
        settings["hooks"] = hooks
    elif changed:
        settings.pop("hooks", None)
    return settings, changed
