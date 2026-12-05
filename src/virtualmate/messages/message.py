"""定义用户、助手和工具结果消息，以及各自允许的内容块与校验规则。"""

from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    NonNegativeInt,
    PositiveInt,
    model_validator,
)


def require_visible_text(value: str) -> str:
    """拒绝空白用户输入，校验通过后返回原始文本。"""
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
        """按顺序合并内容块校验用户输入，允许单个块为空。"""
        require_visible_text("".join(block.text for block in self.content))
        return self


class Usage(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    input_tokens: NonNegativeInt
    output_tokens: NonNegativeInt
    cached_tokens: NonNegativeInt | None = None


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
        """要求至少有一段非空文本或一次工具调用。"""
        if not any(
            isinstance(block, ToolCallContent) or block.text for block in self.content
        ):
            raise ValueError("助手消息没有内容。")
        return self


class ImageAttachment(BaseModel):
    """仅在运行期内存中随工具结果流转的瞬态图片载荷，禁止持久化。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    mime_type: Literal["image/png", "image/jpeg", "image/webp", "image/gif"]
    data_base64: str = Field(min_length=1)
    width: PositiveInt
    height: PositiveInt
    label: str = ""


class ToolResult(BaseModel):
    """承载工具输出、失败标记、可序列化执行元数据与可选瞬态图片载荷。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    content: tuple[TextContent, ...]
    is_error: bool = False
    metadata: dict[str, JsonValue] = Field(default_factory=dict)
    ephemeral_images: tuple[ImageAttachment, ...] = Field(default=(), exclude=True)

    @classmethod
    def from_text(
        cls,
        text: str,
        *,
        is_error: bool = False,
        metadata: dict[str, JsonValue] | None = None,
    ) -> "ToolResult":
        """用一个文本块构造工具结果，并为省略的元数据提供独立空字典。"""
        return cls(
            content=(TextContent(text=text),),
            is_error=is_error,
            metadata=metadata or {},
        )


class ToolResultMessage(ToolResult):
    """为工具结果附加调用与消息标识，严禁携带瞬态图片载荷。"""

    role: Literal["tool"] = "tool"
    message_id: str
    tool_call_id: str
    name: str
    is_error: bool = Field()

    @model_validator(mode="after")
    def reject_ephemeral_images(self) -> Self:
        """禁止将瞬态图片载荷写入可持久化的 ToolResultMessage。"""
        if self.ephemeral_images:
            raise ValueError("ToolResultMessage 不允许携带 ephemeral_images。")
        return self


type Message = Annotated[
    UserMessage | AssistantMessage | ToolResultMessage, Field(discriminator="role")
]


def message_text(message: Message) -> str:
    """按原顺序拼接文本块，跳过结构化工具调用。"""
    return "".join(
        block.text for block in message.content if isinstance(block, TextContent)
    )
