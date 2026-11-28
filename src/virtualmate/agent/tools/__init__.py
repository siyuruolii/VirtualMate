"""公开 Agent 内置工具并装配工作区工具与角色记忆/历史回忆工具。"""

from pathlib import Path

from ..memory import HistoryReader, MemoryStore
from ..tool import Tool
from .bash import bash_tool
from .edit import edit_tool
from .history_search import SEARCH_HISTORY_TOOL as SEARCH_HISTORY_TOOL
from .history_search import search_history_tool
from .local_time import local_time_tool as local_time_tool
from .memory_archive import ARCHIVE_MEMORY_TOOL as ARCHIVE_MEMORY_TOOL
from .memory_archive import archive_memory_tool
from .memory_save import SAVE_MEMORY_TOOL as SAVE_MEMORY_TOOL
from .memory_save import save_memory_tool
from .memory_search import SEARCH_MEMORIES_TOOL as SEARCH_MEMORIES_TOOL
from .memory_search import search_memories_tool
from .read import read_tool
from .write import write_tool


def workspace_tools(project_root: Path) -> tuple[Tool, ...]:
    """用显式配置的项目工作区装配文件工具和命令工具。"""
    if not project_root.is_absolute() or not project_root.is_dir():
        raise ValueError("VIRTUALMATE_PROJECT_ROOT 必须是已存在目录的绝对路径。")
    root = project_root.resolve(strict=True) / ".virtualmate" / "workspace"
    return read_tool(root), write_tool(root), edit_tool(root), bash_tool(root)


def memory_tools(
    memory_store: MemoryStore,
    history_reader: HistoryReader,
) -> tuple[Tool, ...]:
    """装配绑定到当前角色与会话来源的四枚常驻记忆与历史回忆工具。"""
    return (
        save_memory_tool(memory_store),
        archive_memory_tool(memory_store),
        search_memories_tool(memory_store),
        search_history_tool(history_reader),
    )
