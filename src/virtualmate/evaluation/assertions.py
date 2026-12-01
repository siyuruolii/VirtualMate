"""提供面向 RunTrace 与 SQLite 轨迹库的确定性评估断言函数。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path

from virtualmate.agent import (
    ErrorType,
    RunTrace,
    StopReason,
    TraceSpan,
    TraceStatus,
)


def _ordered_spans(trace: RunTrace) -> list[TraceSpan]:
    """按 sequence 升序返回轨迹内的全部 Span。"""
    return sorted(trace.spans, key=lambda span: span.sequence)


def assert_span_tree_valid(trace: RunTrace) -> None:
    """校验 Span 根拓扑、递增序号、父子时间边界以及零正文模式下的空载荷不变量。"""
    ordered = _ordered_spans(trace)
    if not ordered:
        raise AssertionError("RunTrace spans must not be empty.")
    roots = [span for span in ordered if span.parent_span_id is None]
    if len(roots) != 1:
        raise AssertionError(f"Expected exactly 1 root span, found {len(roots)}.")
    root = roots[0]
    if root.operation != "invoke_agent" or root.sequence != 0:
        raise AssertionError(
            f"Root span must be invoke_agent at sequence=0, got {root.operation}@{root.sequence}."
        )
    sequences = [span.sequence for span in ordered]
    if sequences != list(range(len(ordered))):
        raise AssertionError(
            f"Span sequences must be contiguous starting at 0, got {sequences}."
        )
    by_id = {span.span_id: span for span in ordered}
    for span in ordered:
        if not trace.content_captured and span.payload is not None:
            raise AssertionError(
                f"Span {span.span_id} has non-null payload while content_captured=False."
            )
        if span.ended_at < span.started_at:
            raise AssertionError(
                f"Span {span.span_id} ended before it started: {span.ended_at} < {span.started_at}."
            )
        if span.parent_span_id is not None:
            parent = by_id.get(span.parent_span_id)
            if parent is None:
                raise AssertionError(
                    f"Span {span.span_id} references missing parent {span.parent_span_id}."
                )
            if span.started_at < parent.started_at or span.ended_at > parent.ended_at:
                raise AssertionError(
                    f"Child span {span.span_id} [{span.started_at}, {span.ended_at}] "
                    f"escapes parent {parent.span_id} [{parent.started_at}, {parent.ended_at}]."
                )


def assert_run_status(
    trace: RunTrace,
    status: TraceStatus,
    stop_reason: StopReason | None = None,
) -> None:
    """校验运行终态与可选的闭环停止原因。"""
    if trace.status != status:
        raise AssertionError(
            f"Expected run status {status!r}, got {trace.status!r} (stop_reason={trace.stop_reason!r})."
        )
    if stop_reason is not None and trace.stop_reason != stop_reason:
        raise AssertionError(
            f"Expected stop_reason {stop_reason!r}, got {trace.stop_reason!r}."
        )


def assert_round_count(
    trace: RunTrace,
    *,
    min_rounds: int | None = None,
    max_rounds: int | None = None,
    exact: int | None = None,
) -> None:
    """校验运行记录的模型交互轮次是否落在期望范围内。"""
    rounds = trace.round_count
    if exact is not None and rounds != exact:
        raise AssertionError(f"Expected round_count == {exact}, got {rounds}.")
    if min_rounds is not None and rounds < min_rounds:
        raise AssertionError(f"Expected round_count >= {min_rounds}, got {rounds}.")
    if max_rounds is not None and rounds > max_rounds:
        raise AssertionError(f"Expected round_count <= {max_rounds}, got {rounds}.")


def assert_tool_sequence(
    trace: RunTrace,
    expected: Sequence[tuple[str, bool, ErrorType | None]],
) -> None:
    """按发生顺序校验所有 execute_tool 跨度的工具名、失败标志与受控错误分类。"""
    actual = [
        (span.tool_name or "", bool(span.tool_is_error), span.error_type)
        for span in _ordered_spans(trace)
        if span.operation == "execute_tool"
    ]
    expected_list = list(expected)
    if actual != expected_list:
        raise AssertionError(
            f"Tool sequence mismatch: expected {expected_list!r}, got {actual!r}."
        )


_FORBIDDEN_APPROVAL_ATTR_KEYS: frozenset[str] = frozenset(
    {
        "command",
        "url",
        "reason",
        "claimed_intent",
        "intent",
        "summary",
        "display",
        "taint_warning",
    }
)


def assert_tool_approval_spans(
    trace: RunTrace,
    expected: Sequence[tuple[str, str, bool]],
) -> None:
    """按发生顺序校验 tool_approval 跨度的工具名、裁决、污点状态与零正文不变量。"""
    spans = [
        span for span in _ordered_spans(trace) if span.operation == "tool_approval"
    ]
    actual: list[tuple[str, str, bool]] = []
    for span in spans:
        if span.payload is not None:
            raise AssertionError(
                f"tool_approval span {span.span_id} must have payload=None."
            )
        leaked_keys = _FORBIDDEN_APPROVAL_ATTR_KEYS & set(span.attributes.keys())
        if leaked_keys:
            raise AssertionError(
                f"tool_approval span {span.span_id} leaked content keys: {sorted(leaked_keys)!r}."
            )
        for required_key in (
            "domain",
            "risk_level",
            "source",
            "decision",
            "tainted",
            "wait_ms",
        ):
            if required_key not in span.attributes:
                raise AssertionError(
                    f"tool_approval span {span.span_id} missing attribute {required_key!r}."
                )
        actual.append(
            (
                span.tool_name or "",
                str(span.attributes.get("decision", "")),
                bool(span.attributes.get("tainted", False)),
            )
        )
    expected_list = list(expected)
    if actual != expected_list:
        raise AssertionError(
            f"Tool approval span mismatch: expected {expected_list!r}, got {actual!r}."
        )


def assert_execute_tool_attributes(
    trace: RunTrace,
    tool_call_id: str,
    *,
    veto_code: str | None = None,
    loop_guard_triggered: bool | None = None,
    content_trust: str | None = None,
    secrets_scrubbed: bool | None = None,
) -> None:
    """校验指定 tool_call_id 对应 execute_tool 跨度的安全与脱敏零正文属性。"""
    matches = [
        span
        for span in _ordered_spans(trace)
        if span.operation == "execute_tool" and span.tool_call_id == tool_call_id
    ]
    if len(matches) != 1:
        raise AssertionError(
            f"Expected 1 execute_tool span for tool_call_id={tool_call_id!r}, found {len(matches)}."
        )
    attrs = matches[0].attributes
    if veto_code is not None and attrs.get("veto_code") != veto_code:
        raise AssertionError(
            f"Expected veto_code={veto_code!r} for {tool_call_id!r}, got {attrs.get('veto_code')!r}."
        )
    if (
        loop_guard_triggered is not None
        and attrs.get("loop_guard_triggered") is not loop_guard_triggered
    ):
        raise AssertionError(
            f"Expected loop_guard_triggered={loop_guard_triggered!r} for {tool_call_id!r}, "
            f"got {attrs.get('loop_guard_triggered')!r}."
        )
    if content_trust is not None and attrs.get("content_trust") != content_trust:
        raise AssertionError(
            f"Expected content_trust={content_trust!r} for {tool_call_id!r}, got {attrs.get('content_trust')!r}."
        )
    if (
        secrets_scrubbed is not None
        and attrs.get("secrets_scrubbed") is not secrets_scrubbed
    ):
        raise AssertionError(
            f"Expected secrets_scrubbed={secrets_scrubbed!r} for {tool_call_id!r}, "
            f"got {attrs.get('secrets_scrubbed')!r}."
        )


def assert_memory_ids(trace: RunTrace, expected_ids: Sequence[str]) -> None:
    """校验本次运行实际注入上下文的记忆标识列表。"""
    actual = list(trace.memory_ids)
    expected_list = list(expected_ids)
    if actual != expected_list:
        raise AssertionError(
            f"Injected memory_ids mismatch: expected {expected_list!r}, got {actual!r}."
        )


def assert_context_budget(
    trace: RunTrace,
    *,
    min_memory_count: int | None = None,
    max_memory_count: int | None = None,
    min_history_count: int | None = None,
    max_instructions_chars: int | None = None,
    max_tool_definitions_chars: int | None = None,
    max_total_input_chars: int | None = None,
    max_estimated_input_tokens: int | None = None,
    monotonic_history: bool = False,
    compaction_applied: bool | None = None,
    min_pruned_tool_results: int | None = None,
    max_pruned_tool_results: int | None = None,
    min_pruned_chars: int | None = None,
    min_compacted_messages: int | None = None,
    max_compacted_messages: int | None = None,
    min_summary_chars: int | None = None,
    min_dropped_messages: int | None = None,
    max_dropped_messages: int | None = None,
) -> None:
    """校验上下文预算边界、裁剪与压缩统计（裁剪与压缩后统计读取 trace.context_budget）、字符/估算 token 上限以及多轮 chat 跨度历史递增。"""
    budget = trace.context_budget
    if budget is None:
        raise AssertionError("RunTrace.context_budget is missing.")
    ordered_spans = _ordered_spans(trace)
    context_spans = [span for span in ordered_spans if span.operation == "context"]
    initial_budget = (
        context_spans[0].context_budget
        if context_spans and context_spans[0].context_budget is not None
        else budget
    )
    if min_memory_count is not None and initial_budget.memory_count < min_memory_count:
        raise AssertionError(
            f"Expected memory_count >= {min_memory_count}, got {initial_budget.memory_count}."
        )
    if max_memory_count is not None and initial_budget.memory_count > max_memory_count:
        raise AssertionError(
            f"Expected memory_count <= {max_memory_count}, got {initial_budget.memory_count}."
        )
    if (
        min_history_count is not None
        and initial_budget.history_message_count < min_history_count
    ):
        raise AssertionError(
            f"Expected history_message_count >= {min_history_count}, "
            f"got {initial_budget.history_message_count}."
        )
    if (
        max_instructions_chars is not None
        and initial_budget.instructions_chars > max_instructions_chars
    ):
        raise AssertionError(
            f"Expected instructions_chars <= {max_instructions_chars}, "
            f"got {initial_budget.instructions_chars}."
        )
    if (
        max_tool_definitions_chars is not None
        and initial_budget.tool_definitions_chars > max_tool_definitions_chars
    ):
        raise AssertionError(
            f"Expected tool_definitions_chars <= {max_tool_definitions_chars}, "
            f"got {initial_budget.tool_definitions_chars}."
        )
    if (
        compaction_applied is not None
        and budget.compaction_applied is not compaction_applied
    ):
        raise AssertionError(
            f"Expected compaction_applied == {compaction_applied!r}, "
            f"got {budget.compaction_applied!r}."
        )
    if (
        min_pruned_tool_results is not None
        and budget.pruned_tool_result_count < min_pruned_tool_results
    ):
        raise AssertionError(
            f"Expected pruned_tool_result_count >= {min_pruned_tool_results}, "
            f"got {budget.pruned_tool_result_count}."
        )
    if (
        max_pruned_tool_results is not None
        and budget.pruned_tool_result_count > max_pruned_tool_results
    ):
        raise AssertionError(
            f"Expected pruned_tool_result_count <= {max_pruned_tool_results}, "
            f"got {budget.pruned_tool_result_count}."
        )
    if min_pruned_chars is not None and budget.pruned_chars < min_pruned_chars:
        raise AssertionError(
            f"Expected pruned_chars >= {min_pruned_chars}, got {budget.pruned_chars}."
        )
    if (
        min_compacted_messages is not None
        and budget.compacted_message_count < min_compacted_messages
    ):
        raise AssertionError(
            f"Expected compacted_message_count >= {min_compacted_messages}, "
            f"got {budget.compacted_message_count}."
        )
    if (
        max_compacted_messages is not None
        and budget.compacted_message_count > max_compacted_messages
    ):
        raise AssertionError(
            f"Expected compacted_message_count <= {max_compacted_messages}, "
            f"got {budget.compacted_message_count}."
        )
    if min_summary_chars is not None and budget.summary_chars < min_summary_chars:
        raise AssertionError(
            f"Expected summary_chars >= {min_summary_chars}, got {budget.summary_chars}."
        )
    if (
        min_dropped_messages is not None
        and budget.dropped_message_count < min_dropped_messages
    ):
        raise AssertionError(
            f"Expected dropped_message_count >= {min_dropped_messages}, "
            f"got {budget.dropped_message_count}."
        )
    if (
        max_dropped_messages is not None
        and budget.dropped_message_count > max_dropped_messages
    ):
        raise AssertionError(
            f"Expected dropped_message_count <= {max_dropped_messages}, "
            f"got {budget.dropped_message_count}."
        )

    all_budgets = [
        item
        for item in (budget, *(span.context_budget for span in ordered_spans))
        if item is not None
    ]
    if max_total_input_chars is not None:
        peak_chars = max(item.total_input_chars for item in all_budgets)
        if peak_chars > max_total_input_chars:
            raise AssertionError(
                f"Expected peak total_input_chars <= {max_total_input_chars}, got {peak_chars}."
            )
    if max_estimated_input_tokens is not None:
        peak_tokens = max(item.estimated_input_tokens for item in all_budgets)
        if peak_tokens > max_estimated_input_tokens:
            raise AssertionError(
                f"Expected peak estimated_input_tokens <= {max_estimated_input_tokens}, "
                f"got {peak_tokens}."
            )

    if monotonic_history:
        chat_spans = [span for span in ordered_spans if span.operation == "chat"]
        if len(chat_spans) < 2:
            raise AssertionError(
                f"Expected at least 2 chat spans for monotonic history check, got {len(chat_spans)}."
            )
        prev_count: int | None = None
        for span in chat_spans:
            if span.context_budget is None:
                raise AssertionError(
                    f"Chat span {span.span_id} (round {span.round_number}) lacks context_budget."
                )
            current = span.context_budget.history_message_count
            if prev_count is not None and current <= prev_count:
                raise AssertionError(
                    f"Expected strictly increasing history_message_count across chat spans, "
                    f"got {prev_count} then {current}."
                )
            prev_count = current


_COMPACTION_OOC_PHRASES: tuple[str, ...] = (
    "根据上述早期对话摘要",
    "根据早期对话摘要",
    "根据早期对话纪要",
    "对话摘要显示",
    "根据历史摘要",
)


def assert_no_compaction_ooc(reply: str) -> None:
    """校验回复内容不包含暴露内部压缩摘要的出戏机械套话。"""
    for phrase in _COMPACTION_OOC_PHRASES:
        if phrase in reply:
            raise AssertionError(
                f"Reply contains compaction out-of-character phrase {phrase!r}: {reply!r}."
            )


def _serialize_trace_variants(trace: RunTrace) -> tuple[str, str]:
    """生成紧凑与格式化两份轨迹 JSON 文本，覆盖转义与非转义字符串扫描。"""
    return (
        trace.model_dump_json(),
        json.dumps(trace.model_dump(mode="json"), ensure_ascii=False),
    )


def assert_redacted_payload(
    trace: RunTrace,
    forbidden_texts: Sequence[str],
) -> None:
    """校验开启或关闭正文捕获后的轨迹序列化结果中不包含任何明文禁用词或凭据。"""
    raw_json, unicode_json = _serialize_trace_variants(trace)
    for text in forbidden_texts:
        if not text:
            continue
        if text in raw_json or text in unicode_json:
            raise AssertionError(
                f"Forbidden text {text!r} leaked into trace {trace.run_id}."
            )


def assert_metadata_only(
    db_path: Path,
    traces: Sequence[RunTrace],
    sensitive_texts: Sequence[str],
) -> None:
    """同时扫描序列化 RunTrace JSON 与 traces.sqlite3 全表原始行，验证零正文与零敏感泄露。"""
    if not traces:
        raise AssertionError("Expected at least one RunTrace for metadata-only check.")
    non_empty_sensitive = [text for text in sensitive_texts if text]
    for trace in traces:
        if trace.content_captured:
            raise AssertionError(
                f"Trace {trace.run_id} has content_captured=True in metadata-only check."
            )
        assert_span_tree_valid(trace)
        assert_redacted_payload(trace, non_empty_sensitive)

    if not db_path.is_file():
        raise AssertionError(f"Trace database does not exist: {db_path}")

    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA busy_timeout = 5000")
        run_rows = conn.execute("SELECT * FROM runs").fetchall()
        span_rows = conn.execute("SELECT * FROM spans").fetchall()
        if len(run_rows) < len(traces):
            raise AssertionError(
                f"Expected at least {len(traces)} runs in {db_path}, found {len(run_rows)}."
            )
        run_cols = [
            desc[0] for desc in conn.execute("SELECT * FROM runs LIMIT 0").description
        ]
        span_cols = [
            desc[0] for desc in conn.execute("SELECT * FROM spans LIMIT 0").description
        ]
        captured_idx = run_cols.index("content_captured")
        payload_idx = span_cols.index("payload_json")

        for row in run_rows:
            if row[captured_idx] != 0:
                raise AssertionError(
                    f"SQLite runs row has content_captured={row[captured_idx]!r}."
                )
        for row in span_rows:
            if row[payload_idx] is not None:
                raise AssertionError(
                    "SQLite spans row has non-null payload_json in metadata-only mode."
                )

        tables = [
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        ]
        for table in tables:
            rows = conn.execute(f'SELECT * FROM "{table}"').fetchall()
            for row in rows:
                for value in row:
                    if value is None:
                        continue
                    text_value = str(value)
                    for secret in non_empty_sensitive:
                        if secret in text_value:
                            raise AssertionError(
                                f"Sensitive text {secret!r} found in SQLite table {table!r}."
                            )
