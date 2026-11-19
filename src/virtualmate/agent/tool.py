"""定义 Agent 的工具接口及调用结果构造，不执行工具。"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from pydantic import JsonValue

from virtualmate.adapters.provider import ToolDefinition
from virtualmate.messages import TextContent, ToolCallContent, ToolResultMessage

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
        [dict[str, JsonValue], ToolProgress, StopSignal | None], Awaitable[str]
    ]
    workspace: Path | None = None


def tool_result(
    call: ToolCallContent, text: str, *, is_error: bool
) -> ToolResultMessage:
    """用原调用标识生成一条可保存和回送模型的工具结果。"""
    return ToolResultMessage(
        message_id=uuid4().hex,
        tool_call_id=call.tool_call_id,
        name=call.name,
        content=(TextContent(text=text),),
        is_error=is_error,
    )
