"""Bundle the terminal adapters when building the standalone legacy installer."""

import json
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


class TerminalAdapters(BuildHookInterface):
    def initialize(self, version, build_data):
        root = Path(self.root)
        target = "octopmemory_harness/_adapters"
        if (root / target).is_dir():
            return  # rebuilding from the isolated sdist
        files = build_data["force_include"]
        for manifest in root.parent.glob("*/adapter.json"):
            spec = json.loads(manifest.read_text(encoding="utf-8"))
            if spec["installer"] != "terminal":
                continue
            for filename in ("adapter.json", "common.py.inc", "install.py.inc", "uninstall.py.inc"):
                source = manifest.with_name(filename)
                if filename == "common.py.inc" and not source.exists():
                    continue
                files[str(source)] = f"{target}/{manifest.parent.name}/{filename}"
        if not any(path.startswith(target + "/") for path in files.values()):
            raise ValueError("Missing terminal adapters. Build from the repository or packaged sdist.")
