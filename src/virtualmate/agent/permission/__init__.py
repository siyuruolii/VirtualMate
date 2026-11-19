"""在工具执行之前判断本次运行能否使用已注册的内置工具。"""

from ..tools.local_time import LOCAL_TIME_TOOL

FILE_TOOL_NAMES = frozenset(("read", "write", "edit"))


def permits_tool(name: str) -> bool:
    """允许时间和文件工具的内置名称；调用方还须检查本次注册。"""
    return name == LOCAL_TIME_TOOL or name in FILE_TOOL_NAMES
