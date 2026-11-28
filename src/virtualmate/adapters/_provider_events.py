"""定义适配器内部解析用的供应商流式事件模型。"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field
from pydantic import JsonValue as JSONValue

from virtualmate.agent.provider_events import AssistantSnapshot, ProviderErrorKind
from virtualmate.messages import ToolCallContent as ToolCall


class ProviderResponseStartEvent(BaseModel):
    """The provider has started a model response."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["response_start"] = "response_start"
    model: str
    response_provider: str | None = None


class ProviderRetryEvent(BaseModel):
    """The provider adapter is retrying a transient request failure."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["retry"] = "retry"
    attempt: int
    max_attempts: int
    delay_seconds: float
    message: str
    data: dict[str, JSONValue] | None = None


class ProviderTextDeltaEvent(BaseModel):
    """A streamed text fragment from the provider."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["text_delta"] = "text_delta"
    delta: str


class ProviderThinkingDeltaEvent(BaseModel):
    """A streamed thinking/reasoning fragment from the provider."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["thinking_delta"] = "thinking_delta"
    delta: str


class ProviderToolCallEvent(BaseModel):
    """A complete tool call requested by the model."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["tool_call"] = "tool_call"
    tool_call: ToolCall


class ProviderResponseEndEvent(BaseModel):
    """The provider has completed a model response."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["response_end"] = "response_end"
    message: AssistantSnapshot
    finish_reason: str | None = None


class ProviderErrorEvent(BaseModel):
    """可由 Agent 层感知并分类处理的供应商级错误事件。"""

    model_config = ConfigDict(extra="forbid")

    type: Literal["error"] = "error"
    message: str = "Provider stream failed"
    data: dict[str, JSONValue] | None = None
    response_provider: str | None = None
    error_kind: ProviderErrorKind = "provider_error"


type ProviderEvent = Annotated[
    (
        ProviderResponseStartEvent
        | ProviderRetryEvent
        | ProviderTextDeltaEvent
        | ProviderThinkingDeltaEvent
        | ProviderToolCallEvent
        | ProviderResponseEndEvent
        | ProviderErrorEvent
    ),
    Field(discriminator="type"),
]
