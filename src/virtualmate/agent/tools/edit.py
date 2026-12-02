"""提供对 UTF-8 文件执行整批精确文本替换的工具。"""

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
from ._file_io import PathInput, file_lock, read_text, replace_text, target


class _Replacement(BaseModel):
    """描述一次非空原文的精确替换，正文不做规范化。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    oldText: str = Field(
        min_length=1,
        description="要被替换的精确原文片段（非空，且在文件中恰好出现一次）。",
    )
    newText: str = Field(
        description="替换后的新文本（可为空字符串以删除该片段）。",
    )


class _EditInput(PathInput):
    """要求至少有一段替换，并拒绝未知参数。"""

    edits: list[_Replacement] = Field(
        min_length=1,
        description="至少一条精确替换项列表，各替换区间不可重叠。",
    )


def _edit(root: Path, request: _EditInput) -> ToolResult:
    """在一份原文上校验所有替换区间，再一次性提交修改。"""
    original = read_text(target(root, request.path), rel_path=request.path)
    spans: list[tuple[int, int, str]] = []
    for index, edit in enumerate(request.edits, start=1):
        start = original.find(edit.oldText)
        if start < 0 or original.find(edit.oldText, start + 1) >= 0:
            raise ToolError(f"第 {index} 段原文必须恰好匹配一次；文件未修改。")
        spans.append((start, start + len(edit.oldText), edit.newText))
    cursor = 0
    pieces: list[str] = []
    for start, end, replacement in sorted(spans):
        if start < cursor:
            raise ToolError("替换区间重叠；文件未修改。")
        pieces.extend((original[cursor:start], replacement))
        cursor = end
    pieces.append(original[cursor:])
    replace_text(root, request.path, "".join(pieces), create_parents=False)
    replacements = len(request.edits)
    return ToolResult.from_text(
        f"已修改 {request.path}（{replacements} 处替换）。",
        metadata={"path": request.path, "replacements": replacements},
    )


def edit_tool(root: Path) -> Tool:
    """为调用方指定的文件根目录创建edit工具。"""

    async def execute(
        arguments: dict[str, JsonValue],
        _report: ToolProgress,
        signal: StopSignal | None = None,
    ) -> ToolResult:
        """可取消地等锁，持锁读取原文、校验并提交整批替换。"""
        request = _EditInput.model_validate(arguments)
        async with file_lock(root, request.path, signal):
            return await asyncio.to_thread(_edit, root, request)

    return Tool(
        ToolDefinition(
            "edit",
            "对工作区内已有 UTF-8 文件执行一批精确文本替换，全部校验通过后一次性提交；每段原文必须在文件中唯一匹配。",
            build_tool_parameters(_EditInput),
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
        input_model=_EditInput,
    )
