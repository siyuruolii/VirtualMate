"""公开 Agent 内置工具并装配工作区、网页与角色记忆/历史回忆工具。"""

from pathlib import Path

from ..memory import HistoryReader, MemoryStore
from ..tool import ImageDescriber, Tool
from ._bash_process import ShellProcessHandle as ShellProcessHandle
from ._bash_process import spawn_shell_process as spawn_shell_process
from .bash import COMMAND_TOOL_NAME as COMMAND_TOOL_NAME
from .bash import bash_tool as bash_tool
from .delete_file import DELETE_FILE_TOOL as DELETE_FILE_TOOL
from .delete_file import delete_file_tool as delete_file_tool
from .edit_file import EDIT_FILE_TOOL as EDIT_FILE_TOOL
from .edit_file import edit_file_tool as edit_file_tool
from .glob import GLOB_TOOL as GLOB_TOOL
from .glob import glob_tool as glob_tool
from .grep import GREP_TOOL as GREP_TOOL
from .grep import grep_tool as grep_tool
from .history_search import SEARCH_HISTORY_TOOL as SEARCH_HISTORY_TOOL
from .history_search import search_history_tool
from .list_dir import LIST_DIR_TOOL as LIST_DIR_TOOL
from .list_dir import list_dir_tool as list_dir_tool
from .local_time import LOCAL_TIME_TOOL as LOCAL_TIME_TOOL
from .local_time import local_time_tool as local_time_tool
from .memory_archive import ARCHIVE_MEMORY_TOOL as ARCHIVE_MEMORY_TOOL
from .memory_archive import archive_memory_tool
from .memory_save import SAVE_MEMORY_TOOL as SAVE_MEMORY_TOOL
from .memory_save import save_memory_tool
from .memory_search import SEARCH_MEMORIES_TOOL as SEARCH_MEMORIES_TOOL
from .memory_search import search_memories_tool
from .read_file import READ_FILE_TOOL as READ_FILE_TOOL
from .read_file import read_file_tool as read_file_tool
from .spawn import (
    SPAWN_BACKGROUND_MAX_MODEL_REQUESTS as SPAWN_BACKGROUND_MAX_MODEL_REQUESTS,
)
from .spawn import (
    SPAWN_BACKGROUND_MAX_TIMEOUT_SECONDS as SPAWN_BACKGROUND_MAX_TIMEOUT_SECONDS,
)
from .spawn import SPAWN_SYNC_MAX_MODEL_REQUESTS as SPAWN_SYNC_MAX_MODEL_REQUESTS
from .spawn import (
    SPAWN_SYNC_MAX_TIMEOUT_SECONDS as SPAWN_SYNC_MAX_TIMEOUT_SECONDS,
)
from .spawn import SPAWN_TOOL as SPAWN_TOOL
from .spawn import BackgroundSubagentLauncher as BackgroundSubagentLauncher
from .spawn import SubagentOutcome as SubagentOutcome
from .spawn import SubagentProfile as SubagentProfile
from .spawn import SubagentRunner as SubagentRunner
from .spawn import spawn_tool as spawn_tool
from .task_output import TASK_OUTPUT_TOOL as TASK_OUTPUT_TOOL
from .task_output import task_output_tool as task_output_tool
from .task_stop import TASK_STOP_TOOL as TASK_STOP_TOOL
from .task_stop import task_stop_tool as task_stop_tool
from .tool_search import TOOL_SEARCH_TOOL as TOOL_SEARCH_TOOL
from .tool_search import tool_search_tool as tool_search_tool
from .web_fetch import WEB_FETCH_TOOL as WEB_FETCH_TOOL
from .web_fetch import web_fetch_tool as web_fetch_tool
from .web_search import WEB_SEARCH_TOOL as WEB_SEARCH_TOOL
from .web_search import web_search_tool as web_search_tool
from .write_file import WRITE_FILE_TOOL as WRITE_FILE_TOOL
from .write_file import write_file_tool as write_file_tool


def workspace_tools(
    project_root: Path,
    *,
    vision_enabled: bool = False,
    image_describer: ImageDescriber | None = None,
) -> tuple[Tool, ...]:
    """用显式配置的项目工作区装配基础文件读写与命令工具（保持向后兼容）。"""
    if not project_root.is_absolute() or not project_root.is_dir():
        raise ValueError("VIRTUALMATE_PROJECT_ROOT 必须是已存在目录的绝对路径。")
    root = project_root.resolve(strict=True) / ".virtualmate" / "workspace"
    return (
        read_file_tool(
            root, vision_enabled=vision_enabled, image_describer=image_describer
        ),
        write_file_tool(root),
        edit_file_tool(root),
        bash_tool(root),
    )


def workspace_read_tools(
    workspace_root: Path | None,
    *,
    vision_enabled: bool = False,
    image_describer: ImageDescriber | None = None,
) -> tuple[Tool, ...]:
    """按规范顺序装配绑定可选工作区根目录的四枚只读工具，可选开启 read_file 视觉读图或独立识图桥接。"""
    return (
        list_dir_tool(workspace_root),
        glob_tool(workspace_root),
        read_file_tool(
            workspace_root,
            vision_enabled=vision_enabled,
            image_describer=image_describer,
        ),
        grep_tool(workspace_root),
    )


def workspace_write_tools(workspace_root: Path | None) -> tuple[Tool, ...]:
    """按规范顺序装配绑定可选工作区根目录的写入工具；无工作区时省略 delete_file。"""
    tools: list[Tool] = [
        write_file_tool(workspace_root),
        edit_file_tool(workspace_root),
    ]
    if workspace_root is not None:
        tools.append(delete_file_tool(workspace_root))
    return tuple(tools)


def web_tools() -> tuple[Tool, ...]:
    """按规范顺序装配公开网页搜索与抓取工具。"""
    return (web_search_tool(), web_fetch_tool())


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
