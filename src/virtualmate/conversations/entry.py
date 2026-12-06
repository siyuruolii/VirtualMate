"""定义统一只增会话记录流中的各类记录项模型，以对话内位置保持事实顺序。"""

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from virtualmate.messages import Message

type CompactionEntryTrigger = Literal["watermark", "inter_round", "overflow"]
type PersonaChangedField = Literal["name", "soul", "relationship", "example_dialogue"]
type MemoryUpdateAction = Literal[
    "added", "updated", "archived", "restored", "pinned", "unpinned", "deleted"
]
type MemoryUpdateCategory = Literal[
    "preference", "profile", "relationship", "project", "note"
]
type SystemEventTrust = Literal["trusted", "workspace", "external"]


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


class CompactionEntry(BaseModel):
    """记录一次将早期对话压缩为结构化滚动摘要的只增上下文边界事实。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    type: Literal["compaction"] = "compaction"
    entry_id: str
    conversation_id: str
    position: Annotated[int, Field(gt=0)]
    created_at: str
    summary: str = Field(min_length=1)
    first_kept_message_id: str = Field(min_length=1)
    compacted_message_count: Annotated[int, Field(gt=0)]
    previous_compaction_entry_id: str | None = None
    trigger: CompactionEntryTrigger = "watermark"
    tokens_before: Annotated[int, Field(ge=0)] = 0
    tokens_after: Annotated[int, Field(ge=0)] = 0
    read_files: tuple[str, ...] = ()
    modified_files: tuple[str, ...] = ()

    @field_validator("summary", "first_kept_message_id")
    @classmethod
    def _validate_required_non_blank(cls, value: str) -> str:
        """校验摘要正文与首条保留消息标识均为非空白字符串。"""
        if not value.strip():
            raise ValueError("摘要正文和首条保留消息标识不能为空。")
        return value

    @field_validator("previous_compaction_entry_id")
    @classmethod
    def _validate_previous_compaction_entry_id(cls, value: str | None) -> str | None:
        """校验前置压缩记录标识在提供时为非空白字符串。"""
        if value is not None and not value.strip():
            raise ValueError("前置压缩记录标识不能为空。")
        return value

    @field_validator("read_files", "modified_files")
    @classmethod
    def _validate_file_paths(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """校验工作区文件路径集合中的每一项均为非空白字符串。"""
        if any(not item.strip() for item in value):
            raise ValueError("工作区文件路径不能为空。")
        return value


class PersonaUpdatedEntry(BaseModel):
    """记录一次对话中途变更角色人设字段的只增内部边界事实。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    type: Literal["persona_updated"] = "persona_updated"
    entry_id: str
    conversation_id: str
    position: Annotated[int, Field(gt=0)]
    created_at: str
    changed_fields: tuple[PersonaChangedField, ...] = Field(min_length=1)
    name: str = Field(min_length=1)
    relationship: str | None = None

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        """校验更新后的角色名称为非空白字符串。"""
        if not value.strip():
            raise ValueError("角色名称不能为空。")
        return value

    @field_validator("relationship")
    @classmethod
    def _validate_relationship(cls, value: str | None) -> str | None:
        """校验可选关系设定在提供时为非空白字符串。"""
        if value is not None and not value.strip():
            raise ValueError("关系设定不能为空白字符串。")
        return value


class MemoryUpdatedEntry(BaseModel):
    """记录一次用户在记忆面板手动变更记忆的只增内部边界事实。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    type: Literal["memory_updated"] = "memory_updated"
    entry_id: str
    conversation_id: str
    position: Annotated[int, Field(gt=0)]
    created_at: str
    action: MemoryUpdateAction
    memory_id: str
    category: MemoryUpdateCategory | None = None
    text: str | None = None
    pinned: bool | None = None
    expires_at: str | None = None

    @model_validator(mode="after")
    def _validate_payload_invariants(self) -> Self:
        """校验记忆标识非空白，以及 deleted 零正文约束与非删除条目的必填字段。"""
        if not self.memory_id.strip():
            raise ValueError("记忆标识不能为空。")
        if self.action == "deleted":
            if (
                self.category is not None
                or self.text is not None
                or self.pinned is not None
                or self.expires_at is not None
            ):
                raise ValueError("物理删除记录不得携带分类、正文、置顶或过期字段。")
            return self
        if self.text is None or not self.text.strip():
            raise ValueError("非删除记忆变更记录必须提供非空白正文。")
        if self.expires_at is not None and not self.expires_at.strip():
            raise ValueError("记忆过期时间不能为空白字符串。")
        return self


class SystemEventItem(BaseModel):
    """表示折叠在单条 SystemEventEntry 中的单笔已消费异步事件摘要。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    event_id: str
    source: str
    kind: str
    trust: SystemEventTrust
    summary: str
    task_id: str | None = None
    payload_json: str = "{}"
    created_at: str

    @field_validator("event_id", "source", "kind", "summary", "created_at")
    @classmethod
    def _validate_required_non_blank(cls, value: str) -> str:
        """校验系统事件必填文本字段均为非空白字符串。"""
        if not value.strip():
            raise ValueError("系统事件必填字段不能为空白字符串。")
        return value

    @field_validator("task_id")
    @classmethod
    def _validate_optional_task_id(cls, value: str | None) -> str | None:
        """校验可选关联任务标识在提供时为非空白字符串。"""
        if value is not None and not value.strip():
            raise ValueError("关联任务标识不能为空白字符串。")
        return value


class SystemEventEntry(BaseModel):
    """记录一批已被消费的异步/后台唤醒事件的只增内部时间线事实（对 UI 与 FTS5 不可见）。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    type: Literal["system_event"] = "system_event"
    entry_id: str
    conversation_id: str
    position: Annotated[int, Field(gt=0)]
    created_at: str
    events: tuple[SystemEventItem, ...] = Field(min_length=1)
    effective_trust: SystemEventTrust


type ConversationEntry = Annotated[
    MessageEntry
    | ToolResultPrunedEntry
    | CompactionEntry
    | PersonaUpdatedEntry
    | MemoryUpdatedEntry
    | SystemEventEntry,
    Field(discriminator="type"),
]


class HistorySearchHit(BaseModel):
    """表示历史对话 FTS5 检索命中的消息记录或邻近上下文窗口片段。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    entry_id: str
    position: Annotated[int, Field(gt=0)]
    created_at: str
    role: Literal["user", "assistant"]
    excerpt: str
    matched: bool


class ConversationPreview(BaseModel):
    """封装角色最近一条用户或助手消息的轻量只读摘要与时间戳。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    role_id: str
    preview_text: str | None = None
    last_message_at: str | None = None
