"""定义桌面请求、操作参数、结果与通知的结构和严格校验规则。"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from virtualmate.application import ChatHistory, ChatUpdate
from virtualmate.conversations import MessageEntry
from virtualmate.messages import UserText
from virtualmate.role_memory import MemoryText, RoleMemory
from virtualmate.roles import (
    OptionalExampleDialogue,
    OptionalRoleRelationship,
    OptionalRoleSummary,
    Role,
    RoleName,
    Soul,
)


class Params(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class CreateRole(Params):
    name: RoleName
    soul: Soul
    summary: OptionalRoleSummary = None
    relationship: OptionalRoleRelationship = None
    example_dialogue: OptionalExampleDialogue = None


class ForRole(Params):
    role_id: str


class UpdateRole(ForRole):
    name: RoleName
    soul: Soul
    summary: OptionalRoleSummary = None
    relationship: OptionalRoleRelationship = None
    example_dialogue: OptionalExampleDialogue = None


class SendMessage(ForRole):
    text: UserText


class AddMemory(ForRole):
    text: MemoryText


class DeleteMemory(ForRole):
    memory_id: str


class UpdateMemory(DeleteMemory):
    text: MemoryText


class StopRun(Params):
    run_id: str


class Request(Params):
    id: int
    method: Literal[
        "roles.list",
        "roles.get",
        "roles.create",
        "roles.update",
        "roles.delete",
        "messages.list",
        "chat.history",
        "chat.send",
        "chat.continue",
        "chat.retry",
        "chat.stop",
        "memories.list",
        "memories.add",
        "memories.update",
        "memories.delete",
    ]
    params: dict[str, object] = Field(default_factory=dict)


type Result = (
    Role
    | RoleMemory
    | str
    | ChatHistory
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


class Notification(Params):
    update: ChatUpdate
