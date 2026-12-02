"""提供将工作区单个非敏感常规文件原子软删除至恢复区的内置工具。"""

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
from ._file_io import PathInput, delete_regular_file, file_lock

DELETE_FILE_TOOL = "delete_file"


class _DeleteFileInput(PathInput):
    """校验 delete_file 仅接收工作区相对常规文件路径。"""

    path: str = Field(
        min_length=1,
        description="要软删除的工作区相对常规文件路径。",
    )


def delete_file_tool(root: Path) -> Tool:
    """为指定工作区根目录创建受控单文件软删除工具。"""

    async def execute(
        arguments: dict[str, JsonValue],
        _report: ToolProgress,
        signal: StopSignal | None = None,
    ) -> ToolResult:
        """可取消地等待文件锁，并将单个常规非敏感文件原子移入恢复区。"""
        request = _DeleteFileInput.model_validate(arguments)
        async with file_lock(root, request.path, signal):
            original_path, trash_path = await asyncio.to_thread(
                delete_regular_file, root, request.path
            )
        return ToolResult.from_text(
            f"已将 {original_path} 移至工作区恢复区 {trash_path}。",
            metadata={
                "original_path": original_path,
                "trash_path": trash_path,
            },
        )

    return Tool(
        ToolDefinition(
            DELETE_FILE_TOOL,
            "将工作区内单个常规文件原子移入恢复区 .virtualmate_trash/（不支持目录或通配符，需人工审批）。",
            build_tool_parameters(_DeleteFileInput),
        ),
        execute,
        ToolMetadata(
            domain="workspace_write",
            risk_level="L2",
            source="builtin",
            requires_approval_always=True,
            content_trust="trusted",
            mutates_workspace=True,
            idempotency="idempotent_write",
        ),
        workspace=root,
        input_model=_DeleteFileInput,
    )
