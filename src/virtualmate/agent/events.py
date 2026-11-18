from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from virtualmate.messages import AssistantMessage, TextContent, ToolCallContent, Usage

type CompletionReason = Literal["stop", "length", "tool_calls", "content_filter"]
type RunStatus = Literal["ok", "error", "cancelled"]
type ContentDelta = Annotated[
    TextContent | ToolCallContent, Field(discriminator="type")
]


class Event(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class ModelStarted(Event):
    type: Literal["model_started"] = "model_started"
    model: str


class ModelDelta(Event):
    type: Literal["model_delta"] = "model_delta"
    delta: ContentDelta


class ModelCompleted(Event):
    type: Literal["model_completed"] = "model_completed"
    finish_reason: CompletionReason
    usage: Usage | None = None


class ModelError(Event):
    type: Literal["model_error"] = "model_error"


type ModelEvent = Annotated[
    ModelStarted | ModelDelta | ModelCompleted | ModelError, Field(discriminator="type")
]


class RunEvent(Event):
    run_id: str


class RunStarted(RunEvent):
    type: Literal["run_started"] = "run_started"


class MessageStarted(RunEvent):
    type: Literal["message_started"] = "message_started"
    message_id: str


class MessageUpdated(RunEvent):
    type: Literal["message_updated"] = "message_updated"
    message_id: str
    delta: ContentDelta


class MessageEnded(RunEvent):
    type: Literal["message_ended"] = "message_ended"
    message_id: str
    message: AssistantMessage


class RunEnded(RunEvent):
    type: Literal["run_ended"] = "run_ended"
    status: RunStatus
    error: str | None = None
    warning: str | None = None


type AgentEvent = Annotated[
    RunStarted | MessageStarted | MessageUpdated | MessageEnded | RunEnded,
    Field(discriminator="type"),
]
