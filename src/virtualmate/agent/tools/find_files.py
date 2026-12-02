"""提供按目录和 glob 模式安全列举工作区常规文件相对路径的内置工具。"""

import asyncio
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from virtualmate.adapters.provider import ToolDefinition
from virtualmate.messages import ToolResult

from ..tool import (
    StopSignal,
    Tool,
    ToolError,
    ToolMetadata,
    ToolProgress,
    build_tool_parameters,
)
from ._file_io import (
    iter_workspace_files,
    match_workspace_glob,
    resolve_workspace_entry,
)

FIND_FILES_TOOL = "find_files"


class _FindFilesInput(BaseModel):
    """校验 find_files 输入参数。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    path: str = Field(
        default=".",
        description="起始搜索的工作区相对目录，默认为工作区根目录 '.'。",
    )
    pattern: str = Field(
        default="*",
        description="文件名或相对路径 glob 匹配模式（如 '*.py' 或 'src/**/*.ts'），默认为 '*'。",
    )
    max_results: int = Field(
        default=200,
        ge=1,
        le=500,
        description="最多返回的文件路径条数（1–500），默认 200。",
    )


def _find_files(
    root: Path, request: _FindFilesInput, stop: StopSignal | None
) -> ToolResult:
    """遍历起始目录并返回按字典序排列、有界截断的工作区常规文件列表。"""
    start_rel, start_path = resolve_workspace_entry(root, request.path, allow_dot=True)
    if not start_path.is_dir():
        raise ToolError("find_files 的 path 必须是工作区内的目录。")

    matches: list[str] = []
    truncated = False
    for rel_posix, _, _ in iter_workspace_files(start_rel, start_path, stop=stop):
        if not match_workspace_glob(rel_posix, start_rel, request.pattern):
            continue
        if len(matches) >= request.max_results:
            truncated = True
            break
        matches.append(rel_posix)

    if not matches:
        return ToolResult.from_text(
            "未找到匹配的文件。",
            metadata={
                "path": start_rel,
                "pattern": request.pattern,
                "count": 0,
                "truncated": False,
            },
        )

    lines = list(matches)
    if truncated:
        lines.append(
            f"[结果已截断，仅显示前 {request.max_results} 条；请缩小 path 或 pattern]"
        )
    return ToolResult.from_text(
        "\n".join(lines),
        metadata={
            "path": start_rel,
            "pattern": request.pattern,
            "count": len(matches),
            "truncated": truncated,
        },
    )


def find_files_tool(root: Path) -> Tool:
    """为指定工作区根目录创建 find_files 工具。"""

    async def execute(
        arguments: dict[str, JsonValue],
        _report: ToolProgress,
        signal: StopSignal | None = None,
    ) -> ToolResult:
        """在工作区内执行安全文件列举并响应取消信号。"""
        request = _FindFilesInput.model_validate(arguments)
        return await asyncio.to_thread(_find_files, root, request, signal)

    return Tool(
        ToolDefinition(
            FIND_FILES_TOOL,
            "按目录与 glob 模式列举工作区常规文件相对路径（自动跳过敏感路径与恢复区，最多 500 条）；找文件优先于 bash。",
            build_tool_parameters(_FindFilesInput),
        ),
        execute,
        ToolMetadata(
            domain="workspace_read",
            risk_level="L0",
            source="builtin",
            requires_approval_always=False,
            content_trust="workspace",
            mutates_workspace=False,
            idempotency="read_only",
        ),
        workspace=root,
        input_model=_FindFilesInput,
    )
