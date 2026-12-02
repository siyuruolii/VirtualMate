"""定义 Agent 与模型适配器之间的供应商事件契约。"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from virtualmate.messages import Content, Usage
from virtualmate.messages import ToolCallContent as ToolCall


class WireModel(BaseModel):
    """校验事件字段并保留 VirtualMate 的序列化字段命名。"""

    model_config = ConfigDict(extra="forbid", frozen=True, serialize_by_alias=True)


type CompletionReason = Literal["stop", "length", "tool_calls", "content_filter"]


class AssistantSnapshot(WireModel):
    """描述助手流中的内容，可为空且尚未分配会话消息 ID。"""

    content: tuple[Content, ...] = ()
    model: str | None = None
    usage: Usage | None = None
    finish_reason: CompletionReason | Literal["error", "interrupted"] | None = None


class AssistantStartEvent(WireModel):
    type: Literal["start"] = "start"
    partial: AssistantSnapshot


class TextStartEvent(WireModel):
    type: Literal["text_start"] = "text_start"
    content_index: int
    partial: AssistantSnapshot


class TextDeltaEvent(WireModel):
    type: Literal["text_delta"] = "text_delta"
    content_index: int
    delta: str
    partial: AssistantSnapshot


class TextEndEvent(WireModel):
    type: Literal["text_end"] = "text_end"
    content_index: int
    content: str
    partial: AssistantSnapshot


class ThinkingStartEvent(WireModel):
    type: Literal["thinking_start"] = "thinking_start"
    content_index: int
    partial: AssistantSnapshot


class ThinkingDeltaEvent(WireModel):
    type: Literal["thinking_delta"] = "thinking_delta"
    content_index: int
    delta: str
    partial: AssistantSnapshot


class ThinkingEndEvent(WireModel):
    type: Literal["thinking_end"] = "thinking_end"
    content_index: int
    content: str
    partial: AssistantSnapshot


class ToolCallStartEvent(WireModel):
    type: Literal["toolcall_start"] = "toolcall_start"
    content_index: int
    partial: AssistantSnapshot


class ToolCallDeltaEvent(WireModel):
    type: Literal["toolcall_delta"] = "toolcall_delta"
    content_index: int
    delta: str
    partial: AssistantSnapshot


class ToolCallEndEvent(WireModel):
    type: Literal["toolcall_end"] = "toolcall_end"
    content_index: int
    tool_call: ToolCall
    partial: AssistantSnapshot


DoneReason = Literal["stop", "length", "toolUse", "interrupted"]
ErrorReason = Literal["aborted", "error"]
type ProviderErrorKind = Literal[
    "config_error",
    "auth_error",
    "content_safety",
    "not_found",
    "bad_request",
    "context_overflow",
    "rate_limit",
    "server_error",
    "timeout",
    "network_error",
    "empty_response",
    "provider_error",
]


class AssistantRetryEvent(WireModel):
    """描述模型请求在首字输出前遇到可重试错误并准备退避重试的中间事件。"""

    type: Literal["retry"] = "retry"
    attempt: int
    max_attempts: int
    delay_seconds: float
    error_kind: ProviderErrorKind
    status_code: int | None = None


class AssistantDoneEvent(WireModel):
    type: Literal["done"] = "done"
    reason: DoneReason
    message: AssistantSnapshot


class AssistantErrorEvent(WireModel):
    """描述模型请求在完成前异常结束的终态事件。"""

    type: Literal["error"] = "error"
    reason: ErrorReason
    error: AssistantSnapshot
    error_kind: ProviderErrorKind = "provider_error"
    status_code: int | None = None
    retry_attempts: int = 0


type AssistantMessageEvent = Annotated[
    AssistantStartEvent
    | TextStartEvent
    | TextDeltaEvent
    | TextEndEvent
    | ThinkingStartEvent
    | ThinkingDeltaEvent
    | ThinkingEndEvent
    | ToolCallStartEvent
    | ToolCallDeltaEvent
    | ToolCallEndEvent
    | AssistantRetryEvent
    | AssistantDoneEvent
    | AssistantErrorEvent,
    Field(discriminator="type"),
]
