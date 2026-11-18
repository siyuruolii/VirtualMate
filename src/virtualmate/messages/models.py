from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    NonNegativeInt,
    model_validator,
)


def require_visible_text(value: str) -> str:
    if not value.strip():
        raise ValueError("请输入消息。")
    return value


type UserText = Annotated[str, AfterValidator(require_visible_text)]


class TextContent(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    type: Literal["text"] = "text"
    text: str


class ToolCallContent(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    type: Literal["tool_call"] = "tool_call"
    tool_call_id: str
    name: str
    arguments: dict[str, JsonValue]


type Content = Annotated[TextContent | ToolCallContent, Field(discriminator="type")]


class UserMessage(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    role: Literal["user"] = "user"
    message_id: str
    content: Annotated[tuple[TextContent, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def validate_visible_text(self) -> Self:
        require_visible_text("".join(block.text for block in self.content))
        return self


class Usage(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    input_tokens: NonNegativeInt
    output_tokens: NonNegativeInt


class AssistantMessage(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    role: Literal["assistant"] = "assistant"
    message_id: str
    content: Annotated[tuple[Content, ...], Field(min_length=1)]
    model: str | None = None
    usage: Usage | None = None
    finish_reason: Literal[
        "stop", "length", "tool_calls", "content_filter", "error", "interrupted"
    ]

    @model_validator(mode="after")
    def validate_content(self) -> Self:
        if not any(
            isinstance(block, ToolCallContent) or block.text.strip()
            for block in self.content
        ):
            raise ValueError("助手消息没有内容。")
        return self


class ToolResultMessage(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    role: Literal["tool"] = "tool"
    message_id: str
    tool_call_id: str
    name: str
    content: tuple[TextContent, ...]
    is_error: bool


type Message = Annotated[
    UserMessage | AssistantMessage | ToolResultMessage, Field(discriminator="role")
]


def message_text(message: Message) -> str:
    return "".join(
        block.text for block in message.content if isinstance(block, TextContent)
    )
