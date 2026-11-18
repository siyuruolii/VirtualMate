from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from virtualmate.messages import Message


class Conversation(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    id: str
    role_id: str
    created_at: str


class MessageEntry(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    entry_id: str
    conversation_id: str
    position: Annotated[int, Field(gt=0)]
    created_at: str
    message: Message
