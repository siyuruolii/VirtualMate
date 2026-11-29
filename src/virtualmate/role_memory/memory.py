"""定义角色记忆治理模型、维护状态与增量整理计划的纯 Pydantic v2 契约。"""

from datetime import date
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

type MemoryCategory = Literal[
    "preference", "profile", "relationship", "project", "note"
]
type MemoryStatus = Literal["active", "archived"]
type MemoryMutationAction = Literal["created", "evolved", "merged", "deduplicated"]

type MemoryText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)
]
type MemoryKeyword = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=24)
]


def _validate_memory_keywords(value: tuple[str, ...]) -> tuple[str, ...]:
    """按忽略大小写顺序去重关键词，并校验总数不超过 8 个。"""
    deduped: list[str] = []
    seen: set[str] = set()
    for item in value:
        key = item.casefold()
        if key not in seen:
            seen.add(key)
            deduped.append(item)
    if len(deduped) > 8:
        raise ValueError("每条记忆最多包含 8 个检索关键词。")
    return tuple(deduped)


def _validate_iso_date(value: str) -> str:
    """校验 YYYY-MM-DD 字符串对应合法日历日期。"""
    date.fromisoformat(value)
    return value


type MemoryKeywords = Annotated[
    tuple[MemoryKeyword, ...], AfterValidator(_validate_memory_keywords)
]
type IsoDate = Annotated[
    str,
    StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}$"),
    AfterValidator(_validate_iso_date),
]
type TtlDays = Annotated[int, Field(ge=1, le=365)]


class RoleMemory(BaseModel):
    """表示属于单个角色的统一结构化长期记忆或近期便签条目。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    id: str
    role_id: str
    category: MemoryCategory = "preference"
    text: MemoryText
    keywords: MemoryKeywords = ()
    status: MemoryStatus = "active"
    pinned: bool = False
    superseded_by: str | None = None
    source_entry_id: str | None = None
    expires_at: IsoDate | None = None
    created_at: str
    updated_at: str
    last_recalled_at: str | None = None

    @model_validator(mode="after")
    def _validate_invariants(self) -> Self:
        """校验单条记忆的过期分类约束与归档替代指针一致性。"""
        if not self.id.strip():
            raise ValueError("记忆标识不能为空。")
        if self.expires_at is not None and self.category != "note":
            raise ValueError("仅 note 分类允许设置过期日期。")
        if self.status == "active" and self.superseded_by is not None:
            raise ValueError("活跃记忆不能设置 superseded_by。")
        if self.status == "archived" and self.superseded_by == self.id:
            raise ValueError("记忆的 superseded_by 不能指向自身。")
        return self


class MemoryMutationResult(BaseModel):
    """描述一次受控记忆写入或合并的结果动作与受影响记录标识。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    action: MemoryMutationAction
    memory: RoleMemory
    archived_ids: tuple[str, ...] = ()


class MemoryMaintenanceState(BaseModel):
    """汇总角色记忆的最近整理时间、新增写入计数与推荐整理状态。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    last_consolidated_at: str | None = None
    writes_since_consolidation: Annotated[int, Field(ge=0)] = 0
    active_count: Annotated[int, Field(ge=0)] = 0
    should_recommend_consolidation: bool = False


class ConsolidationMergeOp(BaseModel):
    """声明整理计划中将一条或多条现有记忆演进合并为新条目的增量操作。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    replaces_ids: Annotated[tuple[str, ...], Field(min_length=1)]
    text: MemoryText
    category: MemoryCategory
    keywords: MemoryKeywords = ()
    pinned: bool = False
    expires_at: IsoDate | None = None
    ttl_days: TtlDays | None = None

    @field_validator("replaces_ids")
    @classmethod
    def _validate_replaces_ids(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """校验合并来源记忆标识均为非空白字符串。"""
        if any(not item.strip() for item in value):
            raise ValueError("合并来源记忆标识不能为空。")
        return value


class ConsolidationArchiveOp(BaseModel):
    """声明整理计划中将指定失效或过度泛化记忆移入已归档的增量操作。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    memory_id: str

    @field_validator("memory_id")
    @classmethod
    def _validate_memory_id(cls, value: str) -> str:
        """校验待归档记忆标识为非空白字符串。"""
        if not value.strip():
            raise ValueError("待归档记忆标识不能为空。")
        return value


class ConsolidationPlan(BaseModel):
    """承载记忆整理生成的一组受保护增量合并与归档指令。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    merges: tuple[ConsolidationMergeOp, ...] = ()
    archives: tuple[ConsolidationArchiveOp, ...] = ()


class MemoryConsolidationResult(BaseModel):
    """报告单事务记忆整理的统计结果、新增/归档标识与熔断提示。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    merged_source_count: Annotated[int, Field(ge=0)] = 0
    created_count: Annotated[int, Field(ge=0)] = 0
    archived_count: Annotated[int, Field(ge=0)] = 0
    created_ids: tuple[str, ...] = ()
    archived_ids: tuple[str, ...] = ()
    circuit_breaker_tripped: bool = False
    warning: str | None = None
