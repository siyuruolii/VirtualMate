"""定义运行轨迹数据结构、上下文预算模型、边界事实与观察者/存储协议。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal, Protocol, Self
from uuid import uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    NonNegativeFloat,
    NonNegativeInt,
    PositiveInt,
    model_validator,
)

from virtualmate.messages import ContextMessage

from ..context import (
    CompactionTrigger,
    estimate_message_chars,
    estimate_message_token_units,
    tokens_from_units,
)
from ..events import AgentEvent

type TraceStatus = Literal["ok", "error", "cancelled"]
type SpanOperation = Literal[
    "invoke_agent",
    "user_persistence",
    "context",
    "compaction",
    "memory_flush",
    "memory_consolidation",
    "chat",
    "tool_approval",
    "execute_tool",
    "subagent_chat",
    "subagent_execute_tool",
    "persistence",
]
type RunTrigger = Literal[
    "send", "continue", "retry", "direct", "consolidate", "wakeup", "subagent"
]
type StopReason = Literal[
    "completed",
    "length",
    "content_filter",
    "cancelled",
    "max_requests",
    "model_error",
    "context_overflow",
    "incomplete_tool_call",
    "persistence_error",
    "internal_error",
]
type ErrorType = Literal[
    "denied",
    "invalid_args",
    "tool_error",
    "interrupted",
    "request_limit",
    "incomplete_call",
    "model_error",
    "context_overflow",
    "compaction_error",
    "storage_error",
    "validation_error",
    "unexpected_error",
]
type SpanFinishReason = Literal[
    "stop", "length", "tool_calls", "content_filter", "error", "interrupted"
]
type PersistenceKind = Literal[
    "user_message", "messages", "tool_result_pruned", "compaction"
]

_UTC_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


def format_utc_timestamp(value: datetime) -> str:
    """将时间格式化为固定宽度 UTC ISO-8601 字符串，便于词典序比较。"""
    return value.astimezone(UTC).strftime(_UTC_TIMESTAMP_FORMAT)


def parse_utc_timestamp(value: str) -> datetime:
    """解析固定宽度 UTC ISO-8601 字符串为带时区的 datetime。"""
    return datetime.strptime(value, _UTC_TIMESTAMP_FORMAT).replace(tzinfo=UTC)


def utc_now_iso() -> str:
    """返回当前 UTC 时间的固定宽度 ISO-8601 字符串。"""
    return format_utc_timestamp(datetime.now(UTC))


def advance_utc_iso(started_at: str, elapsed_ms: float) -> str:
    """按起点时间与非负耗时推算结束时间戳，保证结束时间不早于起点。"""
    start_dt = parse_utc_timestamp(started_at)
    return format_utc_timestamp(start_dt + timedelta(milliseconds=max(0.0, elapsed_ms)))


def _new_span_id() -> str:
    """生成 16 位十六进制 Span 标识。"""
    return uuid4().hex[:16]


@dataclass(frozen=True)
class TraceCaptureConfig:
    """运行轨迹内容捕获开关与截断上限，默认严格关闭正文采集。"""

    capture_content: bool = False
    max_text_chars: int = 2000
    max_tool_chars: int = 1000


class ContextBudget(BaseModel):
    """纯数值上下文预算指标；零正文模式下安全记录，用于监控与压缩评估。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    instructions_chars: NonNegativeInt
    memory_count: NonNegativeInt
    memory_chars: NonNegativeInt
    history_message_count: NonNegativeInt
    history_chars: NonNegativeInt
    tool_definition_count: NonNegativeInt
    tool_definitions_chars: NonNegativeInt
    total_input_chars: NonNegativeInt
    estimated_input_tokens: NonNegativeInt
    compaction_applied: bool = False
    dropped_message_count: NonNegativeInt = 0
    pruned_tool_result_count: NonNegativeInt = 0
    pruned_chars: NonNegativeInt = 0
    compacted_message_count: NonNegativeInt = 0
    summary_chars: NonNegativeInt = 0


def build_context_budget(
    *,
    instructions_chars: int,
    memory_count: int,
    memory_chars: int,
    messages: Sequence[ContextMessage],
    tool_definition_count: int,
    tool_definitions_chars: int,
    base_token_units: int | None = None,
    compaction_applied: bool = False,
    dropped_message_count: int = 0,
    pruned_tool_result_count: int = 0,
    pruned_chars: int = 0,
    compacted_message_count: int = 0,
    summary_chars: int = 0,
) -> ContextBudget:
    """汇总系统指令、记忆、历史、摘要与工具声明字符数及校准 token，构造上下文预算指标。"""
    history_chars = sum(estimate_message_chars(message) for message in messages)
    total_input_chars = (
        instructions_chars + history_chars + summary_chars + tool_definitions_chars
    )
    resolved_base_units = (
        base_token_units
        if base_token_units is not None
        else instructions_chars + summary_chars + tool_definitions_chars
    )
    total_token_units = resolved_base_units + sum(
        estimate_message_token_units(message) for message in messages
    )
    return ContextBudget(
        instructions_chars=instructions_chars,
        memory_count=memory_count,
        memory_chars=memory_chars,
        history_message_count=len(messages),
        history_chars=history_chars,
        tool_definition_count=tool_definition_count,
        tool_definitions_chars=tool_definitions_chars,
        total_input_chars=total_input_chars,
        estimated_input_tokens=tokens_from_units(total_token_units),
        compaction_applied=compaction_applied,
        dropped_message_count=dropped_message_count,
        pruned_tool_result_count=pruned_tool_result_count,
        pruned_chars=pruned_chars,
        compacted_message_count=compacted_message_count,
        summary_chars=summary_chars,
    )


class InvokeAgentPayload(BaseModel):
    """根调用跨度的可选正文预览，仅在显式开启内容捕获时构造。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    type: Literal["invoke_agent"] = "invoke_agent"
    user_input_preview: str | None = None
    final_reply_preview: str | None = None
    truncated: bool = False


class ContextPayload(BaseModel):
    """上下文组装跨度的可选正文预览，仅在显式开启内容捕获时构造。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    type: Literal["context"] = "context"
    instructions_preview: str | None = None
    instructions_truncated: bool = False
    user_input_preview: str | None = None
    user_input_truncated: bool = False


class ChatPayload(BaseModel):
    """单轮模型调用跨度的可选正文与工具名预览。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    type: Literal["chat"] = "chat"
    reply_preview: str | None = None
    reply_truncated: bool = False
    tool_calls_requested: tuple[str, ...] = ()


class ExecuteToolPayload(BaseModel):
    """单次工具调用跨度的可选脱敏参数与输出摘要。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    type: Literal["execute_tool"] = "execute_tool"
    tool_args: dict[str, JsonValue] | str | None = None
    tool_args_truncated: bool = False
    tool_result_summary: str | None = None
    tool_result_truncated: bool = False


class CompactionPayload(BaseModel):
    """滚动摘要压缩跨度的可选正文预览，仅在显式开启内容捕获时构造。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    type: Literal["compaction"] = "compaction"
    summary_preview: str | None = None
    summary_truncated: bool = False


type SpanPayload = Annotated[
    InvokeAgentPayload
    | ContextPayload
    | CompactionPayload
    | ChatPayload
    | ExecuteToolPayload,
    Field(discriminator="type"),
]


class TraceSpan(BaseModel):
    """对齐 OpenTelemetry GenAI 语义的单个执行跨度。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    span_id: str
    parent_span_id: str | None = None
    sequence: NonNegativeInt
    operation: SpanOperation
    name: str
    status: TraceStatus
    error_type: ErrorType | None = None
    round_number: PositiveInt | None = None
    started_at: str
    ended_at: str
    elapsed_ms: NonNegativeFloat
    ttft_ms: NonNegativeFloat | None = None
    model: str | None = None
    finish_reason: SpanFinishReason | None = None
    input_tokens: NonNegativeInt | None = None
    output_tokens: NonNegativeInt | None = None
    cached_tokens: NonNegativeInt | None = None
    tool_name: str | None = None
    tool_call_id: str | None = None
    tool_is_error: bool | None = None
    context_budget: ContextBudget | None = None
    attributes: dict[str, JsonValue] = Field(default_factory=dict)
    payload: SpanPayload | None = None


class RunTrace(BaseModel):
    """单次 Agent 运行的完整结构化轨迹。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    run_id: str
    trace_id: str
    role_id: str | None = None
    conversation_id: str | None = None
    trigger: RunTrigger = "direct"
    status: TraceStatus
    stop_reason: StopReason
    started_at: str
    ended_at: str
    elapsed_ms: NonNegativeFloat
    model: str | None = None
    input_tokens: NonNegativeInt | None = None
    output_tokens: NonNegativeInt | None = None
    cached_tokens: NonNegativeInt | None = None
    round_count: NonNegativeInt = 0
    tool_call_count: NonNegativeInt = 0
    tool_error_count: NonNegativeInt = 0
    message_ids: tuple[str, ...] = ()
    memory_ids: tuple[str, ...] = ()
    context_budget: ContextBudget | None = None
    content_captured: bool = False
    attributes: dict[str, JsonValue] = Field(default_factory=dict)
    spans: tuple[TraceSpan, ...]

    @model_validator(mode="after")
    def validate_invariants(self) -> Self:
        """强制校验根跨度拓扑完整性及零正文模式下禁止任何 SpanPayload。"""
        if not self.content_captured and any(
            span.payload is not None for span in self.spans
        ):
            raise ValueError("content_captured=False 时所有 span.payload 必须为 None。")
        if not self.spans:
            raise ValueError("RunTrace 至少应包含根 invoke_agent 跨度。")
        roots = [span for span in self.spans if span.parent_span_id is None]
        if (
            len(roots) != 1
            or roots[0].operation != "invoke_agent"
            or roots[0].sequence != 0
        ):
            raise ValueError(
                "RunTrace 必须以 sequence=0 且无父节点的 invoke_agent 作为唯一根跨度。"
            )
        span_ids = {span.span_id for span in self.spans}
        sequences = [span.sequence for span in self.spans]
        if len(set(sequences)) != len(sequences):
            raise ValueError("同一 RunTrace 内的 span sequence 不能重复。")
        for span in self.spans:
            if span.parent_span_id is not None and span.parent_span_id not in span_ids:
                raise ValueError(
                    f"引用了不存在的 parent_span_id: {span.parent_span_id}"
                )
        return self


@dataclass(frozen=True)
class ContextPrepared:
    """由 harness 在组装完模型输入后发出的只读上下文边界事实。

    ``base_token_units`` 记录首轮完整模型输入（系统指令、工具声明与初始历史）的
    token 单位总数，供 ``TraceObserver`` 跨轮增量估算 ``estimated_input_tokens``。
    """

    run_id: str
    started_at: str
    ended_at: str
    elapsed_ms: float
    message_ids: tuple[str, ...]
    memory_ids: tuple[str, ...]
    context_budget: ContextBudget
    instructions: str = ""
    latest_user_text: str | None = None
    base_token_units: int = 0
    newly_pruned_tool_result_ids: tuple[str, ...] = ()
    attributes: dict[str, JsonValue] = field(default_factory=dict)


@dataclass(frozen=True)
class PersistenceRecorded:
    """由应用层在消息写库完成后发出的只读持久化边界事实。"""

    operation: Literal["user_persistence", "persistence"]
    status: TraceStatus
    started_at: str
    ended_at: str
    elapsed_ms: float
    round_number: int | None = None
    saved_message_ids: tuple[str, ...] = ()
    error_type: ErrorType | None = None
    persistence_kind: PersistenceKind | None = None


@dataclass(frozen=True)
class CompactionRecorded:
    """由运行时在每次摘要压缩或降级截断结束后发出的只读边界事实。"""

    run_id: str
    trigger: CompactionTrigger
    outcome: Literal["compacted", "fallback_truncated", "cancelled", "error"]
    started_at: str
    ended_at: str
    elapsed_ms: float
    round_number: int | None = None
    newly_compacted_message_count: int = 0
    total_compacted_message_count: int = 0
    kept_message_count: int = 0
    dropped_message_count: int = 0
    read_file_count: int = 0
    modified_file_count: int = 0
    first_kept_message_id: str | None = None
    previous_compaction_entry_id: str | None = None
    compaction_entry_id: str | None = None
    summary_chars: int = 0
    before_estimated_tokens: int = 0
    after_estimated_tokens: int = 0
    rolling: bool = False
    rejected_reason: str | None = None
    error_type: ErrorType | None = None
    model: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_tokens: int | None = None
    summary_text: str | None = None
    updated_context_budget: ContextBudget | None = None
    updated_base_token_units: int = 0


@dataclass(frozen=True)
class MemoryFlushRecorded:
    """由运行时在 Pre-Compaction Flush 结束后发出的只读零正文元数据边界事实。"""

    run_id: str
    trigger: CompactionTrigger
    outcome: Literal["ok", "cancelled", "error"]
    started_at: str
    ended_at: str
    elapsed_ms: float
    round_number: int | None = None
    saved_count: int = 0
    archived_count: int = 0
    deduplicated_count: int = 0
    rejected_count: int = 0
    skipped_count: int = 0
    written_memory_ids: tuple[str, ...] = ()
    error_type: ErrorType | None = None
    model: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_tokens: int | None = None


@dataclass(frozen=True)
class MemoryConsolidationRecorded:
    """由运行时或应用层在记忆整理结束后发出的只读零正文元数据边界事实。"""

    run_id: str
    trigger: Literal["manual", "compaction"]
    outcome: Literal["ok", "cancelled", "error"]
    started_at: str
    ended_at: str
    elapsed_ms: float
    round_number: int | None = None
    merged_source_count: int = 0
    created_count: int = 0
    archived_count: int = 0
    circuit_breaker_tripped: bool = False
    written_memory_ids: tuple[str, ...] = ()
    error_type: ErrorType | None = None
    model: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_tokens: int | None = None


@dataclass(frozen=True)
class SubagentRecorded:
    """由只读子代理在隔离运行结束后发出的嵌套轨迹与用量边界事实。"""

    run_id: str
    parent_tool_call_id: str | None
    tool_name: str
    status: TraceStatus
    stop_reason: StopReason
    started_at: str
    ended_at: str
    elapsed_ms: float
    round_count: int = 0
    tool_call_count: int = 0
    tool_error_count: int = 0
    model: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_tokens: int | None = None
    error_type: ErrorType | None = None
    spans: tuple[TraceSpan, ...] = ()


class RunObserver(Protocol):
    """外部事件流订阅者契约，接收上下文、压缩、记忆治理、子代理、持久化与标准运行事件。"""

    def on_context(self, fact: ContextPrepared) -> None:
        """接收一次上下文组装完成事实。"""
        ...

    def on_compaction(self, fact: CompactionRecorded) -> None:
        """接收一次滚动摘要压缩或降级截断事实。"""
        ...

    def on_memory_flush(self, fact: MemoryFlushRecorded) -> None:
        """接收一次 Pre-Compaction Flush 记忆冲刷边界事实。"""
        return None

    def on_memory_consolidation(self, fact: MemoryConsolidationRecorded) -> None:
        """接收一次记忆整理执行边界事实。"""
        return None

    def on_subagent(self, fact: SubagentRecorded) -> None:
        """接收一次只读子代理嵌套执行边界事实。"""
        return None

    def on_event(self, event: AgentEvent) -> None:
        """接收一条运行循环发布的 AgentEvent。"""
        ...

    def on_persistence(self, fact: PersistenceRecorded) -> None:
        """接收一次数据库持久化结果事实。"""
        ...


class TraceSink(Protocol):
    """运行轨迹写入接口，隔离运行时与具体存储实现。"""

    def record(self, trace: RunTrace) -> None:
        """持久化或记录一次完整运行的轨迹。"""
        ...
