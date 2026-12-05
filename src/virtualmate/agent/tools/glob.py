"""提供按目录与 glob 模式广度优先查找非敏感文件的内置工具。"""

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
from ._dir_walk import iter_bfs_files
from ._file_io import match_workspace_glob, resolve_workspace_entry

GLOB_TOOL = "glob"


class _GlobInput(BaseModel):
    """校验 glob 输入参数。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    path: str = Field(
        default=".",
        description="起始搜索的目录路径（支持工作区相对路径、绝对路径或 ~），默认为 '.'。",
    )
    pattern: str = Field(
        default="*",
        description="文件名或相对路径 glob 匹配模式（如 '*.py' 或 'src/**/*.ts'），默认为 '*'。",
    )
    include_ignored: bool = Field(
        default=False,
        description="是否包含默认忽略的噪声目录（如 .git、node_modules、.venv、dist、build），默认 false。",
    )
    max_results: int = Field(
        default=200,
        ge=1,
        le=500,
        description="最多返回的文件路径条数（1–500），默认 200。",
    )


def _glob_files(
    root: Path | None, request: _GlobInput, stop: StopSignal | None
) -> ToolResult:
    """按广度优先遍历起始目录并返回匹配的非敏感常规文件路径列表。"""
    start_label, start_path = resolve_workspace_entry(
        root, request.path, allow_dot=True
    )
    if not start_path.is_dir():
        raise ToolError("glob 的 path 必须是目录。")

    start_rel_for_match = "" if start_label == "/" else start_label
    matches: list[str] = []
    truncated = False
    for display_path, _, _ in iter_bfs_files(
        start_label,
        start_path,
        root,
        include_ignored=request.include_ignored,
        stop=stop,
    ):
        if not match_workspace_glob(display_path, start_rel_for_match, request.pattern):
            continue
        if len(matches) >= request.max_results:
            truncated = True
            break
        matches.append(display_path)

    if not matches:
        return ToolResult.from_text(
            "未找到匹配的文件。",
            metadata={
                "path": start_label,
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
            "path": start_label,
            "pattern": request.pattern,
            "count": len(matches),
            "truncated": truncated,
        },
    )


def glob_tool(root: Path | None) -> Tool:
    """为指定可选工作区根目录创建 glob 工具。"""

    async def execute(
        arguments: dict[str, JsonValue],
        _report: ToolProgress,
        signal: StopSignal | None = None,
    ) -> ToolResult:
        """执行广度优先文件查找并响应取消信号。"""
        request = _GlobInput.model_validate(arguments)
        return await asyncio.to_thread(_glob_files, root, request, signal)

    return Tool(
        ToolDefinition(
            GLOB_TOOL,
            "按目录与 glob 模式广度优先查找非敏感文件（默认忽略 .git/node_modules 等噪声目录，最多 500 条）；找文件优先于 bash。",
            build_tool_parameters(_GlobInput),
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
        input_model=_GlobInput,
    )
