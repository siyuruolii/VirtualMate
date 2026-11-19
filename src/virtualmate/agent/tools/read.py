"""提供按行读取指定根目录内 UTF-8 文件的工具。"""

import asyncio
from pathlib import Path

from pydantic import Field, JsonValue

from virtualmate.adapters.provider import ToolDefinition

from ..tool import StopSignal, Tool, ToolError, ToolProgress
from ._file_io import PathInput, read_text, target

MAX_READ_BYTES = 50 * 1024
MAX_READ_LINES = 2000


class _ReadInput(PathInput):
    """指定读取的起始行与可选行数。"""

    offset: int = Field(default=1, ge=1)
    limit: int | None = Field(default=None, ge=1)


def _read(root: Path, request: _ReadInput) -> str:
    """返回限制行数及 UTF-8 字节数的片段，标出可继续读取的行。"""
    lines = read_text(target(root, request.path)).splitlines(keepends=True)
    if not lines:
        return "文件为空。"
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
                return f"第 {index + 1} 行超过单次读取上限；可从第 {index + 2} 行继续。"
            end = index
            break
        selected.append(line)
        remaining -= size
    suffix = f"\n[可从第 {end + 1} 行继续读取]" if end < len(lines) else ""
    return "".join(selected) + suffix


def read_tool(root: Path) -> Tool:
    """为调用方指定的文件根目录创建read工具。"""

    async def execute(
        arguments: dict[str, JsonValue],
        _report: ToolProgress,
        _signal: StopSignal | None = None,
    ) -> str:
        """读取文件片段；开始后不响应用户停止。"""
        return await asyncio.to_thread(
            _read, root, _ReadInput.model_validate(arguments)
        )

    return Tool(
        ToolDefinition(
            "read",
            "按行读取工作区内的 UTF-8 文本文件。",
            _ReadInput.model_json_schema(),
        ),
        execute,
    )
