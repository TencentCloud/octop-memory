def _remove_antigravity_hooks(target):
    # This also runs when switching back to an MCP-only install.
    state = target / "antigravity" / "state"
    if state.is_dir():
        for file in state.iterdir():
            if re.fullmatch(r"[0-9a-f]{64}\.(json|lock)", file.name):
                file.unlink(missing_ok=True)
    for name in HOOK_FILES["antigravity"]:
        path = target / name
        path.unlink(missing_ok=True)
        if name.endswith(".mjs"):
            for suffix in (".cmd", ".sh"):
                path.with_suffix(suffix).unlink(missing_ok=True)
    for name in ("config.json", "octop-hook.log"):
        (target / name).unlink(missing_ok=True)
    for folder in (state, state.parent, target / "lib", target):
        try:
            folder.rmdir()
        except OSError:
            pass  # preserve unrelated files
