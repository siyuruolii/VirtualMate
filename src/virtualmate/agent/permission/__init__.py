"""工具执行前的纯同步权限判定、D11 核心硬底线与参数规范化子包。"""

from pathlib import Path

from pydantic import JsonValue

from ..tool import Tool, ToolError
from ..tools.bash import COMMAND_TOOL_NAME
from ..tools.history_search import SEARCH_HISTORY_TOOL
from ..tools.local_time import LOCAL_TIME_TOOL
from ..tools.memory_archive import ARCHIVE_MEMORY_TOOL
from ..tools.memory_save import SAVE_MEMORY_TOOL
from ..tools.memory_search import SEARCH_MEMORIES_TOOL
from .evaluator import (
    MAX_INTENT_CHARS as MAX_INTENT_CHARS,
)
from .evaluator import (
    SPAWN_EXPOSURE_DOMAINS as SPAWN_EXPOSURE_DOMAINS,
)
from .evaluator import (
    WORKSPACE_PATH_TOOLS as WORKSPACE_PATH_TOOLS,
)
from .evaluator import (
    check_core_invariants as check_core_invariants,
)
from .evaluator import (
    default_permission_policy as default_permission_policy,
)
from .evaluator import (
    evaluate_decision as evaluate_decision,
)
from .evaluator import (
    extract_and_strip_intent as extract_and_strip_intent,
)
from .evaluator import (
    filter_permitted_tools as filter_permitted_tools,
)
from .evaluator import (
    is_spawn_permitted as is_spawn_permitted,
)
from .evaluator import (
    should_expose_tool_search as should_expose_tool_search,
)
from .evaluator import (
    spawn_grants_host_command as spawn_grants_host_command,
)
from .models import (
    Allow as Allow,
)
from .models import (
    ApprovalDetails as ApprovalDetails,
)
from .models import (
    ApprovalGate as ApprovalGate,
)
from .models import (
    ApprovalOutcome as ApprovalOutcome,
)
from .models import (
    ApprovalResolution as ApprovalResolution,
)
from .models import (
    Deny as Deny,
)
from .models import (
    DenyCode as DenyCode,
)
from .models import (
    PolicyDecision as PolicyDecision,
)
from .models import (
    RequireApproval as RequireApproval,
)
from .models import (
    RunPermissionPolicy as RunPermissionPolicy,
)
from .models import (
    RunSecurityState as RunSecurityState,
)
from .path_guard import (
    TRASH_DIR_NAME as TRASH_DIR_NAME,
)
from .path_guard import (
    check_url_ssrf_precheck as check_url_ssrf_precheck,
)
from .path_guard import (
    check_workspace_path as check_workspace_path,
)
from .path_guard import (
    extract_user_urls as extract_user_urls,
)
from .path_guard import (
    is_in_trusted_write_zone as is_in_trusted_write_zone,
)
from .path_guard import (
    is_sensitive_path as is_sensitive_path,
)
from .path_guard import (
    normalize_url as normalize_url,
)
from .path_guard import (
    resolve_fs_path as resolve_fs_path,
)
from .path_guard import (
    resolve_workspace_cwd as resolve_workspace_cwd,
)
from .shell_guard import (
    ShellGuardViolation as ShellGuardViolation,
)
from .shell_guard import (
    check_shell_command as check_shell_command,
)

FILE_TOOL_NAMES = frozenset(("read_file", "write_file", "edit_file"))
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
