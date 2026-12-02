"""定义 Agent 运行期间向应用层发布的事件模型。"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field
from pydantic import JsonValue as JSONValue

from virtualmate.messages import Message, TextContent, ToolResultMessage

from .context import CompactionTrigger
from .permission import ApprovalOutcome
from .provider_events import (
    AssistantMessageEvent,
    AssistantSnapshot,
    ProviderErrorKind,
    WireModel,
)
from .tool import CapabilityDomain, RiskLevel, ToolSource

type RunStatus = Literal["ok", "error", "cancelled"]
type CompactionEventStatus = Literal["ok", "fallback", "error", "cancelled"]


class RunEvent(WireModel):
    """关联多个并发运行中的事件。"""

    run_id: str


class AgentToolResult(WireModel):
    """工具进度或最终结果的内容快照。"""

    content: tuple[TextContent, ...] = ()
    details: JSONValue = None


class AgentStartEvent(RunEvent):
    type: Literal["agent_start"] = "agent_start"


class AgentEndEvent(RunEvent):
    type: Literal["agent_end"] = "agent_end"
    messages: list[Message] = Field(default_factory=list)
    status: RunStatus
    error: str | None = None


class TurnStartEvent(RunEvent):
    type: Literal["turn_start"] = "turn_start"
    round_number: int


class TurnEndEvent(RunEvent):
    type: Literal["turn_end"] = "turn_end"
    message: Message | None = None
    round_number: int
    status: RunStatus
    tool_results: list[ToolResultMessage] = Field(default_factory=list)
    error_kind: ProviderErrorKind | None = None
    status_code: int | None = None


class ModelRetryEvent(RunEvent):
    """通知应用与界面层模型请求在首字前遇到可重试错误并准备退避重试。"""

    type: Literal["model_retry"] = "model_retry"
    round_number: int
    attempt: int
    max_attempts: int
    delay_seconds: float
    error_kind: ProviderErrorKind
    status_code: int | None = None


class CompactionStartEvent(RunEvent):
    """标志一次上下文滚动摘要压缩开始，不携带摘要正文。"""

    type: Literal["compaction_start"] = "compaction_start"
    trigger: CompactionTrigger
    round_number: int | None = None


class CompactionEndEvent(RunEvent):
    """标志一次上下文滚动摘要压缩结束及其结果状态，不携带摘要正文。"""

    type: Literal["compaction_end"] = "compaction_end"
    trigger: CompactionTrigger
    round_number: int | None = None
    status: CompactionEventStatus
    warning: str | None = None


class MessageStartEvent(RunEvent):
    type: Literal["message_start"] = "message_start"
    message_id: str
    message: AssistantSnapshot | ToolResultMessage


class MessageUpdateEvent(RunEvent):
    type: Literal["message_update"] = "message_update"
    message_id: str
    message: AssistantSnapshot
    assistant_message_event: AssistantMessageEvent = Field(
        serialization_alias="assistantMessageEvent"
    )


class MessageEndEvent(RunEvent):
    type: Literal["message_end"] = "message_end"
    message_id: str
    message: Message


class ToolApprovalRequestedEvent(RunEvent):
    """通知应用与界面层某次工具调用正挂起等待人工审批。"""

    type: Literal["tool_approval_requested"] = "tool_approval_requested"
    approval_id: str
    tool_call_id: str
    tool_name: str
    domain: CapabilityDomain
    risk_level: RiskLevel
    source: ToolSource = "builtin"
    summary: str
    display: dict[str, JSONValue] = Field(default_factory=dict)
    tainted: bool = False
    taint_warning: str | None = None
    claimed_intent: str | None = None


class ToolApprovalResolvedEvent(RunEvent):
    """通知应用与界面层挂起的工具审批已完成裁决或被中断。"""

    type: Literal["tool_approval_resolved"] = "tool_approval_resolved"
    approval_id: str
    tool_call_id: str
    tool_name: str
    decision: ApprovalOutcome
    reason: str | None = None


class ToolExecutionStartEvent(RunEvent):
    type: Literal["tool_execution_start"] = "tool_execution_start"
    tool_call_id: str
    tool_name: str
    args: dict[str, JSONValue] = Field(default_factory=dict)
    intent: str | None = None


class ToolExecutionUpdateEvent(RunEvent):
    type: Literal["tool_execution_update"] = "tool_execution_update"
    tool_call_id: str
    tool_name: str
    args: dict[str, JSONValue] = Field(default_factory=dict)
    partial_result: AgentToolResult


class ToolExecutionEndEvent(RunEvent):
    type: Literal["tool_execution_end"] = "tool_execution_end"
    tool_call_id: str
    tool_name: str
    result: AgentToolResult
    is_error: bool


type AgentEvent = Annotated[
    AgentStartEvent
    | AgentEndEvent
    | CompactionStartEvent
    | CompactionEndEvent
    | TurnStartEvent
    | TurnEndEvent
    | ModelRetryEvent
    | MessageStartEvent
    | MessageUpdateEvent
    | MessageEndEvent
    | ToolApprovalRequestedEvent
    | ToolApprovalResolvedEvent
    | ToolExecutionStartEvent
    | ToolExecutionUpdateEvent
    | ToolExecutionEndEvent,
    Field(discriminator="type"),
]
