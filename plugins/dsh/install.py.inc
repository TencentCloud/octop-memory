_DSH_NATIVE_PACKAGE = "dsh-octop-memory@^0.1.7"
_DSH_NATIVE_GITHUB = "github:ArvinQi/dsh-octop-memory#v0.1.7"


def _dsh_profile():
    """装哪个 profile：OCTOP_DSH_PROFILE，否则按 web / desktop / default 取第一个存在的。"""
    profiles = home / ".dsh" / "profiles"
    wanted = os.environ.get("OCTOP_DSH_PROFILE", "")
    for name in ([wanted] if wanted else ["web", "desktop", "default"]):
        if name and (profiles / name / "package.json").exists():
            return name, profiles / name
    return "", pathlib.Path()


def _run_dsh_install(bundle, profile, profile_dir):
    """把插件装进 profile：优先 dsh CLI，其次直接 pnpm（源码 checkout 常没有 dsh 命令）。

    两条路都在 profile 目录里跑包管理器——DSH 的 CLI 也只是把参数转给 profile 里的 pnpm。
    """
    if shutil.which("dsh"):
        command = ["dsh", "plugin", "--profile", profile, "add", str(bundle)]
    elif shutil.which("pnpm"):
        command = ["pnpm", "add", str(bundle)]
    else:
        print("  · 没找到 dsh / pnpm 命令，无法自动装依赖")
        return None
    done = subprocess.run(command, cwd=str(profile_dir), capture_output=True, text=True)
    if done.returncode != 0:
        tail = (done.stderr or done.stdout or "").strip().splitlines()
        print(f"  ! 装依赖失败（{command[0]} 退出码 {done.returncode}）" + (f"：{tail[-1]}" if tail else ""))
        return False
    return True


def _dsh_bundle_dir():
    """插件目录：~/.dsh/bundles/<name>。"""
    return _global_root("dsh").parent / "bundles" / _DSH_NATIVE_NAME


def _dsh_native_config():
    """原生插件的连接配置：与客户端 MCP 条目同一套语义（MCP 地址 + 接入端专用 MCP token）。

    ``tokenHeader`` 固定 ``Authorization``（值写成 ``Bearer <token>``）。token 绑定一个专家，
    插件不再需要（也不发送）任何专家标识头。
    """
    return {
        "endpoint": ENTRY_URL,
        "token": TOKEN,
        "tokenHeader": TOKEN_HEADER,
    }


def _dsh_native_config_hint(config):
    if not config["token"]:
        print("  ! 插件没有凭据（token 为空）：召回/上报会 401；重跑并填 MCP token")
    elif not config["endpoint"]:
        print("  ! 插件没有 endpoint：重跑并确认安装地址")


def _yaml_scalar(value):
    """YAML 单引号标量：值里的 ``'`` 写成 ``''``（token / URL 都能安全承载）。"""
    return "'" + str(value).replace("'", "''") + "'"


def _dsh_native_patch_block(config):
    """profile ``cordis.patch.yml`` 里的配置块：**只覆盖 config，不再 insert**。

    插件自己的 bundle patch 已经 insert 了同 id 的行；这里再 insert 一次会让 Loader 组合出
    重复 id（真实 profile 上有先例：duplicate ids 直接崩）。所以只写 id + config —— Loader
    按 id 找到已有行、整块替换 config，同 id 已存在时不会重复追加。
    """
    lines = [
        "# >>> dsh-octop-memory (octop 安装器写入，整块覆盖) >>>",
        "# 召回/上报在 DSH 进程内完成，不依赖 ~/.dsh/hooks 的 hook 桥接。",
        f"# 回滚：删掉本块，并从该 profile package.json 的 dsh.profile.bundles 移除 {_DSH_NATIVE_NAME}。",
        f"- id: {_DSH_NATIVE_NAME}",
        "  config:",
    ]
    for key in ("endpoint", "token", "tokenHeader"):
        lines.append(f"    {key}: {_yaml_scalar(config.get(key, ''))}")
    lines.append(f"# <<< {_DSH_NATIVE_NAME} <<<")
    return "\n".join(lines) + "\n"


def _replace_native_patch(text, block, row_id=None):
    """替换/追加配置块；其余内容（别人的条目、注释）逐字保留。"""
    row_id = row_id or _DSH_NATIVE_NAME
    lines = text.splitlines(keepends=True)
    bounds = _dsh_patch_bounds(lines, row_id)
    if bounds is None:
        base = text.rstrip("\n")
        last = base.splitlines()[-1].strip() if base.strip() else ""
        if last == "[]":
            head = base[: base.rfind("[]")].rstrip("\n")
            return (head + "\n\n" if head.strip() else "") + block
        return (base + "\n\n" if base else "") + block
    start, end = bounds
    tail = "".join(lines[end:])
    head = "".join(lines[:start])
    if head.strip() and head.strip().splitlines()[-1].strip() == "[]":
        head = head[: head.rfind("[]")].rstrip("\n") + "\n\n"
    return head + block + ("\n" if tail else "") + tail


def _write_dsh_native_patch(profile_dir, config):
    """把配置块写进 profile 的 cordis.patch.yml：同 id 已存在则整块替换（写前备份）。"""
    patch = profile_dir / "cordis.patch.yml"
    existing = patch.read_text(encoding="utf-8") if patch.exists() else ""
    updated = _replace_native_patch(existing, _dsh_native_patch_block(config))
    if updated == existing:
        print(f"  ✓ DSH profile 的 cordis.patch.yml 已是最新配置块（id: {_DSH_NATIVE_NAME}）→ {patch}")
        return
    if patch.exists():
        backup = patch.with_name(patch.name + ".octop.bak")
        backup.write_text(existing, encoding="utf-8")
        print(f"      · 原 cordis.patch.yml 已备份 → {backup}")
    patch.parent.mkdir(parents=True, exist_ok=True)
    patch.write_text(updated, encoding="utf-8")
    print(f"  ✓ 已写入 DSH profile 的 cordis.patch.yml（id: {_DSH_NATIVE_NAME}，其余内容保留）→ {patch}")


def _dsh_native_spec_is_ours(spec, bundle, profile_dir):
    """profile 里登记的这个依赖是不是就指向我们的插件目录（link: / file: 两种写法都认）。"""
    text = str(spec or "")
    if text.startswith("link:"):
        target = text[len("link:") :]
    elif text.startswith("file:"):
        target = text[len("file:") :]
    else:
        return False
    if not os.path.isabs(target):
        target = os.path.join(str(profile_dir), target)
    try:
        return os.path.realpath(target) == os.path.realpath(str(bundle))
    except OSError:
        return False


def _register_dsh_native(profile_dir, bundle, profile):
    """登记 profile：dependencies + dsh.profile.bundles（幂等；已指向本插件就不动）。"""
    package = profile_dir / "package.json"
    config = _load(package)
    if not isinstance(config, dict):
        return False
    changed = []
    dependencies = config.get("dependencies")
    if not isinstance(dependencies, dict):
        dependencies = {}
        config["dependencies"] = dependencies
    if not _dsh_native_spec_is_ours(dependencies.get(_DSH_NATIVE_NAME), bundle, profile_dir):
        dependencies[_DSH_NATIVE_NAME] = "link:" + str(bundle)
        changed.append("dependencies")
    dsh = config.get("dsh")
    if not isinstance(dsh, dict):
        dsh = {}
        config["dsh"] = dsh
    profile_config = dsh.get("profile")
    if not isinstance(profile_config, dict):
        profile_config = {}
        dsh["profile"] = profile_config
    bundles = profile_config.get("bundles")
    if not isinstance(bundles, list):
        bundles = []
        profile_config["bundles"] = bundles
    if _DSH_NATIVE_NAME not in bundles:
        bundles.append(_DSH_NATIVE_NAME)
        changed.append("dsh.profile.bundles")
    if not changed:
        print(f"  ✓ profile「{profile}」已登记 {_DSH_NATIVE_NAME}（不重复写）")
        return True
    _dump(package, config)
    print(f"  ✓ 已登记 profile「{profile}」的 {' + '.join(changed)} → {package}")
    return True


def _link_dsh_native_module(profile_dir, bundle):
    """把插件放进 profile 的 node_modules：包管理器没装成 / 装的是旧副本时自己补。

    POSIX 用目录软链（与 pnpm 对本地目录的 ``link:`` 语义一致）；Windows 建软链需要开发者
    模式或管理员权限，失败就整目录拷贝 —— Node 只按目录解析，两种都能用。
    """
    modules = profile_dir / "node_modules"
    target = modules / _DSH_NATIVE_NAME
    if target.exists() and os.path.realpath(str(target)) == os.path.realpath(str(bundle)):
        print(f"  ✓ profile 的 node_modules 已指向插件目录 → {target}")
        return "ok"
    modules.mkdir(parents=True, exist_ok=True)
    if target.is_symlink():
        target.unlink()
    elif target.exists():
        print(f"  · profile 里已有 {_DSH_NATIVE_NAME} 目录（不是本次的路径）：替换成指向插件目录的链接")
        shutil.rmtree(target)
    try:
        os.symlink(str(bundle), str(target), target_is_directory=True)
        print(f"  ✓ profile 的 node_modules 已链接到插件目录 → {target}")
        return "symlink"
    except (OSError, NotImplementedError, AttributeError):
        pass
    try:
        shutil.copytree(bundle, target)
        print(f"  ✓ profile 的 node_modules 已复制插件（无软链权限时的等价做法）→ {target}")
        return "copy"
    except OSError as exc:
        print(f"  ! 无法把插件放进 {target}（{exc}）：DSH 会加载不到插件")
        return ""


def _install_dsh_native_files():
    """Install the published plugin package into ~/.dsh/bundles/<name>.

    The plugin lives in its own repository (ArvinQi/dsh-octop-memory) and is published
    to npm; nothing is vendored here any more. Fall back to the GitHub tag when the
    registry is unreachable (or the first publish is still staged).
    """
    bundle = _dsh_bundle_dir()
    bundle.mkdir(parents=True, exist_ok=True)
    npm = shutil.which("npm")
    pnpm = shutil.which("pnpm")
    if not npm and not pnpm:
        print(f"  ! 没有 npm / pnpm，无法安装 {_DSH_NATIVE_NAME}；装好后重跑：npm i -g {_DSH_NATIVE_PACKAGE}")
        return None
    import tempfile

    for spec in (_DSH_NATIVE_PACKAGE, _DSH_NATIVE_GITHUB):
        tmp = tempfile.mkdtemp(prefix="octop-dsh-")
        try:
            command = (
                [npm, "install", "--prefix", tmp, "--no-save", "--no-package-lock", spec]
                if npm
                else [pnpm, "add", "--dir", tmp, spec]
            )
            done = subprocess.run(command, capture_output=True, text=True)
            if done.returncode != 0:
                continue
            modules = pathlib.Path(tmp) / "node_modules"
            source = modules / _DSH_NATIVE_NAME
            if not source.is_dir():
                continue
            for item in source.iterdir():
                target = bundle / item.name
                if item.is_dir():
                    shutil.copytree(item, target, dirs_exist_ok=True)
                else:
                    shutil.copy2(item, target)
            # Dependencies are hoisted next to the package by npm; copy them into
            # the bundle so ``import '@deepseek-ai/schemastery'`` resolves.
            for item in modules.iterdir():
                if item.name == _DSH_NATIVE_NAME or item.name.startswith("."):
                    continue
                target = bundle / "node_modules" / item.name
                if item.is_dir():
                    shutil.copytree(item, target, dirs_exist_ok=True)
                else:
                    shutil.copy2(item, target)
            print(f"  ✓ DSH 原生插件 {_DSH_NATIVE_NAME}（{spec}）→ {bundle}")
            return bundle
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    print(f"  ! 安装 {_DSH_NATIVE_NAME} 失败（npm registry / GitHub 都不可用）：跳过 DSH 原生插件")
    return None


def _dsh_profile_dirs():
    """所有已有 package.json 的 DSH profile（web / desktop / default / 自定义）。"""
    profiles = home / ".dsh" / "profiles"
    if not profiles.is_dir():
        return []
    return sorted(path for path in profiles.iterdir() if (path / "package.json").exists())


def _drop_dsh_bundle_name(profile_dir, names):
    """从某个 profile 的 dsh.profile.bundles 去掉指定名字（返回实际去掉的）。"""
    package = profile_dir / "package.json"
    config = _load(package)
    if not isinstance(config, dict):
        return []
    dsh = config.get("dsh")
    profile_config = dsh.get("profile") if isinstance(dsh, dict) else None
    bundles = profile_config.get("bundles") if isinstance(profile_config, dict) else None
    if not isinstance(bundles, list):
        return []
    gone = [name for name in names if name in bundles]
    if not gone:
        return []
    profile_config["bundles"] = [name for name in bundles if name not in names]
    _dump(package, config)
    return gone


def _remove_dsh_legacy_hooks():
    """从 hooks 方案升级过来：拆掉旧桥接与 preset —— 两套接入同时生效会双触发。"""
    removed = []
    bridge = _global_root("dsh") / "octop-hooks.json"
    if bridge.exists():
        bridge.unlink()
        removed.append(str(bridge))
    scripts = _global_root("dsh") / "dsh"  # 入口脚本目录；config.json 留着（插件拿它当兜底配置）
    if scripts.exists():
        shutil.rmtree(scripts)
        removed.append(str(scripts))
    preset = _global_root("dsh").parent / "bundles" / "dsh-memory-share"
    if preset.exists():
        shutil.rmtree(preset)
        removed.append(str(preset))
    for profile_dir in _dsh_profile_dirs():
        for name in _drop_dsh_bundle_name(
            profile_dir, ("dsh-memory-share", "octop-dsh-memory-share")
        ):
            removed.append(f"{profile_dir.name}:{name}")
    if not removed:
        print("  · 没有旧的 hooks 桥接 / preset bundle（干净安装）")
        return
    print("  ✓ 已移除旧的 hooks 桥接 / preset bundle（避免与原生插件双触发）：")
    for item in removed:
        print(f"      · {item}")


def _dsh_mcp_hint():
    """MCP 条目仍由 DSH 自己管理：插件不登记它，这里只把参数打出来方便手动加。"""
    print("  · DSH 的 MCP 服务请在它的 MCP 面板/CLI 里添加（该条目由 DSH 自己管理）：")
    print(f"      url: {URL}")
    print('      headers: {"Authorization": "Bearer <MCP token>"}')


def _install_dsh_native():
    """原生插件安装：写插件目录 → 拆旧桥接 → 登记 profile → 写 cordis.patch.yml 配置块。

    安装后 DSH 直接可用：插件行由插件自带的 bundle patch（dsh.bundle.patch）insert，profile
    的 cordis.patch.yml 只按同 id 覆盖 config（endpoint / token / tokenHeader）。
    """
    bundle = _install_dsh_native_files()
    if bundle is None:
        return
    _remove_dsh_legacy_hooks()
    config = _dsh_native_config()
    profile, profile_dir = _dsh_profile()
    if not profile:
        print("  ! 没找到 DSH profile（~/.dsh/profiles/<web|desktop|default>），跳过自动登记")
        print("  · 手动两步：")
        print(f"      1) 在 profile 目录执行：pnpm add {bundle}")
        print(f"      2) 把 {_DSH_NATIVE_NAME} 加进该目录 package.json 的 dsh.profile.bundles，重启 DSH")
        _dsh_native_config_hint(config)
        _dsh_mcp_hint()
        return
    if _run_dsh_install(bundle, profile, profile_dir) is None:
        print("  · 没有 dsh / pnpm 命令：直接补 node_modules 与 package.json 登记")
    _link_dsh_native_module(profile_dir, bundle)
    _register_dsh_native(profile_dir, bundle, profile)
    _write_dsh_native_patch(profile_dir, config)
    print(
        f"  ✓ DSH 原生插件已装进 profile「{profile}」：重启 DSH 后生效"
        "（召回/上报在进程内，不再依赖 hook）"
    )
    _dsh_native_config_hint(config)
    _dsh_mcp_hint()


def do_dsh():
    """DSH 记忆接入：装原生插件（进程内召回/上报），不装 hook 桥接、不装 preset。

    DSH 没有项目级配置：hooks 的 ``configPath`` 是进程级、MCP 在 profile / 全局 patch 里，
    所以项目模式直接跳过（不写项目里的任何文件），且不算失败。
    """
    if IN_PROJECT:
        print("  · DSH 没有项目级配置（hooks 是进程级、MCP 在 profile 里）：项目模式跳过 DSH")
        return
    _install_dsh_native()
