from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from virtualmate.application import SendResult
from virtualmate.conversations import MessageEntry
from virtualmate.messages import UserText
from virtualmate.role_memory import MemoryText, RoleMemory
from virtualmate.roles import Role, RoleName, Soul


class Params(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class CreateRole(Params):
    name: RoleName
    soul: Soul


class ForRole(Params):
    role_id: str


class SendMessage(ForRole):
    text: UserText


class AddMemory(ForRole):
    text: MemoryText


class DeleteMemory(ForRole):
    memory_id: str


class UpdateMemory(DeleteMemory):
    text: MemoryText


class Request(Params):
    id: int
    method: Literal[
        "roles.list",
        "roles.create",
        "messages.list",
        "chat.send",
        "memories.list",
        "memories.add",
        "memories.update",
        "memories.delete",
    ]
    params: dict[str, object] = Field(default_factory=dict)


type Result = (
    Role
    | RoleMemory
    | SendResult
    | list[Role]
    | list[RoleMemory]
    | list[MessageEntry]
    | None
)


class Success(Params):
    id: int
    result: Result


class Failure(Params):
    id: int | None
    error: str
