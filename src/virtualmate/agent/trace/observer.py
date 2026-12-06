"""提供订阅边界事实与 AgentEvent 流并组装拓扑有序 RunTrace 的状态机观察者。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from time import perf_counter

from pydantic import JsonValue

from virtualmate.messages import AssistantMessage, ToolResultMessage, message_text

from ..context import (
    estimate_message_chars,
    estimate_message_token_units,
    text_token_units,
    tokens_from_units,
)
from ..events import (
    AgentEndEvent,
    AgentEvent,
    AgentStartEvent,
    MessageEndEvent,
    MessageStartEvent,
    MessageUpdateEvent,
    ModelRetryEvent,
    ToolApprovalRequestedEvent,
    ToolApprovalResolvedEvent,
    ToolExecutionEndEvent,
    ToolExecutionStartEvent,
    ToolExecutionUpdateEvent,
    TurnEndEvent,
    TurnStartEvent,
)
from ..permission import ApprovalOutcome
from ..provider_events import AssistantSnapshot, ProviderErrorKind
from ._inference import (
    build_chat_payload,
    build_compaction_payload,
    build_context_payload,
    build_execute_tool_payload,
    build_invoke_agent_payload,
    infer_root_error_type,
    infer_stop_reason,
    tool_error_type_from_details,
)
from .models import (
    CompactionRecorded,
    ContextBudget,
    ContextPrepared,
    ErrorType,
    MemoryConsolidationRecorded,
    MemoryFlushRecorded,
    PersistenceRecorded,
    RunTrace,
    RunTrigger,
    SpanFinishReason,
    StopReason,
    SubagentRecorded,
    TraceCaptureConfig,
    TraceSpan,
    TraceStatus,
    _new_span_id,
    advance_utc_iso,
    parse_utc_timestamp,
    utc_now_iso,
)


@dataclass
class _PendingChatSpan:
    """跟踪进行中单轮模型调用跨度的起止时间、首字延迟、重试状态与预算。"""

    span_id: str
    sequence: int
    round_number: int
    started_at: str
    started_perf: float
    context_budget: ContextBudget | None
    first_token_perf: float | None = None
    model: str | None = None
    retry_count: int = 0
    last_retry_error_kind: ProviderErrorKind | None = None


@dataclass
class _PendingApprovalSpan:
    """跟踪进行中工具审批等待跨度的起止时间与零正文属性。"""

    span_id: str
    sequence: int
    round_number: int | None
    approval_id: str
    tool_call_id: str
    tool_name: str
    domain: str
    risk_level: str
    source: str
    tainted: bool
    started_at: str
    started_perf: float


@dataclass
class _PendingToolSpan:
    """跟踪进行中单次工具调用跨度的输入参数、进度计数、子跨度边界与耗时。"""

    span_id: str
    sequence: int
    round_number: int | None
    tool_call_id: str
    tool_name: str
    args: dict[str, JsonValue]
    started_at: str
    started_perf: float
    progress_count: int = 0
    min_child_started_at: str | None = None
    max_child_ended_at: str | None = None
    subagent_attributes: dict[str, JsonValue] | None = None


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
        attributes: Mapping[str, JsonValue] | None = None,
    ) -> None:
        """初始化单次运行的轨迹状态机，预留根跨度序号 0。"""
        self._run_id = run_id
        self._trace_id = trace_id or run_id
        self._role_id = role_id
        self._conversation_id = conversation_id
        self._trigger: RunTrigger = trigger
        self._capture = capture or TraceCaptureConfig()
        self._run_attributes: dict[str, JsonValue] = (
            dict(attributes) if attributes is not None else {}
        )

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
        self._pending_approval: _PendingApprovalSpan | None = None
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
        self._total_cached_tokens = 0
        self._has_usage = False
        self._has_cached_usage = False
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
        provider_error_kind: ProviderErrorKind | None = None,
        http_status: int | None = None,
    ) -> None:
        """闭合当前未结束的 chat 跨度，写入用量、TTFT、重试与错误归因属性。"""
        pending = self._pending_chat
        if pending is None:
            return
        self._pending_chat = None

        elapsed_ms = max(0.0, (perf_counter() - pending.started_perf) * 1000.0)
        ended_at = advance_utc_iso(pending.started_at, elapsed_ms)

        model = pending.model
        finish_reason: SpanFinishReason | None = None
        input_tokens: int | None = None
        output_tokens: int | None = None
        cached_tokens: int | None = None
        ttft_ms: float | None = (
            max(0.0, (pending.first_token_perf - pending.started_perf) * 1000.0)
            if pending.first_token_perf is not None
            else None
        )

        if assistant is not None:
            model = assistant.model or model
            finish_reason = assistant.finish_reason
            if assistant.usage is not None:
                input_tokens = assistant.usage.input_tokens
                output_tokens = assistant.usage.output_tokens
                cached_tokens = assistant.usage.cached_tokens
                self._total_input_tokens += input_tokens
                self._total_output_tokens += output_tokens
                self._has_usage = True
                if cached_tokens is not None:
                    self._total_cached_tokens += cached_tokens
                    self._has_cached_usage = True
            if ttft_ms is None and status != "error":
                ttft_ms = elapsed_ms
        elif status == "error":
            finish_reason = "error"
        elif status == "cancelled":
            finish_reason = "interrupted"

        if model is not None:
            self._last_model = model
        if finish_reason is not None:
            self._last_finish_reason = finish_reason

        chat_attributes: dict[str, JsonValue] = {
            "retry_count": pending.retry_count,
        }
        if pending.last_retry_error_kind is not None:
            chat_attributes["last_retry_error_kind"] = pending.last_retry_error_kind
        if provider_error_kind is not None:
            chat_attributes["provider_error_kind"] = provider_error_kind
        if http_status is not None:
            chat_attributes["http_status"] = http_status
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
                cached_tokens=cached_tokens,
                context_budget=pending.context_budget,
                attributes=chat_attributes,
                payload=build_chat_payload(assistant, self._capture),
            )
        )

    def _close_pending_approval(self, *, decision: ApprovalOutcome) -> None:
        """闭合当前正在等待人工确认的 tool_approval 跨度，仅记录零正文元数据。"""
        pending = self._pending_approval
        if pending is None:
            return
        self._pending_approval = None

        elapsed_ms = max(0.0, (perf_counter() - pending.started_perf) * 1000.0)
        ended_at = advance_utc_iso(pending.started_at, elapsed_ms)
        span_status: TraceStatus = "cancelled" if decision == "interrupted" else "ok"
        error_type: ErrorType | None = (
            "interrupted" if decision == "interrupted" else None
        )
        self._spans.append(
            TraceSpan(
                span_id=pending.span_id,
                parent_span_id=self._root_span_id,
                sequence=pending.sequence,
                operation="tool_approval",
                name=f"tool_approval:{pending.tool_name}",
                status=span_status,
                error_type=error_type,
                round_number=pending.round_number,
                started_at=pending.started_at,
                ended_at=ended_at,
                elapsed_ms=elapsed_ms,
                tool_name=pending.tool_name,
                tool_call_id=pending.tool_call_id,
                attributes={
                    "domain": pending.domain,
                    "risk_level": pending.risk_level,
                    "source": pending.source,
                    "decision": decision,
                    "tainted": pending.tainted,
                    "wait_ms": round(elapsed_ms, 3),
                },
                payload=None,
            )
        )

    def _close_pending_tool(
        self,
        *,
        status: TraceStatus,
        error_type: ErrorType | None,
        is_error: bool,
        result_text: str | None = None,
        details: object = None,
    ) -> None:
        """闭合当前正在执行的 execute_tool 跨度，记录精确耗时、安全属性与脱敏载荷。"""
        pending = self._pending_tool
        if pending is None:
            return
        self._pending_tool = None

        started_at = pending.started_at
        if (
            pending.min_child_started_at is not None
            and pending.min_child_started_at < started_at
        ):
            started_at = pending.min_child_started_at
        self._expand_root_start(started_at)

        elapsed_ms = max(0.0, (perf_counter() - pending.started_perf) * 1000.0)
        ended_at = advance_utc_iso(pending.started_at, elapsed_ms)
        if (
            pending.max_child_ended_at is not None
            and pending.max_child_ended_at > ended_at
        ):
            ended_at = pending.max_child_ended_at
        if ended_at < started_at:
            ended_at = started_at
        span_delta = (
            parse_utc_timestamp(ended_at) - parse_utc_timestamp(started_at)
        ).total_seconds() * 1000.0
        elapsed_ms = max(elapsed_ms, span_delta)

        self._tool_call_count += 1
        if is_error:
            self._tool_error_count += 1

        result_chars = len(result_text) if result_text is not None else 0
        tool_attributes: dict[str, JsonValue] = {
            "progress_count": pending.progress_count,
            "result_chars": result_chars,
        }
        if pending.subagent_attributes is not None:
            tool_attributes.update(pending.subagent_attributes)
        if isinstance(details, Mapping):
            content_trust = details.get("content_trust")
            if content_trust in ("trusted", "workspace", "external"):
                tool_attributes["content_trust"] = content_trust
            secrets_scrubbed = details.get("secrets_scrubbed")
            if isinstance(secrets_scrubbed, bool):
                tool_attributes["secrets_scrubbed"] = secrets_scrubbed
            veto_code = details.get("veto_code")
            if isinstance(veto_code, str) and veto_code:
                tool_attributes["veto_code"] = veto_code
            loop_guard_triggered = details.get("loop_guard_triggered")
            tool_attributes["loop_guard_triggered"] = (
                loop_guard_triggered
                if isinstance(loop_guard_triggered, bool)
                else False
            )
            retry_count = details.get("retry_count")
            if (
                isinstance(retry_count, int)
                and not isinstance(retry_count, bool)
                and retry_count > 0
            ):
                tool_attributes["retry_count"] = retry_count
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
                started_at=started_at,
                ended_at=ended_at,
                elapsed_ms=elapsed_ms,
                tool_name=pending.tool_name,
                tool_call_id=pending.tool_call_id,
                tool_is_error=is_error,
                attributes=tool_attributes,
                payload=build_execute_tool_payload(
                    args=pending.args, result_text=result_text, capture=self._capture
                ),
            )
        )

    def _record_skipped_tool_result(
        self, result: ToolResultMessage, round_number: int
    ) -> None:
        """为未进入执行器而被跳过的工具结果补齐零耗时 execute_tool 跨度。"""
        self._tool_call_count += 1
        if result.is_error:
            self._tool_error_count += 1

        error_type = tool_error_type_from_details(
            result.metadata, is_error=result.is_error
        )
        span_status: TraceStatus = (
            "cancelled"
            if error_type == "interrupted"
            else ("error" if result.is_error else "ok")
        )
        timestamp = max(utc_now_iso(), self._run_started_at)
        raw_text = message_text(result)
        skipped_attributes: dict[str, JsonValue] = {
            "skipped": True,
            "result_chars": len(raw_text),
        }
        veto_code = result.metadata.get("veto_code")
        if isinstance(veto_code, str) and veto_code:
            skipped_attributes["veto_code"] = veto_code
        loop_guard_triggered = result.metadata.get("loop_guard_triggered")
        if isinstance(loop_guard_triggered, bool):
            skipped_attributes["loop_guard_triggered"] = loop_guard_triggered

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
                attributes=skipped_attributes,
                payload=build_execute_tool_payload(
                    args=None, result_text=raw_text, capture=self._capture
                ),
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
                payload=build_context_payload(
                    instructions=fact.instructions,
                    latest_user_text=fact.latest_user_text,
                    capture=self._capture,
                ),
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
        if fact.cached_tokens is not None:
            self._total_cached_tokens += fact.cached_tokens
            self._has_cached_usage = True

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
                cached_tokens=fact.cached_tokens,
                context_budget=fact.updated_context_budget,
                attributes=attributes,
                payload=build_compaction_payload(fact.summary_text, self._capture),
            )
        )

    def on_memory_flush(self, fact: MemoryFlushRecorded) -> None:
        """记录零正文 memory_flush 跨度并累计冲刷模型 token 用量。"""
        self._expand_root_start(fact.started_at)
        if fact.input_tokens is not None or fact.output_tokens is not None:
            self._total_input_tokens += fact.input_tokens or 0
            self._total_output_tokens += fact.output_tokens or 0
            self._has_usage = True
        if fact.cached_tokens is not None:
            self._total_cached_tokens += fact.cached_tokens
            self._has_cached_usage = True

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
                cached_tokens=fact.cached_tokens,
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
        if fact.cached_tokens is not None:
            self._total_cached_tokens += fact.cached_tokens
            self._has_cached_usage = True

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
                cached_tokens=fact.cached_tokens,
                attributes=attributes,
                payload=None,
            )
        )

    def on_subagent(self, fact: SubagentRecorded) -> None:
        """挂载只读子代理嵌套跨度、累加总 token 用量并维护父子跨度时间边界。"""
        if fact.input_tokens is not None or fact.output_tokens is not None:
            self._total_input_tokens += fact.input_tokens or 0
            self._total_output_tokens += fact.output_tokens or 0
            self._has_usage = True
        if fact.cached_tokens is not None:
            self._total_cached_tokens += fact.cached_tokens
            self._has_cached_usage = True

        pending = self._pending_tool
        attached_to_tool = pending is not None and (
            fact.parent_tool_call_id is None
            or pending.tool_call_id == fact.parent_tool_call_id
        )
        parent_span_id = (
            pending.span_id
            if attached_to_tool and pending is not None
            else self._root_span_id
        )

        if attached_to_tool and pending is not None:
            subagent_attrs: dict[str, JsonValue] = {
                "subagent_run_id": fact.run_id,
                "subagent_status": fact.status,
                "subagent_stop_reason": fact.stop_reason,
                "subagent_round_count": fact.round_count,
                "subagent_tool_call_count": fact.tool_call_count,
                "subagent_tool_error_count": fact.tool_error_count,
                "subagent_elapsed_ms": round(max(0.0, fact.elapsed_ms), 3),
            }
            if fact.model is not None:
                subagent_attrs["subagent_model"] = fact.model
            if fact.error_type is not None:
                subagent_attrs["subagent_error_type"] = fact.error_type
            if fact.input_tokens is not None:
                subagent_attrs["subagent_input_tokens"] = fact.input_tokens
            if fact.output_tokens is not None:
                subagent_attrs["subagent_output_tokens"] = fact.output_tokens
            if fact.cached_tokens is not None:
                subagent_attrs["subagent_cached_tokens"] = fact.cached_tokens
            pending.subagent_attributes = subagent_attrs
        else:
            self._expand_root_start(fact.started_at)

        used_span_ids = {span.span_id for span in self._spans} | {self._root_span_id}
        if pending is not None:
            used_span_ids.add(pending.span_id)

        anchor_started_at = (
            pending.started_at
            if attached_to_tool and pending is not None
            else self._run_started_at
        )
        for child in sorted(fact.spans, key=lambda span: span.sequence):
            if not attached_to_tool:
                self._expand_root_start(child.started_at)
                anchor_started_at = self._run_started_at
            child_started_at = max(child.started_at, anchor_started_at)
            child_ended_at = max(child.ended_at, child_started_at)
            if child_started_at != child.started_at or child_ended_at != child.ended_at:
                child_elapsed_ms = max(
                    0.0,
                    (
                        parse_utc_timestamp(child_ended_at)
                        - parse_utc_timestamp(child_started_at)
                    ).total_seconds()
                    * 1000.0,
                )
            else:
                child_elapsed_ms = child.elapsed_ms

            if attached_to_tool and pending is not None:
                if (
                    pending.min_child_started_at is None
                    or child_started_at < pending.min_child_started_at
                ):
                    pending.min_child_started_at = child_started_at
                if (
                    pending.max_child_ended_at is None
                    or child_ended_at > pending.max_child_ended_at
                ):
                    pending.max_child_ended_at = child_ended_at

            child_span_id = (
                child.span_id if child.span_id not in used_span_ids else _new_span_id()
            )
            used_span_ids.add(child_span_id)
            child_payload = None if not self._capture.capture_content else child.payload
            child_budget = (
                None if child.operation == "subagent_chat" else child.context_budget
            )
            self._spans.append(
                child.model_copy(
                    update={
                        "span_id": child_span_id,
                        "parent_span_id": parent_span_id,
                        "sequence": self._take_sequence(),
                        "started_at": child_started_at,
                        "ended_at": child_ended_at,
                        "elapsed_ms": child_elapsed_ms,
                        "context_budget": child_budget,
                        "payload": child_payload,
                    }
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
            case ModelRetryEvent(
                attempt=attempt,
                error_kind=retry_error_kind,
            ):
                if self._pending_chat is not None:
                    self._pending_chat.retry_count = max(
                        self._pending_chat.retry_count, attempt
                    )
                    self._pending_chat.last_retry_error_kind = retry_error_kind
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
            case ToolApprovalRequestedEvent() as approval_req:
                started_at = max(utc_now_iso(), self._run_started_at)
                self._pending_approval = _PendingApprovalSpan(
                    span_id=_new_span_id(),
                    sequence=self._take_sequence(),
                    round_number=self._current_round,
                    approval_id=approval_req.approval_id,
                    tool_call_id=approval_req.tool_call_id,
                    tool_name=approval_req.tool_name,
                    domain=approval_req.domain,
                    risk_level=approval_req.risk_level,
                    source=approval_req.source,
                    tainted=approval_req.tainted,
                    started_at=started_at,
                    started_perf=perf_counter(),
                )
            case ToolApprovalResolvedEvent(approval_id=approval_id, decision=decision):
                if (
                    self._pending_approval is not None
                    and self._pending_approval.approval_id == approval_id
                ):
                    self._close_pending_approval(decision=decision)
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
                    error_type = tool_error_type_from_details(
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
                        details=result.details,
                    )
            case TurnEndEvent(
                round_number=round_number,
                status=turn_status,
                tool_results=tool_results,
                error_kind=error_kind,
                status_code=status_code,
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
                        provider_error_kind=error_kind
                        if turn_status == "error"
                        else None,
                        http_status=status_code if turn_status == "error" else None,
                    )
                elif turn_status == "error" and (
                    error_kind is not None or status_code is not None
                ):
                    for idx in range(len(self._spans) - 1, -1, -1):
                        span = self._spans[idx]
                        if (
                            span.operation == "chat"
                            and span.round_number == round_number
                        ):
                            updated_attrs = dict(span.attributes)
                            if error_kind is not None:
                                updated_attrs["provider_error_kind"] = error_kind
                            if status_code is not None:
                                updated_attrs["http_status"] = status_code
                            self._spans[idx] = span.model_copy(
                                update={"attributes": updated_attrs}
                            )
                            break
                if self._pending_approval is not None:
                    self._close_pending_approval(decision="interrupted")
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
                if self._pending_approval is not None:
                    self._close_pending_approval(decision="interrupted")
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
        if self._pending_approval is not None:
            self._close_pending_approval(decision="interrupted")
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

        resolved_stop_reason = stop_reason or infer_stop_reason(
            self._spans,
            status=resolved_status,
            error_type=error_type,
            last_finish_reason=self._last_finish_reason,
        )
        resolved_error_type = infer_root_error_type(
            status=resolved_status,
            stop_reason=resolved_stop_reason,
            explicit_error_type=error_type,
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

        root_payload = build_invoke_agent_payload(
            latest_user_text=self._latest_user_text,
            final_reply_text=self._final_reply_text,
            capture=self._capture,
        )
        input_tokens = self._total_input_tokens if self._has_usage else None
        output_tokens = self._total_output_tokens if self._has_usage else None
        cached_tokens = self._total_cached_tokens if self._has_cached_usage else None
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
            cached_tokens=cached_tokens,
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
            cached_tokens=cached_tokens,
            round_count=self._round_count,
            tool_call_count=self._tool_call_count,
            tool_error_count=self._tool_error_count,
            message_ids=self._message_ids,
            memory_ids=self._memory_ids,
            context_budget=run_budget,
            content_captured=self._capture.capture_content,
            attributes=dict(self._run_attributes),
            spans=(
                root_span,
                *sorted(self._spans, key=lambda span: span.sequence),
            ),
        )
