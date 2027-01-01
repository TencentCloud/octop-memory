def undo_codebuddy():
    settings = _codebuddy_settings()
    target = _hooks_target("codebuddy")
    config, changed = _codebuddy_config(settings, target)
    if changed:
        _dump(settings, config)
        print(f"  ✓ 已移除 CodeBuddy CLI 召回和采集 hooks → {settings}")
    state = target / "codebuddy" / "state"
    if state.is_dir() and not state.is_symlink() and not state.parent.is_symlink():
        for path in state.iterdir():
            # Atomic writes may leave a temporary file if the terminal killed Stop.
            if re.fullmatch(r"[a-f0-9]{64}\.json(?:\.[0-9]+\.tmp)?", path.name) and path.is_file():
                path.unlink(missing_ok=True)
    _remove_owned(target, "codebuddy", "CodeBuddy CLI hooks")
