"""External host adapters, independent of storage, model and service configuration."""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from functools import cache
from pathlib import Path


def plugin_root() -> Path:
    """Locate the resources shipped by this installation, never the working directory."""
    module = Path(__file__).resolve()
    bundled = module.with_name("_hosts")
    if bundled.is_dir():
        return bundled
    # Editable installation or unpacked source distribution.
    if module.parents[2].name == "src" and (module.parents[3] / "pyproject.toml").is_file():
        return module.parents[3] / "plugins"
    raise FileNotFoundError("Missing adapter resources. Reinstall octop-memory from a complete wheel.")


@dataclass(frozen=True, slots=True)
class HostAdapter:
    """The host supplies the two lifecycle callbacks in its native runtime."""

    id: str
    label: str
    installer: str
    transport: str
    before_turn: str | None
    after_turn: str | None
    extraction: str
    backends: tuple[str, ...] = ("remote",)

    def supports(self, action: str) -> bool:
        if action == "uninstall":
            return self.installer in {"terminal", "openclaw"}
        if action == "doctor":
            return self.installer in {"hermes", "openclaw"}
        return action == "install"

    def describe(self) -> dict[str, object]:
        return {**asdict(self), "uninstall": self.supports("uninstall"), "doctor": self.supports("doctor")}


@cache
def host_adapters() -> dict[str, HostAdapter]:
    """Load only declarations. Importing a host SDK must never be required for discovery."""
    hosts: dict[str, HostAdapter] = {}
    for manifest in sorted(plugin_root().glob("*/adapter.json")):
        data = json.loads(manifest.read_text(encoding="utf-8"))
        fields = {key: data[key] for key in HostAdapter.__dataclass_fields__ if key in data}
        if "backends" in fields:
            fields["backends"] = tuple(fields["backends"])
        host = HostAdapter(**fields)
        if host.id != manifest.parent.name or host.id in hosts:
            raise ValueError(f"Invalid adapter identity in {manifest}")
        if host.installer not in {"terminal", "hermes", "openclaw", "wally"}:
            raise ValueError(f"Unknown installer in {manifest}")
        hosts[host.id] = host
    if not hosts:
        raise FileNotFoundError("No host adapters found in the octop-memory installation.")
    return hosts
