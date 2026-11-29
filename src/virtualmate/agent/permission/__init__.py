"""在工具执行前判断许可并解析命令的工作目录。"""

from pathlib import Path

from pydantic import JsonValue

from ..tool import Tool, ToolError
from ..tools.bash import COMMAND_TOOL_NAME
from ..tools.history_search import SEARCH_HISTORY_TOOL
from ..tools.local_time import LOCAL_TIME_TOOL
from ..tools.memory_archive import ARCHIVE_MEMORY_TOOL
from ..tools.memory_save import SAVE_MEMORY_TOOL
from ..tools.memory_search import SEARCH_MEMORIES_TOOL

FILE_TOOL_NAMES = frozenset(("read", "write", "edit"))
MEMORY_TOOL_NAMES = frozenset(
    (
        SAVE_MEMORY_TOOL,
        ARCHIVE_MEMORY_TOOL,
        SEARCH_MEMORIES_TOOL,
        SEARCH_HISTORY_TOOL,
    )
)


def permits_tool(name: str, tool: Tool) -> bool:
    """允许登记的内置工具；命令工具还必须绑定工作区。"""
    return (
        name == LOCAL_TIME_TOOL
        or name in FILE_TOOL_NAMES
        or name in MEMORY_TOOL_NAMES
        or (name == COMMAND_TOOL_NAME and tool.workspace is not None)
    )


def checked_arguments(
    name: str, tool: Tool, arguments: dict[str, JsonValue]
) -> dict[str, JsonValue]:
    """允许已知内置工具，并将命令目录替换为已检查的实际路径。"""
    if not permits_tool(name, tool):
        raise ToolError("当前运行不允许调用此工具。")
    if name != COMMAND_TOOL_NAME:
        return arguments
    assert tool.workspace is not None

    raw = arguments.get("cwd")
    if not isinstance(raw, str) or not raw.strip() or "\0" in raw:
        raise ToolError("工具参数无效。")
    try:
        root = tool.workspace.resolve(strict=True)
        cwd = (root / Path(raw)).resolve(strict=True)
    except (OSError, ValueError, RuntimeError) as error:
        raise ToolError("命令工作目录必须是工作区内已存在的目录。") from error
    if root != tool.workspace or not cwd.is_relative_to(root) or not cwd.is_dir():
        raise ToolError("命令工作目录必须是工作区内已存在的目录。")
    return {**arguments, "cwd": str(cwd)}
