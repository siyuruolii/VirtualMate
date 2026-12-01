"""定义 Agent 的工具接口及调用结果构造，不执行工具。"""

from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Protocol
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
MAX_INTENT_CHARS = 60
_RUN_TAINTED_VAR: ContextVar[bool] = ContextVar(
    "virtualmate_run_tainted", default=False
)


def is_run_tainted() -> bool:
    """返回当前工具执行上下文是否已处于单轮污点状态。"""
    return _RUN_TAINTED_VAR.get()


@contextmanager
def run_tainted_scope(tainted: bool) -> Iterator[None]:
    """在单次工具执行上下文内设置运行污点标记并在退出时精准恢复。"""
    token = _RUN_TAINTED_VAR.set(tainted)
    try:
        yield
    finally:
        _RUN_TAINTED_VAR.reset(token)


type ToolProgress = Callable[[tuple[TextContent, ...]], None]
type CapabilityDomain = Literal[
    "core", "memory", "workspace_read", "workspace_write", "web", "host_command"
]
type RiskLevel = Literal["L0", "L1", "L2", "L3"]
type ToolSource = Literal["builtin", "external"]
type ContentTrust = Literal["trusted", "workspace", "external"]


@dataclass(frozen=True)
class ToolMetadata:
    """描述单个工具的能力归属、风险等级、审批要求、内容可信度与扩展位。"""

    domain: CapabilityDomain
    risk_level: RiskLevel
    source: ToolSource = "builtin"
    requires_approval_always: bool = False
    content_trust: ContentTrust = "trusted"
    mutates_workspace: bool = False
    always_on: bool = True
    search_hint: tuple[str, ...] = ()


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
    """绑定工具声明、元数据、异步执行器与可选工作区根路径。"""

    definition: ToolDefinition
    execute: Callable[
        [dict[str, JsonValue], ToolProgress, StopSignal | None], Awaitable[ToolResult]
    ]
    metadata: ToolMetadata
    workspace: Path | None = None


def with_intent_schema(
    definition: ToolDefinition, *, max_intent_chars: int = MAX_INTENT_CHARS
) -> ToolDefinition:
    """为模型侧工具声明注入可选展示字段 intent，不修改原声明或 required 列表。"""
    raw_params = definition.parameters
    raw_properties = raw_params.get("properties")
    next_properties: dict[str, object] = (
        dict(raw_properties) if isinstance(raw_properties, dict) else {}
    )
    if "intent" not in next_properties:
        next_properties["intent"] = {
            "anyOf": [
                {"type": "string", "maxLength": max_intent_chars},
                {"type": "null"},
            ],
            "default": None,
            "description": (
                f"可选的一句话简短操作意图说明（不超过 {max_intent_chars} 个字符），仅用于界面状态展示。"
            ),
        }
    next_params: dict[str, object] = dict(raw_params)
    next_params["properties"] = next_properties
    return ToolDefinition(
        name=definition.name,
        description=definition.description,
        parameters=next_params,
    )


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
