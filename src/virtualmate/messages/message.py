"""定义用户、助手和工具结果消息，以及各自允许的内容块与校验规则。"""

import re
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    NonNegativeInt,
    PositiveInt,
    field_validator,
    model_validator,
)


def require_visible_text(value: str) -> str:
    """拒绝空白用户输入，校验通过后返回原始文本。"""
    if not value.strip():
        raise ValueError("请输入消息。")
    return value


type UserText = Annotated[str, AfterValidator(require_visible_text)]

MAX_USER_IMAGES = 4
MAX_IMAGE_LABEL_CHARS = 120
ATTACHMENT_FILENAME_RE = re.compile(r"^[0-9a-f]{32}\.(png|jpg|webp|gif)\Z")


def _validate_image_filename(value: str) -> str:
    """校验托管图片附件文件名格式，拒绝路径穿越、大小写或非法扩展名。"""
    if ATTACHMENT_FILENAME_RE.fullmatch(value) is None:
        raise ValueError("无效的图片文件名。")
    return value


def _normalize_image_label(value: str) -> str:
    """折叠图片标签中的空白与控制字符，并安全截断至上限长度。"""
    cleaned = " ".join(value.split())
    if len(cleaned) > MAX_IMAGE_LABEL_CHARS:
        return cleaned[:MAX_IMAGE_LABEL_CHARS].rstrip()
    return cleaned


class TextContent(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    type: Literal["text"] = "text"
    text: str


class ImageContent(BaseModel):
    """引用本地托管目录中单张用户聊天图片附件的轻量元数据，严禁包含 Base64 正文。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    type: Literal["image"] = "image"
    filename: Annotated[str, AfterValidator(_validate_image_filename)]
    mime_type: Literal["image/png", "image/jpeg", "image/webp", "image/gif"]
    width: PositiveInt
    height: PositiveInt
    label: Annotated[str, AfterValidator(_normalize_image_label)] = ""


class ToolCallContent(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    type: Literal["tool_call"] = "tool_call"
    tool_call_id: str
    name: str
    arguments: dict[str, JsonValue]


type UserContent = Annotated[TextContent | ImageContent, Field(discriminator="type")]
type Content = Annotated[TextContent | ToolCallContent, Field(discriminator="type")]


class UserMessage(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    role: Literal["user"] = "user"
    message_id: str
    content: Annotated[tuple[UserContent, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def validate_user_content(self) -> Self:
        """要求至少包含非空白文本或图片附件，且单条消息最多附带 4 张图片。"""
        image_count = sum(
            1 for block in self.content if isinstance(block, ImageContent)
        )
        if image_count > MAX_USER_IMAGES:
            raise ValueError(f"单条消息最多只能发送 {MAX_USER_IMAGES} 张图片。")
        if image_count == 0:
            require_visible_text(
                "".join(
                    block.text
                    for block in self.content
                    if isinstance(block, TextContent)
                )
            )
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


class SystemEventMessage(BaseModel):
    """表示仅用于模型上下文投影的内部系统/后台事件消息，严禁作为用户气泡暴露给界面。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    role: Literal["system_event"] = "system_event"
    message_id: str
    content: Annotated[tuple[TextContent, ...], Field(min_length=1)]
    trust: Literal["trusted", "workspace", "external"] = "trusted"
    sources: tuple[str, ...] = ()
    local_tainted: bool = False
    result_urls: tuple[str, ...] = ()

    @field_validator("message_id")
    @classmethod
    def _validate_message_id(cls, value: str) -> str:
        """校验系统事件消息标识为非空白字符串。"""
        if not value.strip():
            raise ValueError("系统事件消息标识不能为空。")
        return value

    @field_validator("sources")
    @classmethod
    def _validate_sources(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """校验系统事件来源标识元组中的每一项均非空白字符串。"""
        if any(not item.strip() for item in value):
            raise ValueError("系统事件来源标识不能为空。")
        return value


type Message = Annotated[
    UserMessage | AssistantMessage | ToolResultMessage, Field(discriminator="role")
]
type ContextMessage = Annotated[
    UserMessage | AssistantMessage | ToolResultMessage | SystemEventMessage,
    Field(discriminator="role"),
]


def user_image_placeholder(image: ImageContent) -> str:
    """构造非活跃历史或无视觉回退路径使用的用户图片轻量文本占位。"""
    return f"[用户发送了图片（{image.mime_type}，{image.width}×{image.height}）]"


def message_text(message: ContextMessage) -> str:
    """按原顺序拼接文本块，跳过结构化工具调用与图片附件引用。"""
    return "".join(
        block.text for block in message.content if isinstance(block, TextContent)
    )
