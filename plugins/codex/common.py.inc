def _toml_blocks(text):
    """Keep existing TOML text while locating table headers."""
    blocks = [[]]
    for line in text.splitlines(keepends=True):
        if re.fullmatch(r"\s*\[+[^][=\n]+\]+\s*(?:#.*)?", line.rstrip("\r\n")):
            blocks.append([])
        blocks[-1].append(line)
    return blocks


def _codex_mcp_table(block):
    if not block:
        return None
    return re.fullmatch(
        r"""\[mcp_servers\.(?P<key>[A-Za-z0-9_-]+|"[A-Za-z0-9_-]+"|'[A-Za-z0-9_-]+')"""
        r"""(?P<suffix>\.[^\]]+)?\]\s*(?:#.*)?""",
        block[0].strip(),
    )


def _codex_mcp_managed(block, scripts_dir):
    return any(
        line.lstrip().startswith("http_headers_helper")
        and "mcp-headers." in line
        and _codex_mentions_dir(line, scripts_dir)
        for line in block[1:]
    )


def _codex_table_header(block):
    return block[0].partition("#")[0].strip() if block else ""


def _codex_mentions_dir(value, scripts_dir):
    marker = str(scripts_dir).replace("\\", "/").rstrip("/") + "/"
    return any(marker in re.sub(r"[\\/]+", "/", item) for item in _strings(value))


def _codex_owns_hook(value, scripts_dir):
    return any(
        _codex_mentions_dir(item, scripts_dir)
        and any(stem in item for stem in ("user-prompt-recall.", "stop-capture."))
        for item in _strings(value)
    )
