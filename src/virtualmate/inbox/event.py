"""定义事件收件箱的纯 Pydantic v2 领域模型、信任等级与启动对账结果。"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

type _NonBlankText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1)
]
type InboxSource = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1)
]
type EventTrust = Literal["trusted", "workspace", "external"]
type InboxStatus = Literal["pending", "consumed", "expired", "dropped"]


class InboxEvent(BaseModel):
    """表示持久化在事件收件箱中的单条待投递或已处理唤醒事件。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    seq: Annotated[int, Field(gt=0)]
    id: _NonBlankText
    role_id: _NonBlankText
    source: InboxSource
    kind: _NonBlankText
    trust: EventTrust
    dedupe_key: str | None = None
    task_id: str | None = None
    deliver_on_restart: bool = False
    status: InboxStatus = "pending"
    payload_json: str = "{}"
    created_at: _NonBlankText
    consumed_at: str | None = None
    consumed_run_id: str | None = None
    consumed_entry_id: str | None = None

    @field_validator(
        "dedupe_key",
        "task_id",
        "consumed_at",
        "consumed_run_id",
        "consumed_entry_id",
    )
    @classmethod
    def _validate_optional_non_blank(cls, value: str | None) -> str | None:
        """校验可选关联标识或消费元数据在提供时不得为空白字符串。"""
        if value is not None and not value.strip():
            raise ValueError("可选事件关联字段或消费时间不能为空白字符串。")
        return value


class StartupInboxReconciliation(BaseModel):
    """记录冷启动对账期间过期处理的非跨重启事件标识与保留的待投递数量。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    expired_event_ids: tuple[str, ...] = ()
    retained_pending_count: Annotated[int, Field(ge=0)] = 0
