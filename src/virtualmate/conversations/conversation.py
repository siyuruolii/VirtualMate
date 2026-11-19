"""定义对话的身份、角色归属和创建时间，会话记录项另有独立结构。"""

from pydantic import BaseModel, ConfigDict


class Conversation(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    id: str
    role_id: str
    created_at: str
