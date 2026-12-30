"""Legacy terminal views over the host manifests shared with the main CLI."""

from __future__ import annotations

import json
import re
from pathlib import Path

# Wheels and sdists carry the same files under _adapters. In a checkout
# the source of truth is plugins/<host>, independent of the caller's cwd.
_ROOT = Path(__file__).resolve().with_name("_adapters")
if not _ROOT.is_dir():
    _ROOT = Path(__file__).resolve().parents[2]


def _terminals() -> list[dict]:
    terminals = []
    for path in _ROOT.glob("*/adapter.json"):
        spec = json.loads(path.read_text(encoding="utf-8"))
        if spec["installer"] != "terminal":
            continue
        if path.parent.name != spec["id"] or not re.fullmatch(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*", spec["id"]):
            raise ValueError(f"Adapter ID does not match its directory: {path.parent.name}")
        terminals.append(spec)
    if not terminals or sorted(item["menu"] for item in terminals) != list(range(1, len(terminals) + 1)):
        raise ValueError("Missing terminal manifests or non-contiguous adapter menu positions")
    return sorted(terminals, key=lambda item: item["menu"])


_SPECS = _terminals()
TERMINALS = tuple(spec["id"] for spec in _SPECS)
TURN_EVENTS = {spec["id"]: (spec["before_turn"], spec["after_turn"]) for spec in _SPECS if "scripts" in spec}
LABELS = {spec["id"]: spec["label"] for spec in _SPECS}
HOOKS_DIRS = {spec["id"]: spec["hooks_dir"] for spec in _SPECS if "hooks_dir" in spec}
HOST_FILES = {spec["id"]: tuple(spec["scripts"]) for spec in _SPECS if "scripts" in spec}


def read_fragment(host: str, name: str) -> str:
    """Read trusted installer source at render time, before shipping the script."""
    if host not in TERMINALS or name not in ("common", "install", "uninstall"):
        raise ValueError(f"Unknown terminal installer fragment: {host}/{name}")
    path = _ROOT / host / f"{name}.py.inc"
    if name == "common" and not path.exists():
        return ""
    return path.read_text(encoding="utf-8")
