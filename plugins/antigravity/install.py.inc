def _install_antigravity_hooks(target, mode):
    before, after = TURN_EVENTS["antigravity"]
    settings = {
        "readOnly": mode == "read_only",
        "project": str(PROJECT_DIR.resolve()) if PROJECT_DIR else "",
    }
    _install_hooks(target, "antigravity", settings, state="antigravity/state/")
    events = [(before, "pre-invocation")]
    if mode == "auto":
        events.append((after, "stop-capture"))
    return {
        name: [{"type": "command", "command": hook_command(target / "antigravity" / f"{script}.mjs"), "timeout": 5}]
        for name, script in events
    }


def do_antigravity():
    configure_antigravity(
        PROJECT_DIR, ENTRY_URL, TOKEN, AGY_RELAY,
        install_hooks=_install_antigravity_hooks,
        remove_hooks=_remove_antigravity_hooks,
    )
