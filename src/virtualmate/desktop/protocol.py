"""定义桌面请求、操作参数、结果与通知的结构和严格校验规则。"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from virtualmate.agent import ApprovalDetails
from virtualmate.application import (
    ChatHistory,
    ChatUpdate,
)
from virtualmate.conversations import MessageEntry
from virtualmate.messages import UserText
from virtualmate.role_memory import (
    IsoDate,
    MemoryCategory,
    MemoryKeyword,
    MemoryMaintenanceState,
    MemoryStatus,
    MemoryText,
    RoleMemory,
    TtlDays,
)
from virtualmate.roles import (
    MAX_BASE64_CHARS,
    CapabilityDomain,
    OptionalExampleDialogue,
    OptionalRoleRelationship,
    OptionalRoleSummary,
    OptionalRoleWorkspaceDir,
    Role,
    RoleCapabilities,
    RoleCapabilityPreset,
    RoleName,
    Soul,
)
from virtualmate.settings import GlobalCapabilitySettings

type AvatarBase64 = Annotated[
    str, StringConstraints(min_length=1, max_length=MAX_BASE64_CHARS)
]


class Params(BaseModel):
    """桌面协议请求、响应与通知的严格 Pydantic 基类。"""

    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class KeepAvatar(Params):
    """保持角色现有头像不变的更新选项。"""

    kind: Literal["keep"] = "keep"


class RemoveAvatar(Params):
    """移除角色现有头像的更新选项。"""

    kind: Literal["remove"]


class ReplaceAvatar(Params):
    """使用新 Base64 图片替换角色头像的更新选项。"""

    kind: Literal["replace"]
    base64: AvatarBase64


type AvatarChange = Annotated[
    KeepAvatar | RemoveAvatar | ReplaceAvatar, Field(discriminator="kind")
]


def _default_enabled_domains() -> list[CapabilityDomain]:
    """返回新角色默认最小能力域列表的独立副本。"""
    return ["core", "memory"]


class RoleCapabilitiesInput(Params):
    """接收 JSON 列表格式能力域并转换为领域 RoleCapabilities 的请求参数。"""

    preset: RoleCapabilityPreset = "companion"
    enabled_domains: list[CapabilityDomain] = Field(
        default_factory=_default_enabled_domains
    )
    workspace_dir: OptionalRoleWorkspaceDir = None

    def to_domain(self) -> RoleCapabilities:
        """转换为领域模型 RoleCapabilities，保留是否显式传入字段的归一化语义。"""
        payload: dict[str, object] = {}
        if "preset" in self.model_fields_set:
            payload["preset"] = self.preset
        if "enabled_domains" in self.model_fields_set:
            payload["enabled_domains"] = tuple(self.enabled_domains)
        if "workspace_dir" in self.model_fields_set:
            payload["workspace_dir"] = self.workspace_dir
        return RoleCapabilities.model_validate(payload)


class CreateRole(Params):
    """创建角色的请求参数。"""

    name: RoleName
    soul: Soul
    summary: OptionalRoleSummary = None
    relationship: OptionalRoleRelationship = None
    example_dialogue: OptionalExampleDialogue = None
    avatar_base64: AvatarBase64 | None = None
    capabilities: RoleCapabilitiesInput | None = None


class ForRole(Params):
    """按角色标识定位资源的通用请求参数。"""

    role_id: str


class UpdateRole(ForRole):
    """更新角色资料、能力配置与头像的请求参数。"""

    name: RoleName
    soul: Soul
    summary: OptionalRoleSummary = None
    relationship: OptionalRoleRelationship = None
    example_dialogue: OptionalExampleDialogue = None
    avatar: AvatarChange = Field(default_factory=KeepAvatar)
    capabilities: RoleCapabilitiesInput | None = None


class SendMessage(ForRole):
    """发送用户聊天消息的请求参数。"""

    text: UserText


class ListMemories(ForRole):
    """按状态、分类与可选检索词筛选角色记忆列表的请求参数。"""

    status: MemoryStatus | Literal["all"] = "active"
    category: MemoryCategory | None = None
    query: str | None = None


class AddMemory(ForRole):
    """新增角色记忆的请求参数，支持分类、关键词、置顶与 note 时效参数。"""

    text: MemoryText
    category: MemoryCategory = "preference"
    keywords: list[MemoryKeyword] = Field(default_factory=list)
    pinned: bool = False
    expires_at: IsoDate | None = None
    ttl_days: TtlDays | None = None


class DeleteMemory(ForRole):
    """按角色与记忆标识定位单条记忆的请求参数。"""

    memory_id: str


class UpdateMemory(DeleteMemory):
    """更新角色记忆内容与治理字段的请求参数。"""

    text: MemoryText
    category: MemoryCategory | None = None
    keywords: list[MemoryKeyword] | None = None
    pinned: bool | None = None
    expires_at: IsoDate | None = None
    ttl_days: TtlDays | None = None


class SetMemoryPinned(DeleteMemory):
    """切换单条角色记忆置顶状态的请求参数。"""

    pinned: bool


class StopRun(Params):
    """停止进行中对话或记忆整理任务的请求参数。"""

    run_id: str


class ResolveApproval(ForRole):
    """提交挂起工具调用审批裁决（仅批准或拒绝）的请求参数。"""

    run_id: str
    approval_id: str
    decision: Literal["approved", "rejected"]
    reason: str | None = None


class DesktopSettingsState(Params):
    """返回桌面全局能力配置及环境变量工作区覆盖路径提示。"""

    settings: GlobalCapabilitySettings
    project_root_override: str | None = None


class Request(Params):
    """桌面端通过标准输入发送的 JSON-RPC 风格请求包络。"""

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
        "chat.resolve_approval",
        "chat.pending_approvals",
        "settings.get",
        "settings.update",
        "memories.list",
        "memories.maintenance",
        "memories.add",
        "memories.update",
        "memories.set_pinned",
        "memories.archive",
        "memories.restore",
        "memories.delete",
        "memories.consolidate",
        "memories.consolidate_cancel",
    ]
    params: dict[str, object] = Field(default_factory=dict)


type Result = (
    Role
    | RoleMemory
    | MemoryMaintenanceState
    | DesktopSettingsState
    | str
    | ChatHistory
    | dict[str, ApprovalDetails]
    | list[Role]
    | list[RoleMemory]
    | list[MessageEntry]
    | None
)


class Success(Params):
    """桌面请求成功响应包络。"""

    id: int
    result: Result


class Failure(Params):
    """桌面请求失败响应包络。"""

    id: int | None
    error: str


class Notification(Params):
    """桌面后端主动向渲染器推送的异步通知包络。"""

    update: ChatUpdate
