"""定义后台任务注册表的纯 Pydantic v2 领域模型、状态枚举与启动对账结果。"""

from typing import Annotated, Final, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    StringConstraints,
    field_validator,
    model_validator,
)

type _NonBlankText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1)
]
type TaskKind = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
type RecoveryPolicy = Literal["ephemeral", "resumable"]
type TaskStatus = Literal[
    "pending",
    "running",
    "succeeded",
    "failed",
    "cancelled",
    "timed_out",
    "interrupted",
]

ACTIVE_TASK_STATUSES: Final[frozenset[TaskStatus]] = frozenset({"pending", "running"})
TERMINAL_TASK_STATUSES: Final[frozenset[TaskStatus]] = frozenset(
    {"succeeded", "failed", "cancelled", "timed_out", "interrupted"}
)


class BackgroundTask(BaseModel):
    """表示持久化在任务注册表中的单个后台任务完整状态与输出摘要。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    id: _NonBlankText
    role_id: _NonBlankText
    kind: TaskKind
    recovery_policy: RecoveryPolicy = "ephemeral"
    status: TaskStatus = "running"
    summary: _NonBlankText
    origin_run_id: str | None = None
    origin_tool_call_id: str | None = None
    metadata_json: str = "{}"
    output_tail: str = ""
    output_truncated: bool = False
    checkpoint_json: str | None = None
    exit_code: int | None = None
    error_message: str | None = None
    created_at: _NonBlankText
    started_at: str | None = None
    ended_at: str | None = None
    updated_at: _NonBlankText

    @field_validator("origin_run_id", "origin_tool_call_id", "started_at", "ended_at")
    @classmethod
    def _validate_optional_non_blank(cls, value: str | None) -> str | None:
        """校验可选标识或时间戳在提供时不得为空白字符串。"""
        if value is not None and not value.strip():
            raise ValueError("可选任务标识或时间戳不能为空白字符串。")
        return value

    @model_validator(mode="after")
    def _validate_status_invariants(self) -> Self:
        """校验活动状态与终态在 ended_at 字段上的一致性约束。"""
        if self.status in ACTIVE_TASK_STATUSES and self.ended_at is not None:
            raise ValueError("进行中的后台任务不能设置 ended_at。")
        if self.status not in ACTIVE_TASK_STATUSES and self.ended_at is None:
            raise ValueError("已结束的后台任务必须设置 ended_at。")
        return self


class BackgroundTaskView(BaseModel):
    """提供给工具与桌面协议消费的轻量只读后台任务视图。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    id: _NonBlankText
    role_id: _NonBlankText
    kind: TaskKind
    recovery_policy: RecoveryPolicy = "ephemeral"
    status: TaskStatus
    summary: _NonBlankText
    output_tail: str = ""
    output_truncated: bool = False
    exit_code: int | None = None
    error_message: str | None = None
    created_at: _NonBlankText
    started_at: str | None = None
    ended_at: str | None = None
    updated_at: _NonBlankText

    @classmethod
    def from_task(cls, task: BackgroundTask) -> Self:
        """将完整 BackgroundTask 记录投影为对外展示的轻量视图模型。"""
        return cls(
            id=task.id,
            role_id=task.role_id,
            kind=task.kind,
            recovery_policy=task.recovery_policy,
            status=task.status,
            summary=task.summary,
            output_tail=task.output_tail,
            output_truncated=task.output_truncated,
            exit_code=task.exit_code,
            error_message=task.error_message,
            created_at=task.created_at,
            started_at=task.started_at,
            ended_at=task.ended_at,
            updated_at=task.updated_at,
        )


class StartupTaskReconciliation(BaseModel):
    """记录冷启动对账期间中断的临时任务与保留恢复钩子的可恢复任务标识。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    interrupted_task_ids: tuple[str, ...] = ()
    resumable_task_ids: tuple[str, ...] = ()
