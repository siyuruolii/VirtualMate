"""定义承载会话消息的记录项，以对话内的位置保持历史顺序。"""

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from virtualmate.messages import Message


class MessageEntry(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    entry_id: str
    conversation_id: str
    position: Annotated[int, Field(gt=0)]
    created_at: str
    message: Message
