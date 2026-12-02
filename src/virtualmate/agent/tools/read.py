"""提供按行读取指定根目录内 UTF-8 文件的工具。"""

import asyncio
from pathlib import Path

from pydantic import Field, JsonValue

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
from ._file_io import PathInput, read_text, target

MAX_READ_BYTES = 50 * 1024
MAX_READ_LINES = 2000


class _ReadInput(PathInput):
    """指定读取的起始行与可选行数。"""

    path: str = Field(
        min_length=1,
        description="工作区相对文件路径（如 'notes/todo.md'），不含 '..' 或绝对路径。",
    )
    offset: int = Field(default=1, ge=1, description="起始行号（从 1 开始），默认 1。")
    limit: int | None = Field(
        default=None,
        ge=1,
        description="最多读取行数（省略则按单次上限 2000 行读取）。",
    )


def _read(root: Path, request: _ReadInput) -> ToolResult:
    """返回限制行数及 UTF-8 字节数的片段，标出可继续读取的行。"""
    lines = read_text(target(root, request.path), rel_path=request.path).splitlines(
        keepends=True
    )
    if not lines:
        return ToolResult.from_text(
            "文件为空。", metadata={"path": request.path, "next_offset": None}
        )
    start = request.offset - 1
    if start >= len(lines):
        raise ToolError(f"起始行超出文件范围；文件共 {len(lines)} 行。")
    end = min(len(lines), start + min(request.limit or MAX_READ_LINES, MAX_READ_LINES))
    selected: list[str] = []
    remaining = MAX_READ_BYTES
    for index in range(start, end):
        line = lines[index]
        size = len(line.encode("utf-8"))
        if size > remaining:
            if not selected:
                next_offset = index + 2 if index + 1 < len(lines) else None
                hint = (
                    f"；可从第 {next_offset} 行继续" if next_offset is not None else ""
                )
                return ToolResult.from_text(
                    f"第 {index + 1} 行超过单次读取上限{hint}。",
                    metadata={"path": request.path, "next_offset": next_offset},
                )
            end = index
            break
        selected.append(line)
        remaining -= size
    next_offset = end + 1 if end < len(lines) else None
    suffix = f"\n[可从第 {next_offset} 行继续读取]" if next_offset is not None else ""
    return ToolResult.from_text(
        "".join(selected) + suffix,
        metadata={"path": request.path, "next_offset": next_offset},
    )


def read_tool(root: Path) -> Tool:
    """为调用方指定的文件根目录创建read工具。"""

    async def execute(
        arguments: dict[str, JsonValue],
        _report: ToolProgress,
        _signal: StopSignal | None = None,
    ) -> ToolResult:
        """读取文件片段；开始后不响应用户停止。"""
        return await asyncio.to_thread(
            _read, root, _ReadInput.model_validate(arguments)
        )

    return Tool(
        ToolDefinition(
            "read",
            "按行读取工作区内 UTF-8 文本文件（单次上限 2000 行或 50 KiB）；读文件优先于 bash。",
            build_tool_parameters(_ReadInput),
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
        input_model=_ReadInput,
    )
