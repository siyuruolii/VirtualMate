"""定义桌面请求、操作参数、结果与通知的结构和严格校验规则。"""

from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from virtualmate.agent import ApprovalDetails
from virtualmate.application import (
    ChatHistory,
    ChatUpdate,
    EnqueueInputResult,
    PendingInputMode,
    PendingInputsState,
)
from virtualmate.conversations import ConversationPreview, MessageEntry
from virtualmate.messages import MAX_USER_IMAGES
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
    AvatarFilename,
    OptionalExampleDialogue,
    OptionalRoleRelationship,
    OptionalRoleSummary,
    OptionalWorkspaceDir,
    RoleName,
    Soul,
)
from virtualmate.settings import (
    AllowedDir,
    GlobalCapabilitySettings,
    HttpBaseUrl,
    ModelDisplayName,
    ModelIdentifier,
    ModelProfileId,
    OptionalModelProfileId,
    ProviderPreset,
    ReasoningEffort,
)
from virtualmate.tasks import BackgroundTaskView

MAX_CHAT_IMAGE_BASE64_CHARS = 28_000_000
MAX_CHAT_IMAGE_LABEL_CHARS = 256

type ApiKeyChange = Literal["keep", "replace", "clear"]

type AvatarBase64 = Annotated[
    str, StringConstraints(min_length=1, max_length=MAX_BASE64_CHARS)
]

type ChatImageBase64 = Annotated[
    str, StringConstraints(min_length=1, max_length=MAX_CHAT_IMAGE_BASE64_CHARS)
]

type ChatImageLabel = Annotated[
    str, StringConstraints(max_length=MAX_CHAT_IMAGE_LABEL_CHARS)
]


def _coerce_json_tuple(value: object) -> object:
    """允许将 JSON 反序列化产生的列表转换为元组，同时保留严格类型校验。"""
    if isinstance(value, list):
        return tuple(value)
    return value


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


class CreateRole(Params):
    """创建角色的请求参数。"""

    name: RoleName
    soul: Soul
    summary: OptionalRoleSummary = None
    relationship: OptionalRoleRelationship = None
    example_dialogue: OptionalExampleDialogue = None
    avatar_base64: AvatarBase64 | None = None
    workspace_dir: OptionalWorkspaceDir = None


class ForRole(Params):
    """按角色标识定位资源的通用请求参数。"""

    role_id: str


class ForTask(ForRole):
    """按角色与后台任务标识定位单个后台任务的请求参数。"""

    task_id: str


class UpdateRole(ForRole):
    """更新角色资料、头像与可选工作区目录的请求参数。"""

    name: RoleName
    soul: Soul
    summary: OptionalRoleSummary = None
    relationship: OptionalRoleRelationship = None
    example_dialogue: OptionalExampleDialogue = None
    avatar: AvatarChange = Field(default_factory=KeepAvatar)
    workspace_dir: OptionalWorkspaceDir = None


class RoleView(Params):
    """桌面端返回的角色视图，包含领域角色字段及当前生效工作区路径。"""

    id: str
    name: RoleName
    soul: Soul
    summary: OptionalRoleSummary = None
    relationship: OptionalRoleRelationship = None
    example_dialogue: OptionalExampleDialogue = None
    avatar: AvatarFilename | None = None
    workspace_dir: str | None = None
    effective_workspace_dir: str
    created_at: str
    updated_at: str


class ChatImageUpload(Params):
    """单张聊天图片上传请求载荷，限制 Base64 正文与可选标签长度。"""

    base64: ChatImageBase64
    label: ChatImageLabel = ""


class SendMessage(ForRole):
    """发送用户聊天消息（支持纯文本、纯图片或图文混发）的请求参数。"""

    text: str = ""
    images: Annotated[
        tuple[ChatImageUpload, ...],
        Field(max_length=MAX_USER_IMAGES),
        BeforeValidator(_coerce_json_tuple),
    ] = ()

    @model_validator(mode="after")
    def validate_text_or_images(self) -> Self:
        """无图片附件时要求至少包含非空白文本，保留空消息中文错误提示。"""
        if not self.text.strip() and not self.images:
            raise ValueError("请输入消息。")
        return self


class EnqueueInput(ForRole):
    """发送或入队用户消息（空闲时立即启动，运行中按 steer/queue 入队）的请求参数。"""

    text: str
    mode: PendingInputMode = "queue"

    @model_validator(mode="after")
    def validate_non_empty_text(self) -> Self:
        """要求入队或转向消息包含非空白文本，保留中文空消息提示。"""
        if not self.text.strip():
            raise ValueError("请输入消息。")
        return self


class UpdatePendingInput(ForRole):
    """修改内存中单条待发消息的文本内容或投递模式（steer/queue）的请求参数。"""

    input_id: str
    text: str | None = None
    mode: PendingInputMode | None = None

    @model_validator(mode="after")
    def validate_update_fields(self) -> Self:
        """要求至少提供一个更新字段，且若提供 text 则不能为空白。"""
        if self.text is None and self.mode is None:
            raise ValueError("请至少提供 text 或 mode 中之一。")
        if self.text is not None and not self.text.strip():
            raise ValueError("请输入消息。")
        return self


class RemovePendingInput(ForRole):
    """从内存中移除指定角色单条或全部待发消息的请求参数（input_id 为空时清空）。"""

    input_id: str | None = None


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


class UpdateSettings(Params):
    """更新应用级全局能力开关、信任目录白名单与可选模型请求轮次上限的请求参数。"""

    allowed_directories: list[AllowedDir] = Field(default_factory=list)
    workspace_read_enabled: bool = True
    workspace_write_enabled: bool = True
    web_enabled: bool = True
    host_command_enabled: bool = False
    max_model_requests: Annotated[int, Field(ge=1, le=1000)] | None = None


class DesktopSettingsState(Params):
    """返回桌面全局能力配置及环境变量工作区覆盖路径提示。"""

    settings: GlobalCapabilitySettings
    project_root_override: str | None = None


class ModelProfileView(Params):
    """向桌面渲染层展示的模型配置视图，仅包含密钥存在状态与脱敏提示，绝无明文密钥。"""

    id: str
    name: ModelDisplayName
    provider: ProviderPreset
    base_url: HttpBaseUrl
    model_id: ModelIdentifier
    context_window: Annotated[int, Field(gt=0)] | None = None
    supports_vision: bool = False
    supports_reasoning: bool = False
    has_api_key: bool = False
    api_key_hint: str | None = None


class EnvModelFallbackView(Params):
    """描述未配置 UI 模型时的环境变量兜底激活状态与安全摘要，绝不暴露原始密钥。"""

    active: bool
    has_api_key: bool
    model_id: str
    base_url: str
    vision_enabled: bool


class ModelsState(Params):
    """返回全局模型配置列表、激活选择、环境变量兜底摘要与本机密钥加密可用状态。"""

    models: list[ModelProfileView]
    active_chat_model_id: str | None = None
    reasoning_effort: ReasoningEffort = "off"
    vision_model_id: str | None = None
    env_fallback: EnvModelFallbackView
    encryption_available: bool = True


class CreateModel(Params):
    """新增模型配置及可选初始 API 密钥的请求参数。"""

    id: OptionalModelProfileId = None
    name: ModelDisplayName
    provider: ProviderPreset
    base_url: HttpBaseUrl
    model_id: ModelIdentifier
    context_window: Annotated[int, Field(gt=0)] | None = None
    supports_vision: bool = False
    supports_reasoning: bool = False
    api_key: str | None = None


class UpdateModel(Params):
    """更新既有模型配置及密钥保留/替换/清除策略的请求参数。"""

    id: ModelProfileId
    name: ModelDisplayName
    provider: ProviderPreset
    base_url: HttpBaseUrl
    model_id: ModelIdentifier
    context_window: Annotated[int, Field(gt=0)] | None = None
    supports_vision: bool = False
    supports_reasoning: bool = False
    api_key_change: ApiKeyChange = "keep"
    api_key: str | None = None


class DeleteModel(Params):
    """删除指定模型配置的请求参数。"""

    id: ModelProfileId


class SelectModels(Params):
    """更新全局激活聊天模型、思考强度与独立识图模型的请求参数。"""

    active_chat_model_id: OptionalModelProfileId = None
    reasoning_effort: ReasoningEffort | None = None
    vision_model_id: OptionalModelProfileId = None


class TestModelConnection(Params):
    """发起最小连通性探针测试的请求参数，支持已保存模型或表单临时参数。"""

    id: OptionalModelProfileId = None
    base_url: HttpBaseUrl | None = None
    model_id: ModelIdentifier | None = None
    api_key: str | None = None
    api_key_change: ApiKeyChange = "keep"
    timeout_seconds: Annotated[float, Field(gt=0, le=60)] = 15.0


class ModelTestResult(Params):
    """模型连接探针测试的受控响应结果。"""

    ok: bool
    latency_ms: int
    message: str


class HydrateModelSecrets(Params):
    """仅限 Electron 主进程内部调用的内存凭据批量水合参数。"""

    secrets: dict[ModelProfileId, str] = Field(default_factory=dict)
    replace: bool = True
    encryption_available: bool = True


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
        "chat.previews",
        "chat.send",
        "chat.enqueue",
        "chat.pending_update",
        "chat.pending_remove",
        "chat.pending_resume",
        "chat.continue",
        "chat.retry",
        "chat.stop",
        "chat.resolve_approval",
        "chat.pending_approvals",
        "tasks.list",
        "tasks.get",
        "tasks.stop",
        "settings.get",
        "settings.update",
        "models.state",
        "models.create",
        "models.update",
        "models.delete",
        "models.select",
        "models.test",
        "models.hydrate_secrets",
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
    RoleView
    | RoleMemory
    | MemoryMaintenanceState
    | DesktopSettingsState
    | ModelsState
    | ModelTestResult
    | str
    | ChatHistory
    | PendingInputsState
    | EnqueueInputResult
    | dict[str, ApprovalDetails]
    | dict[str, ConversationPreview]
    | list[RoleView]
    | list[RoleMemory]
    | list[MessageEntry]
    | BackgroundTaskView
    | list[BackgroundTaskView]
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
