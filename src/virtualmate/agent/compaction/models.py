"""定义压缩治理数据结构、轮次压缩协议与领域无关的压缩前钩子契约。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal, Protocol

from virtualmate.adapters.provider import Model, ModelInput
from virtualmate.messages import ContextMessage

from ..context import CompactionTrigger, ToolResultPruningResult

type CompactionOutcome = Literal[
    "compacted", "fallback_truncated", "cancelled", "error"
]
type CompactionEventStatus = Literal["ok", "fallback", "error", "cancelled"]
type CompactionAttemptErrorType = Literal[
    "context_overflow", "compaction_error", "interrupted"
]

_UTC_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


def _utc_now_iso() -> str:
    """返回当前 UTC 时间的固定宽度 ISO-8601 字符串。"""
    return datetime.now(UTC).strftime(_UTC_TIMESTAMP_FORMAT)


def _advance_utc_iso(started_at: str, elapsed_ms: float) -> str:
    """按起点时间与非负耗时推算结束时间戳，保证结束时间不早于起点。"""
    start_dt = datetime.strptime(started_at, _UTC_TIMESTAMP_FORMAT).replace(tzinfo=UTC)
    return (start_dt + timedelta(milliseconds=max(0.0, elapsed_ms))).strftime(
        _UTC_TIMESTAMP_FORMAT
    )


@dataclass(frozen=True)
class BeforeCompactionContext:
    """主动摘要压缩前向外部前置钩子传递的只读前缀与运行上下文。"""

    trigger: CompactionTrigger
    round_number: int | None
    prefix: tuple[ContextMessage, ...]
    max_input_tokens: int
    model: Model
    stop: asyncio.Event


@dataclass(frozen=True)
class BeforeCompactionResult:
    """主动压缩前置钩子返回的取消状态与可选模型用量元数据。"""

    cancelled: bool = False
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_tokens: int | None = None
    model: str | None = None


type BeforeCompactionHook = Callable[
    [BeforeCompactionContext], Awaitable[BeforeCompactionResult | None]
]


@dataclass(frozen=True)
class CompactionAttempt:
    """记录单次摘要压缩尝试的统计、状态转换与可控摘要元数据。"""

    trigger: CompactionTrigger
    outcome: CompactionOutcome
    started_at: str
    ended_at: str
    elapsed_ms: float
    round_number: int | None = None
    newly_compacted_message_count: int = 0
    total_compacted_message_count: int = 0
    kept_message_count: int = 0
    dropped_message_count: int = 0
    total_dropped_message_count: int = 0
    read_files: tuple[str, ...] = ()
    modified_files: tuple[str, ...] = ()
    first_kept_message_id: str | None = None
    previous_compaction_entry_id: str | None = None
    compaction_entry_id: str | None = None
    summary: str | None = None
    summary_chars: int = 0
    before_estimated_tokens: int = 0
    after_estimated_tokens: int = 0
    rolling: bool = False
    rejected_reason: str | None = None
    error_type: CompactionAttemptErrorType | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_tokens: int | None = None
    model: str | None = None
    updated_messages: tuple[ContextMessage, ...] | None = None
    base_token_units: int = 0
    pruned_tool_result_count: int = 0
    pruned_chars: int = 0
    warning: str | None = None


@dataclass(frozen=True)
class CompactionStepResult:
    """压缩或超限恢复步骤向运行主循环返回的更新后请求与状态。"""

    request: ModelInput
    event_status: CompactionEventStatus
    warning: str | None = None
    error: str | None = None
    attempt: CompactionAttempt | None = None


@dataclass(frozen=True)
class BudgetRebaseSnapshot:
    """轮间历史裁剪后向轨迹层同步重算上下文预算所需的消息与统计快照。"""

    updated_messages: tuple[ContextMessage, ...]
    base_token_units: int
    total_dropped_message_count: int = 0
    total_compacted_message_count: int = 0
    pruned_tool_result_count: int = 0
    pruned_chars: int = 0
    summary_chars: int = 0


@dataclass(frozen=True)
class InitialContextResult:
    """首轮上下文初始化结果，包含初始模型请求、裁剪详情与摘要预算统计。"""

    context: ModelInput
    pruning: ToolResultPruningResult
    compacted_message_count: int = 0
    summary_chars: int = 0
    base_token_units: int = 0


class ContextCompactor(Protocol):
    """供运行主循环调用的轮前、轮间与超限恢复上下文治理接口。"""

    def prepare_before_round(
        self, request: ModelInput, *, round_number: int
    ) -> tuple[ModelInput, bool]:
        """在每轮发起模型请求前执行轮间裁剪并判断是否触发摘要压缩。"""
        ...

    async def compact_before_round(
        self,
        request: ModelInput,
        *,
        model: Model,
        stop: asyncio.Event,
        round_number: int | None,
    ) -> CompactionStepResult:
        """执行轮前或轮间主动摘要压缩，支持取消与失败降级截断。"""
        ...

    def can_recover_overflow(self, request: ModelInput, *, round_number: int) -> bool:
        """判断当前运行是否仍允许触发供应商上下文超限应急恢复。"""
        ...

    async def recover_overflow(
        self,
        request: ModelInput,
        *,
        model: Model,
        stop: asyncio.Event,
        round_number: int,
    ) -> CompactionStepResult:
        """在命中上下文超限后执行强制放宽裁剪与应急压缩恢复。"""
        ...

    def on_round_succeeded(self) -> None:
        """在任一模型轮次成功返回后重置连续超限恢复标记。"""
        ...
