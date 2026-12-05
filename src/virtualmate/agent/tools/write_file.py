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

WRITE_FILE_TOOL = "write_file"


class _WriteInput(PathInput):
    """指定用于创建或覆盖文件的完整正文。"""

    path: str = Field(
        min_length=1,
        description="文件路径（支持工作区相对路径、绝对路径或 ~ 路径）。",
    )
    content: str = Field(description="要写入的完整 UTF-8 文件正文。")


def write_file_tool(root: Path | None) -> Tool:
    """为调用方指定的可选工作区根目录创建 write_file 工具。"""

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
            WRITE_FILE_TOOL,
            "创建新文件或覆盖已有文件（自动建父目录）。写入已存在文件前必须先 read_file 确认原内容，禁止盲写；局部修改优先用 edit_file；工作区和白名单外路径将触发人工审批。",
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
