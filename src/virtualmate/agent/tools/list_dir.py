"""提供单层安全浏览目录直属子项的内置工具。"""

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
from ._dir_walk import list_dir_entries
from ._file_io import resolve_workspace_entry

LIST_DIR_TOOL = "list_dir"


class _ListDirInput(BaseModel):
    """校验 list_dir 输入参数。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    path: str = Field(
        default=".",
        description="要浏览的目录路径（支持工作区相对路径、绝对路径或 ~），默认为 '.'。",
    )
    max_entries: int = Field(
        default=200,
        ge=1,
        le=500,
        description="最多返回的目录条目数（1–500），默认 200。",
    )


def _list_dir(
    root: Path | None, request: _ListDirInput, stop: StopSignal | None
) -> ToolResult:
    """单层列举目录内容，目录名带 '/' 后缀并跳过敏感路径与恢复区。"""
    start_label, start_path = resolve_workspace_entry(
        root, request.path, allow_dot=True
    )
    if not start_path.is_dir():
        raise ToolError("list_dir 的 path 必须是目录。")

    entries, truncated, total_count = list_dir_entries(
        start_path, root, max_entries=request.max_entries, stop=stop
    )
    if not entries:
        return ToolResult.from_text(
            "目录为空。",
            metadata={
                "path": start_label,
                "count": 0,
                "total_count": 0,
                "truncated": False,
            },
        )

    lines = list(entries)
    if truncated:
        lines.append(
            f"[目录共 {total_count} 项，已截断仅显示前 {request.max_entries} 项；请进入子目录继续查看]"
        )
    return ToolResult.from_text(
        "\n".join(lines),
        metadata={
            "path": start_label,
            "count": len(entries),
            "total_count": total_count,
            "truncated": truncated,
        },
    )


def list_dir_tool(root: Path | None) -> Tool:
    """为指定可选工作区根目录创建 list_dir 工具。"""

    async def execute(
        arguments: dict[str, JsonValue],
        _report: ToolProgress,
        signal: StopSignal | None = None,
    ) -> ToolResult:
        """执行单层目录浏览并响应取消信号。"""
        request = _ListDirInput.model_validate(arguments)
        return await asyncio.to_thread(_list_dir, root, request, signal)

    return Tool(
        ToolDefinition(
            LIST_DIR_TOOL,
            "单层列举指定目录的直属子项（目录带 '/' 后缀，自动跳过敏感路径与恢复区，最多 500 条）；看目录结构优先于 bash。",
            build_tool_parameters(_ListDirInput),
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
        input_model=_ListDirInput,
    )
