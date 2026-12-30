# 原生插件（dsh-octop-memory）按包安装：独立仓库发版，安装器不再 vendored 源码。
_DSH_NATIVE_NAME = "dsh-octop-memory"


def _dsh_patch_entry(line, row_id):
    """这一行是不是顶层 ``- id: <row_id>``（缩进的 insert 行不算：我们只写顶层块）。"""
    if not line.startswith("-"):
        return False
    rest = line[1:].strip()
    if not rest.startswith("id:"):
        return False
    value = rest[len("id:") :].strip()
    if " #" in value:
        value = value.split(" #", 1)[0]
    return value.strip().strip("'").strip('"') == row_id


def _dsh_patch_bounds(lines, row_id):
    """顶层 ``- id: <row_id>`` 条目的 ``[start, end)``，含紧贴其上的注释与结尾 ``# <<< id <<<``。

    注释只在「整段提到本插件」或「紧贴且提到本插件」时算进块里——别人的注释块（通常写在
    自己条目上方）原样保留。结尾标记兼容早期安装器写的 ``# <<< dsh-octop-memory <<<``。
    """
    entry = None
    for index, line in enumerate(lines):
        if _dsh_patch_entry(line, row_id):
            entry = index
            break
    if entry is None:
        return None
    start = entry
    comments = []
    cursor = entry - 1
    while cursor >= 0:
        above = lines[cursor]
        if above.strip() == "" or above[:1] in (" ", "\t"):
            break
        if not above.lstrip().startswith("#"):
            break
        comments.insert(0, cursor)
        cursor -= 1
    # Leave unrelated comments above the installer block untouched.
    for index in comments:
        if row_id in lines[index]:
            start = index
            break
    end = entry + 1
    while end < len(lines) and lines[end][:1] in (" ", "\t"):
        end += 1  # 条目本体：缩进的 config 行
    probe = end
    while probe < len(lines) and lines[probe].strip() == "":
        probe += 1
    if (
        probe < len(lines)
        and lines[probe].strip().startswith("#")
        and "<<<" in lines[probe]
        and row_id in lines[probe]
    ):
        end = probe + 1  # 结尾标记（旧版在标记前留了空行，一起清掉）
    while end < len(lines) and lines[end].strip() == "":
        end += 1
    return start, end
