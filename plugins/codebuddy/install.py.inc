def _codebuddy_global_hooks_present():
    settings = _load(home / ".codebuddy" / "settings.json")
    directory = _global_root("codebuddy")
    return any(_codebuddy_command(directory, script) in _strings(settings) for _, script in _CODEBUDDY_HOOKS)


def do_codebuddy():
    import sys

    settings = _codebuddy_settings()
    target = _hooks_target("codebuddy")
    config, _ = _codebuddy_config(settings, target, install=True)
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    _install_hooks(target, "codebuddy", state="codebuddy/state/")
    # The merge script may be running under an older system python3.
    python = os.environ.get("OCTOP_INSTALLER_PYTHON") or sys.executable
    for _, script in _CODEBUDDY_HOOKS:
        _sh_hook_command(target / "codebuddy" / (script + ".mjs"), python=python)
    _dump(settings, config)
    print(f"  ✓ CodeBuddy CLI UserPromptSubmit 召回 + Stop 采集并请求服务端提取 → {settings}")
    _warn_global_also_installed("codebuddy", _codebuddy_global_hooks_present)
