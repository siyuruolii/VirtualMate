"""定义运行轨迹模型、上下文预算、边界事实以及外部事件流观察者。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from time import perf_counter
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

from virtualmate.messages import (
    AssistantMessage,
    Message,
    ToolCallContent,
    ToolResultMessage,
    message_text,
)

from ._redaction import scrub_and_truncate_text, scrub_tool_args
from .context import (
    CompactionTrigger,
    estimate_message_chars,
    estimate_message_token_units,
    text_token_units,
    tokens_from_units,
)
from .events import (
    AgentEndEvent,
    AgentEvent,
    AgentStartEvent,
    MessageEndEvent,
    MessageStartEvent,
    MessageUpdateEvent,
    ToolExecutionEndEvent,
    ToolExecutionStartEvent,
    ToolExecutionUpdateEvent,
    TurnEndEvent,
    TurnStartEvent,
)
from .provider_events import AssistantSnapshot

type TraceStatus = Literal["ok", "error", "cancelled"]
type SpanOperation = Literal[
    "invoke_agent",
    "user_persistence",
    "context",
    "compaction",
    "memory_flush",
    "memory_consolidation",
    "chat",
    "execute_tool",
    "persistence",
]
type RunTrigger = Literal["send", "continue", "retry", "direct", "consolidate"]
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

_VALID_ERROR_TYPES: frozenset[str] = frozenset(
    (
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
    )
)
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
    messages: Sequence[Message],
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


class RunObserver(Protocol):
    """外部事件流订阅者契约，接收上下文、压缩、记忆治理、持久化与标准运行事件。"""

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


@dataclass
class _PendingChatSpan:
    """跟踪进行中单轮模型调用跨度的起止时间、首字延迟与预算。"""

    span_id: str
    sequence: int
    round_number: int
    started_at: str
    started_perf: float
    context_budget: ContextBudget | None
    first_token_perf: float | None = None
    model: str | None = None


@dataclass
class _PendingToolSpan:
    """跟踪进行中单次工具调用跨度的输入参数、进度计数与耗时。"""

    span_id: str
    sequence: int
    round_number: int | None
    tool_call_id: str
    tool_name: str
    args: dict[str, JsonValue]
    started_at: str
    started_perf: float
    progress_count: int = 0


def _coerce_error_type(
    raw: object, *, fallback: ErrorType | None = None
) -> ErrorType | None:
    """将 metadata 中的 error_type 收敛为受控枚举值，未知值回退到 fallback。"""
    if isinstance(raw, str) and raw in _VALID_ERROR_TYPES:
        return raw  # type: ignore[return-value]
    return fallback


def _tool_error_type_from_details(
    details: object, *, is_error: bool
) -> ErrorType | None:
    """从工具结果 details 提取受控错误分类，非错误结果返回 None。"""
    if not is_error:
        return None
    if isinstance(details, dict):
        extracted = _coerce_error_type(details.get("error_type"))
        if extracted is not None:
            return extracted
        if details.get("termination") == "cancelled":
            return "interrupted"
    return "tool_error"


class TraceObserver:
    """订阅边界事实与 AgentEvent 流的状态机，组装严格拓扑有序的 RunTrace。"""

    def __init__(
        self,
        run_id: str,
        *,
        trace_id: str | None = None,
        role_id: str | None = None,
        conversation_id: str | None = None,
        trigger: RunTrigger = "direct",
        capture: TraceCaptureConfig | None = None,
    ) -> None:
        """初始化单次运行的轨迹状态机，预留根跨度序号 0。"""
        self._run_id = run_id
        self._trace_id = trace_id or run_id
        self._role_id = role_id
        self._conversation_id = conversation_id
        self._trigger: RunTrigger = trigger
        self._capture = capture or TraceCaptureConfig()

        self._root_span_id = _new_span_id()
        self._next_sequence = 1
        self._run_started_at = utc_now_iso()
        self._run_started_perf = perf_counter()

        self._spans: list[TraceSpan] = []
        self._base_context: ContextPrepared | None = None
        self._last_round_budget: ContextBudget | None = None
        self._message_ids: tuple[str, ...] = ()
        self._memory_ids: tuple[str, ...] = ()
        self._latest_user_text: str | None = None
        self._final_reply_text: str | None = None

        self._extra_message_count = 0
        self._extra_history_chars = 0
        self._base_total_token_units = 0
        self._extra_token_units = 0

        self._pending_chat: _PendingChatSpan | None = None
        self._pending_tool: _PendingToolSpan | None = None
        self._started_tool_call_ids: set[str] = set()

        self._current_round: int | None = None
        self._round_count = 0
        self._tool_call_count = 0
        self._tool_error_count = 0

        self._last_model: str | None = None
        self._last_finish_reason: SpanFinishReason | None = None
        self._total_input_tokens = 0
        self._total_output_tokens = 0
        self._has_usage = False
        self._agent_end_status: TraceStatus | None = None

    def _take_sequence(self) -> int:
        """分配严格递增的子跨度序号。"""
        sequence = self._next_sequence
        self._next_sequence += 1
        return sequence

    def _round_context_budget(self) -> ContextBudget | None:
        """根据初始 ContextPrepared 与历史增量推算当前轮次的上下文预算。"""
        if self._base_context is None:
            return None
        base = self._base_context.context_budget
        if (
            self._extra_message_count == 0
            and self._extra_history_chars == 0
            and self._extra_token_units == 0
        ):
            return base
        history_chars = base.history_chars + self._extra_history_chars
        total_input_chars = (
            base.instructions_chars
            + history_chars
            + base.summary_chars
            + base.tool_definitions_chars
        )
        return ContextBudget(
            instructions_chars=base.instructions_chars,
            memory_count=base.memory_count,
            memory_chars=base.memory_chars,
            history_message_count=base.history_message_count
            + self._extra_message_count,
            history_chars=history_chars,
            tool_definition_count=base.tool_definition_count,
            tool_definitions_chars=base.tool_definitions_chars,
            total_input_chars=total_input_chars,
            estimated_input_tokens=tokens_from_units(
                self._base_total_token_units + self._extra_token_units
            ),
            compaction_applied=base.compaction_applied,
            dropped_message_count=base.dropped_message_count,
            pruned_tool_result_count=base.pruned_tool_result_count,
            pruned_chars=base.pruned_chars,
            compacted_message_count=base.compacted_message_count,
            summary_chars=base.summary_chars,
        )

    def _expand_root_start(self, started_at: str) -> None:
        """确保根跨度的起点时间不晚于任何已观察到的子跨度起点。"""
        if started_at < self._run_started_at:
            self._run_started_at = started_at

    def _close_pending_chat(
        self,
        *,
        status: TraceStatus,
        error_type: ErrorType | None,
        assistant: AssistantMessage | None = None,
    ) -> None:
        """闭合当前未结束的 chat 跨度，写入用量、TTFT 与可选正文预览。"""
        pending = self._pending_chat
        if pending is None:
            return
        self._pending_chat = None

        now_perf = perf_counter()
        elapsed_ms = max(0.0, (now_perf - pending.started_perf) * 1000.0)
        ended_at = advance_utc_iso(pending.started_at, elapsed_ms)

        model = pending.model
        finish_reason: SpanFinishReason | None = None
        input_tokens: int | None = None
        output_tokens: int | None = None
        ttft_ms: float | None = None
        payload: ChatPayload | None = None

        if pending.first_token_perf is not None:
            ttft_ms = max(
                0.0, (pending.first_token_perf - pending.started_perf) * 1000.0
            )

        if assistant is not None:
            model = assistant.model or model
            finish_reason = assistant.finish_reason
            if assistant.usage is not None:
                input_tokens = assistant.usage.input_tokens
                output_tokens = assistant.usage.output_tokens
                self._total_input_tokens += input_tokens
                self._total_output_tokens += output_tokens
                self._has_usage = True
            if ttft_ms is None and status != "error":
                ttft_ms = elapsed_ms
            if self._capture.capture_content:
                reply_text = message_text(assistant)
                reply_preview, reply_truncated = (
                    scrub_and_truncate_text(reply_text, self._capture.max_text_chars)
                    if reply_text
                    else (None, False)
                )
                tool_calls = tuple(
                    block.name
                    for block in assistant.content
                    if isinstance(block, ToolCallContent)
                )
                payload = ChatPayload(
                    reply_preview=reply_preview,
                    reply_truncated=reply_truncated,
                    tool_calls_requested=tool_calls,
                )
        else:
            if status == "error":
                finish_reason = "error"
            elif status == "cancelled":
                finish_reason = "interrupted"
            if self._capture.capture_content:
                payload = ChatPayload()

        if model is not None:
            self._last_model = model
        if finish_reason is not None:
            self._last_finish_reason = finish_reason

        chat_attributes: dict[str, JsonValue] = {}
        after_budget = self._round_context_budget()
        if pending.context_budget is not None and after_budget is not None:
            before_tokens = pending.context_budget.estimated_input_tokens
            after_tokens = after_budget.estimated_input_tokens
            chat_attributes["before_estimated_tokens"] = before_tokens
            chat_attributes["after_estimated_tokens"] = after_tokens
            chat_attributes["history_delta_tokens"] = after_tokens - before_tokens
            chat_attributes["history_delta_chars"] = (
                estimate_message_chars(assistant) if assistant is not None else 0
            )

        self._spans.append(
            TraceSpan(
                span_id=pending.span_id,
                parent_span_id=self._root_span_id,
                sequence=pending.sequence,
                operation="chat",
                name="chat",
                status=status,
                error_type=error_type,
                round_number=pending.round_number,
                started_at=pending.started_at,
                ended_at=ended_at,
                elapsed_ms=elapsed_ms,
                ttft_ms=ttft_ms,
                model=model,
                finish_reason=finish_reason,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                context_budget=pending.context_budget,
                attributes=chat_attributes,
                payload=payload,
            )
        )

    def _close_pending_tool(
        self,
        *,
        status: TraceStatus,
        error_type: ErrorType | None,
        is_error: bool,
        result_text: str | None = None,
    ) -> None:
        """闭合当前正在执行的 execute_tool 跨度，记录精确耗时与脱敏载荷。"""
        pending = self._pending_tool
        if pending is None:
            return
        self._pending_tool = None

        now_perf = perf_counter()
        elapsed_ms = max(0.0, (now_perf - pending.started_perf) * 1000.0)
        ended_at = advance_utc_iso(pending.started_at, elapsed_ms)

        self._tool_call_count += 1
        if is_error:
            self._tool_error_count += 1

        payload: ExecuteToolPayload | None = None
        if self._capture.capture_content:
            scrubbed_args, args_truncated = scrub_tool_args(
                pending.args, self._capture.max_tool_chars
            )
            result_summary, result_truncated = (
                scrub_and_truncate_text(result_text, self._capture.max_tool_chars)
                if result_text
                else (None, False)
            )
            payload = ExecuteToolPayload(
                tool_args=scrubbed_args,
                tool_args_truncated=args_truncated,
                tool_result_summary=result_summary,
                tool_result_truncated=result_truncated,
            )

        result_chars = len(result_text) if result_text is not None else 0
        tool_attributes: dict[str, JsonValue] = {
            "progress_count": pending.progress_count,
            "result_chars": result_chars,
        }
        if self._base_context is not None:
            before_units = self._base_total_token_units + self._extra_token_units
            result_units = text_token_units(result_text) if result_text else 0
            before_est = tokens_from_units(before_units)
            after_est = tokens_from_units(before_units + result_units)
            tool_attributes["before_estimated_tokens"] = before_est
            tool_attributes["after_estimated_tokens"] = after_est
            tool_attributes["delta_estimated_tokens"] = after_est - before_est

        self._spans.append(
            TraceSpan(
                span_id=pending.span_id,
                parent_span_id=self._root_span_id,
                sequence=pending.sequence,
                operation="execute_tool",
                name=f"execute_tool:{pending.tool_name}",
                status=status,
                error_type=error_type,
                round_number=pending.round_number,
                started_at=pending.started_at,
                ended_at=ended_at,
                elapsed_ms=elapsed_ms,
                tool_name=pending.tool_name,
                tool_call_id=pending.tool_call_id,
                tool_is_error=is_error,
                attributes=tool_attributes,
                payload=payload,
            )
        )

    def _record_skipped_tool_result(
        self, result: ToolResultMessage, round_number: int
    ) -> None:
        """为未进入执行器而被跳过的工具结果补齐零耗时 execute_tool 跨度。"""
        self._tool_call_count += 1
        if result.is_error:
            self._tool_error_count += 1

        error_type = _tool_error_type_from_details(
            result.metadata, is_error=result.is_error
        )
        span_status: TraceStatus = (
            "cancelled"
            if error_type == "interrupted"
            else ("error" if result.is_error else "ok")
        )
        timestamp = max(utc_now_iso(), self._run_started_at)
        raw_text = message_text(result)

        payload: ExecuteToolPayload | None = None
        if self._capture.capture_content:
            summary, summary_truncated = (
                scrub_and_truncate_text(raw_text, self._capture.max_tool_chars)
                if raw_text
                else (None, False)
            )
            payload = ExecuteToolPayload(
                tool_args=None,
                tool_args_truncated=False,
                tool_result_summary=summary,
                tool_result_truncated=summary_truncated,
            )

        self._spans.append(
            TraceSpan(
                span_id=_new_span_id(),
                parent_span_id=self._root_span_id,
                sequence=self._take_sequence(),
                operation="execute_tool",
                name=f"execute_tool:{result.name}",
                status=span_status,
                error_type=error_type,
                round_number=round_number,
                started_at=timestamp,
                ended_at=timestamp,
                elapsed_ms=0.0,
                tool_name=result.name,
                tool_call_id=result.tool_call_id,
                tool_is_error=result.is_error,
                attributes={"skipped": True, "result_chars": len(raw_text)},
                payload=payload,
            )
        )

    def on_persistence(self, fact: PersistenceRecorded) -> None:
        """记录 user_persistence 或 persistence 跨度。"""
        self._expand_root_start(fact.started_at)
        attributes: dict[str, JsonValue] = {
            "saved_count": len(fact.saved_message_ids),
        }
        if fact.persistence_kind is not None:
            attributes["persistence_kind"] = fact.persistence_kind
        if fact.saved_message_ids:
            attributes["saved_message_ids"] = list(fact.saved_message_ids)
        self._spans.append(
            TraceSpan(
                span_id=_new_span_id(),
                parent_span_id=self._root_span_id,
                sequence=self._take_sequence(),
                operation=fact.operation,
                name=fact.operation,
                status=fact.status,
                error_type=fact.error_type,
                round_number=fact.round_number,
                started_at=fact.started_at,
                ended_at=fact.ended_at,
                elapsed_ms=fact.elapsed_ms,
                attributes=attributes,
                payload=None,
            )
        )

    def on_context(self, fact: ContextPrepared) -> None:
        """记录 context 跨度并缓存基础上下文预算与标识。"""
        self._expand_root_start(fact.started_at)
        self._base_context = fact
        self._last_round_budget = fact.context_budget
        self._base_total_token_units = (
            fact.base_token_units
            if fact.base_token_units > 0
            else fact.context_budget.estimated_input_tokens * 4
        )
        self._message_ids = fact.message_ids
        self._memory_ids = fact.memory_ids
        self._latest_user_text = fact.latest_user_text

        payload: ContextPayload | None = None
        if self._capture.capture_content:
            instructions_preview, instructions_truncated = scrub_and_truncate_text(
                fact.instructions, self._capture.max_text_chars
            )
            user_input_preview, user_input_truncated = scrub_and_truncate_text(
                fact.latest_user_text, self._capture.max_text_chars
            )
            payload = ContextPayload(
                instructions_preview=instructions_preview,
                instructions_truncated=instructions_truncated,
                user_input_preview=user_input_preview,
                user_input_truncated=user_input_truncated,
            )

        self._spans.append(
            TraceSpan(
                span_id=_new_span_id(),
                parent_span_id=self._root_span_id,
                sequence=self._take_sequence(),
                operation="context",
                name="context",
                status="ok",
                started_at=fact.started_at,
                ended_at=fact.ended_at,
                elapsed_ms=fact.elapsed_ms,
                context_budget=fact.context_budget,
                attributes=dict(fact.attributes),
                payload=payload,
            )
        )

    def rebase_context_budget(
        self, budget: ContextBudget, base_token_units: int = 0
    ) -> None:
        """在轮间裁剪或压缩后重置基线上下文预算并清零累计历史增量。"""
        if self._base_context is not None:
            self._base_context = replace(
                self._base_context,
                context_budget=budget,
                base_token_units=base_token_units,
            )
        self._last_round_budget = budget
        self._base_total_token_units = (
            base_token_units
            if base_token_units > 0
            else budget.estimated_input_tokens * 4
        )
        self._extra_message_count = 0
        self._extra_history_chars = 0
        self._extra_token_units = 0

    def on_compaction(self, fact: CompactionRecorded) -> None:
        """记录 compaction 跨度，累计摘要用量并在上下文收缩时重置预算基准。"""
        self._expand_root_start(fact.started_at)
        if fact.input_tokens is not None or fact.output_tokens is not None:
            self._total_input_tokens += fact.input_tokens or 0
            self._total_output_tokens += fact.output_tokens or 0
            self._has_usage = True

        span_status: TraceStatus
        if fact.outcome == "compacted":
            span_status = "ok"
        elif fact.outcome == "cancelled":
            span_status = "cancelled"
        else:
            span_status = "error"

        attributes: dict[str, JsonValue] = {
            "trigger": fact.trigger,
            "outcome": fact.outcome,
            "newly_compacted_message_count": fact.newly_compacted_message_count,
            "total_compacted_message_count": fact.total_compacted_message_count,
            "kept_message_count": fact.kept_message_count,
            "dropped_message_count": fact.dropped_message_count,
            "read_file_count": fact.read_file_count,
            "modified_file_count": fact.modified_file_count,
            "summary_chars": fact.summary_chars,
            "before_estimated_tokens": fact.before_estimated_tokens,
            "after_estimated_tokens": fact.after_estimated_tokens,
            "rolling": fact.rolling,
        }
        if fact.first_kept_message_id is not None:
            attributes["first_kept_message_id"] = fact.first_kept_message_id
        if fact.previous_compaction_entry_id is not None:
            attributes["previous_compaction_entry_id"] = (
                fact.previous_compaction_entry_id
            )
        if fact.compaction_entry_id is not None:
            attributes["compaction_entry_id"] = fact.compaction_entry_id
        if fact.rejected_reason is not None:
            attributes["rejected_reason"] = fact.rejected_reason

        payload: CompactionPayload | None = None
        if self._capture.capture_content:
            summary_preview, summary_truncated = (
                scrub_and_truncate_text(fact.summary_text, self._capture.max_text_chars)
                if fact.summary_text
                else (None, False)
            )
            payload = CompactionPayload(
                summary_preview=summary_preview,
                summary_truncated=summary_truncated,
            )

        if fact.updated_context_budget is not None:
            self.rebase_context_budget(
                fact.updated_context_budget,
                base_token_units=fact.updated_base_token_units,
            )

        self._spans.append(
            TraceSpan(
                span_id=_new_span_id(),
                parent_span_id=self._root_span_id,
                sequence=self._take_sequence(),
                operation="compaction",
                name="compaction",
                status=span_status,
                error_type=fact.error_type,
                round_number=fact.round_number,
                started_at=fact.started_at,
                ended_at=fact.ended_at,
                elapsed_ms=fact.elapsed_ms,
                model=fact.model,
                input_tokens=fact.input_tokens,
                output_tokens=fact.output_tokens,
                context_budget=fact.updated_context_budget,
                attributes=attributes,
                payload=payload,
            )
        )

    def on_memory_flush(self, fact: MemoryFlushRecorded) -> None:
        """记录零正文 memory_flush 跨度并累计冲刷模型 token 用量。"""
        self._expand_root_start(fact.started_at)
        if fact.input_tokens is not None or fact.output_tokens is not None:
            self._total_input_tokens += fact.input_tokens or 0
            self._total_output_tokens += fact.output_tokens or 0
            self._has_usage = True

        span_status: TraceStatus = (
            "ok"
            if fact.outcome == "ok"
            else ("cancelled" if fact.outcome == "cancelled" else "error")
        )
        attributes: dict[str, JsonValue] = {
            "trigger": fact.trigger,
            "outcome": fact.outcome,
            "saved_count": fact.saved_count,
            "archived_count": fact.archived_count,
            "deduplicated_count": fact.deduplicated_count,
            "rejected_count": fact.rejected_count,
            "skipped_count": fact.skipped_count,
            "written_memory_ids": list(fact.written_memory_ids),
        }
        self._spans.append(
            TraceSpan(
                span_id=_new_span_id(),
                parent_span_id=self._root_span_id,
                sequence=self._take_sequence(),
                operation="memory_flush",
                name="memory_flush",
                status=span_status,
                error_type=fact.error_type,
                round_number=fact.round_number,
                started_at=fact.started_at,
                ended_at=fact.ended_at,
                elapsed_ms=fact.elapsed_ms,
                model=fact.model,
                input_tokens=fact.input_tokens,
                output_tokens=fact.output_tokens,
                attributes=attributes,
                payload=None,
            )
        )

    def on_memory_consolidation(self, fact: MemoryConsolidationRecorded) -> None:
        """记录零正文 memory_consolidation 跨度并累计整理模型 token 用量。"""
        self._expand_root_start(fact.started_at)
        if fact.input_tokens is not None or fact.output_tokens is not None:
            self._total_input_tokens += fact.input_tokens or 0
            self._total_output_tokens += fact.output_tokens or 0
            self._has_usage = True

        span_status: TraceStatus = (
            "ok"
            if fact.outcome == "ok"
            else ("cancelled" if fact.outcome == "cancelled" else "error")
        )
        attributes: dict[str, JsonValue] = {
            "trigger": fact.trigger,
            "outcome": fact.outcome,
            "merged_source_count": fact.merged_source_count,
            "created_count": fact.created_count,
            "archived_count": fact.archived_count,
            "circuit_breaker_tripped": fact.circuit_breaker_tripped,
            "written_memory_ids": list(fact.written_memory_ids),
        }
        self._spans.append(
            TraceSpan(
                span_id=_new_span_id(),
                parent_span_id=self._root_span_id,
                sequence=self._take_sequence(),
                operation="memory_consolidation",
                name="memory_consolidation",
                status=span_status,
                error_type=fact.error_type,
                round_number=fact.round_number,
                started_at=fact.started_at,
                ended_at=fact.ended_at,
                elapsed_ms=fact.elapsed_ms,
                model=fact.model,
                input_tokens=fact.input_tokens,
                output_tokens=fact.output_tokens,
                attributes=attributes,
                payload=None,
            )
        )

    def on_event(self, event: AgentEvent) -> None:
        """将标准 AgentEvent 流增量映射为有序跨度。"""
        match event:
            case AgentStartEvent():
                if not self._spans:
                    self._run_started_at = utc_now_iso()
                    self._run_started_perf = perf_counter()
            case TurnStartEvent(round_number=round_number):
                self._current_round = round_number
                self._round_count = max(self._round_count, round_number)
                round_budget = self._round_context_budget()
                if round_budget is not None:
                    self._last_round_budget = round_budget
                started_at = max(utc_now_iso(), self._run_started_at)
                self._pending_chat = _PendingChatSpan(
                    span_id=_new_span_id(),
                    sequence=self._take_sequence(),
                    round_number=round_number,
                    started_at=started_at,
                    started_perf=perf_counter(),
                    context_budget=round_budget,
                )
            case MessageStartEvent(message=AssistantSnapshot() as snapshot):
                if self._pending_chat is not None and snapshot.model is not None:
                    self._pending_chat.model = (
                        self._pending_chat.model or snapshot.model
                    )
            case MessageUpdateEvent(message=snapshot):
                if self._pending_chat is not None:
                    if self._pending_chat.first_token_perf is None:
                        self._pending_chat.first_token_perf = perf_counter()
                    if snapshot.model is not None:
                        self._pending_chat.model = snapshot.model
            case MessageEndEvent(message=message):
                self._extra_message_count += 1
                self._extra_history_chars += estimate_message_chars(message)
                self._extra_token_units += estimate_message_token_units(message)
                if isinstance(message, AssistantMessage):
                    if message.finish_reason == "interrupted":
                        chat_status: TraceStatus = "cancelled"
                        chat_error_type: ErrorType | None = None
                    elif message.finish_reason == "error":
                        chat_status = "error"
                        chat_error_type = "model_error"
                    else:
                        chat_status = "ok"
                        chat_error_type = None
                    self._close_pending_chat(
                        status=chat_status,
                        error_type=chat_error_type,
                        assistant=message,
                    )
            case ToolExecutionStartEvent(
                tool_call_id=tool_call_id, tool_name=tool_name, args=args
            ):
                self._started_tool_call_ids.add(tool_call_id)
                started_at = max(utc_now_iso(), self._run_started_at)
                self._pending_tool = _PendingToolSpan(
                    span_id=_new_span_id(),
                    sequence=self._take_sequence(),
                    round_number=self._current_round,
                    tool_call_id=tool_call_id,
                    tool_name=tool_name,
                    args=dict(args),
                    started_at=started_at,
                    started_perf=perf_counter(),
                )
            case ToolExecutionUpdateEvent(tool_call_id=tool_call_id):
                if (
                    self._pending_tool is not None
                    and self._pending_tool.tool_call_id == tool_call_id
                ):
                    self._pending_tool.progress_count += 1
            case ToolExecutionEndEvent(
                tool_call_id=tool_call_id, result=result, is_error=is_error
            ):
                if (
                    self._pending_tool is not None
                    and self._pending_tool.tool_call_id == tool_call_id
                ):
                    error_type = _tool_error_type_from_details(
                        result.details, is_error=is_error
                    )
                    tool_status: TraceStatus = (
                        "cancelled"
                        if error_type == "interrupted"
                        else ("error" if is_error else "ok")
                    )
                    result_text = "".join(block.text for block in result.content)
                    self._close_pending_tool(
                        status=tool_status,
                        error_type=error_type,
                        is_error=is_error,
                        result_text=result_text,
                    )
            case TurnEndEvent(
                round_number=round_number,
                status=turn_status,
                tool_results=tool_results,
                error_kind=error_kind,
            ):
                if self._pending_chat is not None:
                    turn_error_type: ErrorType | None = None
                    if turn_status == "error":
                        turn_error_type = (
                            "context_overflow"
                            if error_kind == "context_overflow"
                            else "model_error"
                        )
                    self._close_pending_chat(
                        status=turn_status,
                        error_type=turn_error_type,
                    )
                if self._pending_tool is not None:
                    self._close_pending_tool(
                        status=turn_status,
                        error_type=(
                            "interrupted"
                            if turn_status == "cancelled"
                            else (
                                "unexpected_error" if turn_status == "error" else None
                            )
                        ),
                        is_error=turn_status != "ok",
                    )
                for tool_result_msg in tool_results:
                    if tool_result_msg.tool_call_id not in self._started_tool_call_ids:
                        self._record_skipped_tool_result(tool_result_msg, round_number)
            case AgentEndEvent(messages=messages, status=end_status):
                self._agent_end_status = end_status
                for msg in reversed(messages):
                    if isinstance(msg, AssistantMessage):
                        text = message_text(msg)
                        if text:
                            self._final_reply_text = text
                            break
                if self._pending_chat is not None:
                    self._close_pending_chat(
                        status=end_status,
                        error_type="model_error" if end_status == "error" else None,
                    )
                if self._pending_tool is not None:
                    self._close_pending_tool(
                        status=end_status,
                        error_type=(
                            "interrupted"
                            if end_status == "cancelled"
                            else ("unexpected_error" if end_status == "error" else None)
                        ),
                        is_error=end_status != "ok",
                    )

    @staticmethod
    def _is_fatal_persistence_span(span: TraceSpan) -> bool:
        """判断持久化跨度是否属于会阻断对话运行的致命写入失败。"""
        if span.status != "error":
            return False
        kind = span.attributes.get("persistence_kind")
        if kind is not None:
            return kind in ("user_message", "messages")
        return span.operation == "user_persistence"

    def _infer_stop_reason(
        self, status: TraceStatus, error_type: ErrorType | None
    ) -> StopReason:
        """根据运行终态、错误分类及子跨度末状态推算闭环停止原因。"""
        if status == "cancelled":
            return "cancelled"
        if status == "ok":
            if self._last_finish_reason == "length":
                return "length"
            if self._last_finish_reason == "content_filter":
                return "content_filter"
            return "completed"

        span_errors = [span.error_type for span in self._spans if span.error_type]
        if error_type == "storage_error" or any(
            self._is_fatal_persistence_span(span) for span in self._spans
        ):
            return "persistence_error"
        if error_type == "request_limit" or "request_limit" in span_errors:
            return "max_requests"
        last_chat = next(
            (span for span in reversed(self._spans) if span.operation == "chat"),
            None,
        )
        if error_type == "context_overflow" or (
            last_chat is not None
            and last_chat.status == "error"
            and last_chat.error_type == "context_overflow"
        ):
            return "context_overflow"
        if error_type == "model_error" or any(
            span.operation in ("chat", "memory_consolidation")
            and span.status == "error"
            and span.error_type == "model_error"
            for span in self._spans
        ):
            return "model_error"
        if any(
            span.operation == "chat" and span.status == "error" for span in self._spans
        ):
            return "model_error"
        if error_type == "incomplete_call" or "incomplete_call" in span_errors:
            return "incomplete_tool_call"
        return "internal_error"

    def _infer_root_error_type(
        self,
        status: TraceStatus,
        stop_reason: StopReason,
        explicit_error_type: ErrorType | None,
    ) -> ErrorType | None:
        """在错误终态且未显式传入 error_type 时，从 stop_reason 映射根错误类型。"""
        if explicit_error_type is not None:
            return explicit_error_type
        if status != "error":
            return None
        mapping: dict[StopReason, ErrorType] = {
            "max_requests": "request_limit",
            "incomplete_tool_call": "incomplete_call",
            "persistence_error": "storage_error",
            "model_error": "model_error",
            "context_overflow": "context_overflow",
            "internal_error": "unexpected_error",
        }
        return mapping.get(stop_reason, "unexpected_error")

    def finalize(
        self,
        status: TraceStatus | None = None,
        *,
        stop_reason: StopReason | None = None,
        error_type: ErrorType | None = None,
    ) -> RunTrace:
        """闭合残余跨度并生成通过拓扑与隐私不变量校验的 RunTrace。"""
        resolved_status: TraceStatus = (
            status
            if status is not None
            else (
                self._agent_end_status
                if self._agent_end_status is not None
                else "error"
            )
        )
        if self._pending_chat is not None:
            self._close_pending_chat(
                status=resolved_status,
                error_type="model_error" if resolved_status == "error" else None,
            )
        if self._pending_tool is not None:
            self._close_pending_tool(
                status=resolved_status,
                error_type=(
                    "interrupted"
                    if resolved_status == "cancelled"
                    else ("unexpected_error" if resolved_status == "error" else None)
                ),
                is_error=resolved_status != "ok",
            )

        resolved_stop_reason = stop_reason or self._infer_stop_reason(
            resolved_status, error_type
        )
        resolved_error_type = self._infer_root_error_type(
            resolved_status, resolved_stop_reason, error_type
        )

        elapsed_ms = max(0.0, (perf_counter() - self._run_started_perf) * 1000.0)
        ended_at = advance_utc_iso(self._run_started_at, elapsed_ms)
        if self._spans:
            max_child_end = max(span.ended_at for span in self._spans)
            if max_child_end > ended_at:
                ended_at = max_child_end
                span_delta = (
                    parse_utc_timestamp(ended_at)
                    - parse_utc_timestamp(self._run_started_at)
                ).total_seconds() * 1000.0
                elapsed_ms = max(elapsed_ms, span_delta)

        root_payload: InvokeAgentPayload | None = None
        if self._capture.capture_content:
            user_preview, user_truncated = scrub_and_truncate_text(
                self._latest_user_text, self._capture.max_text_chars
            )
            reply_preview, reply_truncated = scrub_and_truncate_text(
                self._final_reply_text, self._capture.max_text_chars
            )
            root_payload = InvokeAgentPayload(
                user_input_preview=user_preview,
                final_reply_preview=reply_preview,
                truncated=user_truncated or reply_truncated,
            )

        input_tokens = self._total_input_tokens if self._has_usage else None
        output_tokens = self._total_output_tokens if self._has_usage else None
        root_budget = (
            self._base_context.context_budget
            if self._base_context is not None
            else None
        )
        run_budget = self._last_round_budget or root_budget

        root_span = TraceSpan(
            span_id=self._root_span_id,
            parent_span_id=None,
            sequence=0,
            operation="invoke_agent",
            name="invoke_agent",
            status=resolved_status,
            error_type=resolved_error_type,
            started_at=self._run_started_at,
            ended_at=ended_at,
            elapsed_ms=elapsed_ms,
            model=self._last_model,
            finish_reason=self._last_finish_reason,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            context_budget=root_budget,
            payload=root_payload,
        )

        return RunTrace(
            run_id=self._run_id,
            trace_id=self._trace_id,
            role_id=self._role_id,
            conversation_id=self._conversation_id,
            trigger=self._trigger,
            status=resolved_status,
            stop_reason=resolved_stop_reason,
            started_at=self._run_started_at,
            ended_at=ended_at,
            elapsed_ms=elapsed_ms,
            model=self._last_model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            round_count=self._round_count,
            tool_call_count=self._tool_call_count,
            tool_error_count=self._tool_error_count,
            message_ids=self._message_ids,
            memory_ids=self._memory_ids,
            context_budget=run_budget,
            content_captured=self._capture.capture_content,
            spans=(root_span, *self._spans),
        )
