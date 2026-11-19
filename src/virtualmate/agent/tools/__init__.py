"""公开 Agent 内置工具并装配工作区工具。"""

from pathlib import Path

from ..tool import Tool
from .bash import bash_tool
from .edit import edit_tool
from .local_time import local_time_tool as local_time_tool
from .read import read_tool
from .write import write_tool


def workspace_tools(project_root: Path) -> tuple[Tool, ...]:
    """用显式配置的项目工作区装配文件工具和命令工具。"""
    if not project_root.is_absolute() or not project_root.is_dir():
        raise ValueError("VIRTUALMATE_PROJECT_ROOT 必须是已存在目录的绝对路径。")
    root = project_root.resolve(strict=True) / ".virtualmate" / "workspace"
    return read_tool(root), write_tool(root), edit_tool(root), bash_tool(root)
