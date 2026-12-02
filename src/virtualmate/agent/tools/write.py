"""提供创建或完整覆盖 UTF-8 文件的工具。"""

import asyncio
from pathlib import Path

from pydantic import Field, JsonValue

from virtualmate.adapters.provider import ToolDefinition
from virtualmate.messages import ToolResult

from ..tool import (
    StopSignal,
    Tool,
    ToolMetadata,
    ToolProgress,
    build_tool_parameters,
)
from ._file_io import PathInput, file_lock, replace_text


class _WriteInput(PathInput):
    """指定用于创建或覆盖文件的完整正文。"""

    path: str = Field(
        min_length=1,
        description="工作区相对文件路径（如 'notes/summary.md'）。",
    )
    content: str = Field(description="要写入的完整 UTF-8 文件正文。")


def write_tool(root: Path) -> Tool:
    """为调用方指定的文件根目录创建write工具。"""

    async def execute(
        arguments: dict[str, JsonValue],
        _report: ToolProgress,
        signal: StopSignal | None = None,
    ) -> ToolResult:
        """可取消地等锁，持锁提交时不响应停止。"""
        request = _WriteInput.model_validate(arguments)
        async with file_lock(root, request.path, signal):
            await asyncio.to_thread(
                replace_text, root, request.path, request.content, create_parents=True
            )
        characters = len(request.content)
        return ToolResult.from_text(
            f"已写入 {request.path}（{characters} 字符）。",
            metadata={"path": request.path, "characters": characters},
        )

    return Tool(
        ToolDefinition(
            "write",
            "创建新文件或完整覆盖工作区内 UTF-8 文件（自动创建父目录）；局部修改优先用 edit。",
            build_tool_parameters(_WriteInput),
        ),
        execute,
        ToolMetadata(
            domain="workspace_write",
            risk_level="L2",
            source="builtin",
            requires_approval_always=False,
            content_trust="trusted",
            mutates_workspace=True,
            idempotency="idempotent_write",
        ),
        workspace=root,
        input_model=_WriteInput,
    )
