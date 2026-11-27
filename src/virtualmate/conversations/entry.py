"""定义统一只增会话记录流中的各类记录项模型，以对话内位置保持事实顺序。"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from virtualmate.messages import Message


class MessageEntry(BaseModel):
    """承载对话中一条原始不可变会话消息的记录项。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    type: Literal["message"] = "message"
    entry_id: str
    conversation_id: str
    position: Annotated[int, Field(gt=0)]
    created_at: str
    message: Message


class ToolResultPrunedEntry(BaseModel):
    """记录一次历史工具结果正文已被折叠为占位的上下文事实。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    type: Literal["tool_result_pruned"] = "tool_result_pruned"
    entry_id: str
    conversation_id: str
    position: Annotated[int, Field(gt=0)]
    created_at: str
    target_message_ids: tuple[str, ...] = Field(min_length=1)

    @field_validator("target_message_ids")
    @classmethod
    def _validate_target_message_ids(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """校验目标消息标识均为非空白字符串。"""
        if any(not item.strip() for item in value):
            raise ValueError("裁剪目标消息标识不能为空。")
        return value


type ConversationEntry = Annotated[
    MessageEntry | ToolResultPrunedEntry,
    Field(discriminator="type"),
]
