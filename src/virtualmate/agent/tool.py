"""定义 Agent 的工具接口及调用结果构造，不执行工具。"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from pydantic import JsonValue

from virtualmate.adapters.provider import ToolDefinition
from virtualmate.messages import (
    TextContent,
    ToolCallContent,
    ToolResult,
    ToolResultMessage,
)

INTERRUPTED = "工具调用已中断。"

type ToolProgress = Callable[[tuple[TextContent, ...]], None]


class StopSignal(Protocol):
    """只读的运行停止信号；工具可以忽略它。"""

    def is_set(self) -> bool:
        """返回运行是否已收到停止请求。"""
        ...

    async def wait(self) -> bool:
        """等待停止请求到达。"""
        ...


class ToolError(Exception):
    """可以安全回送模型的工具错误。"""


@dataclass(frozen=True)
class Tool:
    """绑定工具声明和异步执行器，命令工具还携带执行前检查所用的工作区。"""

    definition: ToolDefinition
    execute: Callable[
        [dict[str, JsonValue], ToolProgress, StopSignal | None], Awaitable[ToolResult]
    ]
    workspace: Path | None = None


def tool_result(call: ToolCallContent, result: ToolResult) -> ToolResultMessage:
    """为工具结果附加原调用标识，生成可保存和回送模型的消息。"""
    return ToolResultMessage(
        message_id=uuid4().hex,
        tool_call_id=call.tool_call_id,
        name=call.name,
        content=result.content,
        is_error=result.is_error,
        metadata=result.metadata,
    )


def failed_tool_result(
    call: ToolCallContent,
    text: str,
    *,
    error_type: str | None = None,
) -> ToolResultMessage:
    """为执行器判定的失败构造可与原调用配对的消息，可选附带错误分类。"""
    metadata: dict[str, JsonValue] | None = (
        {"error_type": error_type} if error_type is not None else None
    )
    return tool_result(
        call,
        ToolResult.from_text(text, is_error=True, metadata=metadata),
    )
