"""公开 Agent 内置工具并为已配置的工作区装配文件工具。"""

from pathlib import Path

from ..tool import Tool
from .edit import edit_tool
from .local_time import local_time_tool as local_time_tool
from .read import read_tool
from .write import write_tool


def workspace_tools(project_root: Path) -> tuple[Tool, ...]:
    """用显式配置的项目工作区作为三个独立文件工具的访问根目录。"""
    if not project_root.is_absolute() or not project_root.is_dir():
        raise ValueError("VIRTUALMATE_PROJECT_ROOT 必须是已存在目录的绝对路径。")
    root = project_root.resolve(strict=True) / ".virtualmate" / "workspace"
    return read_tool(root), write_tool(root), edit_tool(root)
