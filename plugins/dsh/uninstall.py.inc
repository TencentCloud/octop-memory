_DSH_LEGACY_BUNDLES = ("dsh-memory-share", "octop-dsh-memory-share")


def _strip_dsh_patch(profile_dir):
    """去掉该 profile 里我们写的配置块（别人的条目 / 注释逐字保留）。"""
    patch = profile_dir / "cordis.patch.yml"
    if not patch.exists():
        return
    lines = patch.read_text(encoding="utf-8").splitlines(keepends=True)
    bounds = _dsh_patch_bounds(lines, _DSH_NATIVE_NAME)
    if bounds is None:
        print(f"  · {patch} 里没有 dsh-octop-memory 配置块")
        return
    start, end = bounds
    updated = "".join(lines[:start]) + "".join(lines[end:])
    if updated.strip():
        patch.write_text(updated.rstrip("\n") + "\n", encoding="utf-8")
        print(f"  ✓ 已从 {patch} 去掉 dsh-octop-memory 配置块（其余内容保留）")
    else:
        patch.unlink()
        print(f"  ✓ 已删除只含 dsh-octop-memory 配置块的 {patch}")


def _strip_dsh_profile(profile_dir):
    """去掉 profile 的插件登记：dependencies / node_modules 条目 / dsh.profile.bundles。"""
    changed = []
    package = profile_dir / "package.json"
    cfg = _load(package)
    if isinstance(cfg, dict):
        dependencies = cfg.get("dependencies")
        if isinstance(dependencies, dict) and _DSH_NATIVE_NAME in dependencies:
            dependencies.pop(_DSH_NATIVE_NAME)
            changed.append("dependencies")
        dsh = cfg.get("dsh")
        profile_cfg = dsh.get("profile") if isinstance(dsh, dict) else None
        bundles = profile_cfg.get("bundles") if isinstance(profile_cfg, dict) else None
        if isinstance(bundles, list):
            gone = [
                name for name in (_DSH_NATIVE_NAME,) + _DSH_LEGACY_BUNDLES if name in bundles
            ]
            if gone:
                profile_cfg["bundles"] = [
                    name
                    for name in bundles
                    if name not in (_DSH_NATIVE_NAME,) + _DSH_LEGACY_BUNDLES
                ]
                changed.append("dsh.profile.bundles（" + "、".join(gone) + "）")
        if changed:
            _dump(package, cfg)
    module = profile_dir / "node_modules" / _DSH_NATIVE_NAME
    if module.is_symlink():
        module.unlink()
        changed.append("node_modules 链接")
    elif module.exists():
        shutil.rmtree(module)
        changed.append("node_modules 目录")
    return changed


def undo_dsh():
    if IN_PROJECT:
        print("  · DSH 没有项目级配置：项目级卸载不需要清它")
        return
    plugin = home / ".dsh" / "bundles" / _DSH_NATIVE_NAME
    if plugin.exists():
        shutil.rmtree(plugin)
        print(f"  ✓ 已删除 DSH 原生插件 → {plugin}")
    profiles = home / ".dsh" / "profiles"
    if profiles.is_dir():
        for profile in sorted(profiles.iterdir()):
            if not (profile / "package.json").exists():
                continue
            changed = _strip_dsh_profile(profile)
            if changed:
                print(f"  ✓ 已从 DSH profile「{profile.name}」去掉 " + "、".join(changed))
            _strip_dsh_patch(profile)
    # hooks 回退模式（以及 native 之前的版本）留下的东西
    bridge = _global_root("dsh") / "octop-hooks.json"
    if bridge.exists():
        bridge.unlink()
        print(f"  ✓ 已删除 DSH 桥接 → {bridge}")
    bundle = _global_root("dsh").parent / "bundles" / "dsh-memory-share"
    if bundle.exists():
        shutil.rmtree(bundle)
        print(f"  ✓ 已删除 DSH preset bundle → {bundle}")
    scripts = _global_root("dsh") / "dsh"
    if scripts.exists():
        shutil.rmtree(scripts)
        print(f"  ✓ 已删除 DSH hooks 脚本目录 → {scripts}")
