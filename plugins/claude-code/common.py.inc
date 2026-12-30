_OUR_SCRIPTS = (
    "user-prompt-recall.mjs",
    "stop-capture.mjs",
    # 包装脚本（配置里引用的是 .sh / Windows 的 .cmd）
    "user-prompt-recall.sh",
    "stop-capture.sh",
    "user-prompt-recall.cmd",
    "stop-capture.cmd",
    # 早期版本的文件名，重装时一并替换掉
    "octop-user-prompt-recall.mjs",
    "octop-stop-capture.mjs",
)

_OUR_MCP_TOOLS = ("memory_search", "memory_capture")
"""旧版 mcp_tool hook 用的工具名——按工具认，不按 MCP 服务名认。"""


def _is_our_handler(handler):
    """认我们自己留下的 hook：command 形态按脚本名，旧版 mcp_tool 按工具名。

    同一个 ``octop-memory`` 条目可以带不同环境后缀、也可能被用户改名，所以不能拿服务名
    当判据；工具名才是这段接入的契约。
    """
    handler = handler or {}
    if handler.get("type") == "mcp_tool":
        return handler.get("tool") in _OUR_MCP_TOOLS
    command = handler.get("command") or ""
    return any(script in command for script in _OUR_SCRIPTS)


def _handlers_of(entry):
    """一个条目里的 handler 列表：可能是 matcher 组（``{"hooks": [...]}``）或简写形态的单条。

    两种都认 —— 简写是我们自己写的（某些终端的 SDK 侧不保证 ``hooks`` 数组按顺序执行，见
    ``_claude_hooks``），嵌套形态是别人或早期版本写的。
    """
    entry = entry or {}
    nested = entry.get("hooks")
    if isinstance(nested, list):
        return nested
    return [entry]
