"""提供轨迹错误归因、停止原因推导与可选载荷脱敏组装等无状态纯函数。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from pydantic import JsonValue

from virtualmate.messages import AssistantMessage, ToolCallContent, message_text

from .._redaction import scrub_and_truncate_text, scrub_tool_args
from .models import (
    ChatPayload,
    CompactionPayload,
    ContextPayload,
    ErrorType,
    ExecuteToolPayload,
    InvokeAgentPayload,
    SpanFinishReason,
    StopReason,
    TraceCaptureConfig,
    TraceSpan,
    TraceStatus,
)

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


def coerce_error_type(
    raw: object, *, fallback: ErrorType | None = None
) -> ErrorType | None:
    """将 metadata 中的 error_type 收敛为受控枚举值，未知值回退到 fallback。"""
    if isinstance(raw, str) and raw in _VALID_ERROR_TYPES:
        return raw  # type: ignore[return-value]
    return fallback


def tool_error_type_from_details(
    details: object, *, is_error: bool
) -> ErrorType | None:
    """从工具结果 details 提取受控错误分类，非错误结果返回 None。"""
    if not is_error:
        return None
    if isinstance(details, Mapping):
        extracted = coerce_error_type(details.get("error_type"))
        if extracted is not None:
            return extracted
        if details.get("termination") == "cancelled":
            return "interrupted"
    return "tool_error"


def is_fatal_persistence_span(span: TraceSpan) -> bool:
    """判断持久化跨度是否属于会阻断对话运行的致命写入失败。"""
    if span.status != "error":
        return False
    kind = span.attributes.get("persistence_kind")
    if kind is not None:
        return kind in ("user_message", "messages")
    return span.operation == "user_persistence"


def infer_stop_reason(
    spans: Sequence[TraceSpan],
    *,
    status: TraceStatus,
    error_type: ErrorType | None,
    last_finish_reason: SpanFinishReason | None,
) -> StopReason:
    """根据运行终态、错误分类及子跨度末状态推算闭环停止原因。"""
    if status == "cancelled":
        return "cancelled"
    if status == "ok":
        if last_finish_reason == "length":
            return "length"
        if last_finish_reason == "content_filter":
            return "content_filter"
        return "completed"

    parent_spans = [
        span
        for span in spans
        if span.operation not in ("subagent_chat", "subagent_execute_tool")
    ]
    span_errors = [span.error_type for span in parent_spans if span.error_type]
    if error_type == "storage_error" or any(
        is_fatal_persistence_span(span) for span in parent_spans
    ):
        return "persistence_error"
    if error_type == "request_limit" or "request_limit" in span_errors:
        return "max_requests"
    last_chat = next(
        (span for span in reversed(parent_spans) if span.operation == "chat"),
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
        for span in parent_spans
    ):
        return "model_error"
    if any(
        span.operation == "chat" and span.status == "error" for span in parent_spans
    ):
        return "model_error"
    if error_type == "incomplete_call" or "incomplete_call" in span_errors:
        return "incomplete_tool_call"
    return "internal_error"


def infer_root_error_type(
    *,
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


def build_chat_payload(
    assistant: AssistantMessage | None, capture: TraceCaptureConfig
) -> ChatPayload | None:
    """按内容捕获开关构造单轮模型调用的脱敏正文载荷。"""
    if not capture.capture_content:
        return None
    if assistant is None:
        return ChatPayload()
    reply_text = message_text(assistant)
    reply_preview, reply_truncated = (
        scrub_and_truncate_text(reply_text, capture.max_text_chars)
        if reply_text
        else (None, False)
    )
    tool_calls = tuple(
        block.name for block in assistant.content if isinstance(block, ToolCallContent)
    )
    return ChatPayload(
        reply_preview=reply_preview,
        reply_truncated=reply_truncated,
        tool_calls_requested=tool_calls,
    )


def build_execute_tool_payload(
    *,
    args: dict[str, JsonValue] | None,
    result_text: str | None,
    capture: TraceCaptureConfig,
) -> ExecuteToolPayload | None:
    """按内容捕获开关构造单次工具调用的脱敏参数与输出摘要载荷。"""
    if not capture.capture_content:
        return None
    if args is not None:
        scrubbed_args, args_truncated = scrub_tool_args(args, capture.max_tool_chars)
    else:
        scrubbed_args, args_truncated = None, False
    result_summary, result_truncated = (
        scrub_and_truncate_text(result_text, capture.max_tool_chars)
        if result_text
        else (None, False)
    )
    return ExecuteToolPayload(
        tool_args=scrubbed_args,
        tool_args_truncated=args_truncated,
        tool_result_summary=result_summary,
        tool_result_truncated=result_truncated,
    )


def build_context_payload(
    *,
    instructions: str,
    latest_user_text: str | None,
    capture: TraceCaptureConfig,
) -> ContextPayload | None:
    """按内容捕获开关构造上下文组装跨度的脱敏预览载荷。"""
    if not capture.capture_content:
        return None
    instructions_preview, instructions_truncated = scrub_and_truncate_text(
        instructions, capture.max_text_chars
    )
    user_input_preview, user_input_truncated = scrub_and_truncate_text(
        latest_user_text, capture.max_text_chars
    )
    return ContextPayload(
        instructions_preview=instructions_preview,
        instructions_truncated=instructions_truncated,
        user_input_preview=user_input_preview,
        user_input_truncated=user_input_truncated,
    )


def build_compaction_payload(
    summary_text: str | None, capture: TraceCaptureConfig
) -> CompactionPayload | None:
    """按内容捕获开关构造摘要压缩跨度的脱敏预览载荷。"""
    if not capture.capture_content:
        return None
    summary_preview, summary_truncated = (
        scrub_and_truncate_text(summary_text, capture.max_text_chars)
        if summary_text
        else (None, False)
    )
    return CompactionPayload(
        summary_preview=summary_preview,
        summary_truncated=summary_truncated,
    )


def build_invoke_agent_payload(
    *,
    latest_user_text: str | None,
    final_reply_text: str | None,
    capture: TraceCaptureConfig,
) -> InvokeAgentPayload | None:
    """按内容捕获开关构造根 invoke_agent 跨度的脱敏首尾预览载荷。"""
    if not capture.capture_content:
        return None
    user_preview, user_truncated = scrub_and_truncate_text(
        latest_user_text, capture.max_text_chars
    )
    reply_preview, reply_truncated = scrub_and_truncate_text(
        final_reply_text, capture.max_text_chars
    )
    return InvokeAgentPayload(
        user_input_preview=user_preview,
        final_reply_preview=reply_preview,
        truncated=user_truncated or reply_truncated,
    )
