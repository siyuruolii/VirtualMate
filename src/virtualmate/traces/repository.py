"""在独立 SQLite 数据库中持久化、查询与淘汰运行轨迹。"""

import json
import sqlite3
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

from pydantic import TypeAdapter

from virtualmate.agent import (
    ContextBudget,
    RunTrace,
    SpanPayload,
    TraceSpan,
    TraceStatus,
)

_PRUNE_INTERVAL_SECONDS = 24.0 * 60.0 * 60.0
_SPAN_BATCH_QUERY_SIZE = 500
_SPAN_PAYLOAD_ADAPTER = TypeAdapter[SpanPayload](SpanPayload)

_RUN_COLUMNS = (
    "run_id, trace_id, schema_version, role_id, conversation_id, trigger, status, "
    "stop_reason, started_at, ended_at, elapsed_ms, model, input_tokens, "
    "output_tokens, cached_tokens, round_count, tool_call_count, tool_error_count, "
    "message_ids_json, memory_ids_json, context_budget_json, content_captured, "
    "attributes_json"
)
_SPAN_COLUMNS = (
    "span_id, run_id, parent_span_id, sequence, operation, name, status, error_type, "
    "round_number, started_at, ended_at, elapsed_ms, ttft_ms, model, finish_reason, "
    "input_tokens, output_tokens, cached_tokens, tool_name, tool_call_id, tool_is_error, "
    "context_budget_json, attributes_json, payload_json"
)


def _row_to_span(row: sqlite3.Row) -> TraceSpan:
    """将数据库 spans 行记录还原为严格校验的 TraceSpan 模型。"""
    context_budget_raw = row["context_budget_json"]
    payload_raw = row["payload_json"]
    tool_is_error_raw = row["tool_is_error"]
    return TraceSpan.model_validate(
        {
            "span_id": row["span_id"],
            "parent_span_id": row["parent_span_id"],
            "sequence": row["sequence"],
            "operation": row["operation"],
            "name": row["name"],
            "status": row["status"],
            "error_type": row["error_type"],
            "round_number": row["round_number"],
            "started_at": row["started_at"],
            "ended_at": row["ended_at"],
            "elapsed_ms": float(row["elapsed_ms"]),
            "ttft_ms": (None if row["ttft_ms"] is None else float(row["ttft_ms"])),
            "model": row["model"],
            "finish_reason": row["finish_reason"],
            "input_tokens": row["input_tokens"],
            "output_tokens": row["output_tokens"],
            "cached_tokens": row["cached_tokens"],
            "tool_name": row["tool_name"],
            "tool_call_id": row["tool_call_id"],
            "tool_is_error": (
                None if tool_is_error_raw is None else bool(tool_is_error_raw)
            ),
            "context_budget": (
                None
                if context_budget_raw is None
                else ContextBudget.model_validate_json(context_budget_raw)
            ),
            "attributes": json.loads(row["attributes_json"]),
            "payload": (
                None
                if payload_raw is None
                else _SPAN_PAYLOAD_ADAPTER.validate_json(payload_raw)
            ),
        }
    )


def _row_to_run(row: sqlite3.Row, spans: tuple[TraceSpan, ...]) -> RunTrace:
    """将数据库 runs 行记录与已排序的 Span 元组组装为 RunTrace 模型。"""
    context_budget_raw = row["context_budget_json"]
    return RunTrace.model_validate(
        {
            "schema_version": row["schema_version"],
            "run_id": row["run_id"],
            "trace_id": row["trace_id"],
            "role_id": row["role_id"],
            "conversation_id": row["conversation_id"],
            "trigger": row["trigger"],
            "status": row["status"],
            "stop_reason": row["stop_reason"],
            "started_at": row["started_at"],
            "ended_at": row["ended_at"],
            "elapsed_ms": float(row["elapsed_ms"]),
            "model": row["model"],
            "input_tokens": row["input_tokens"],
            "output_tokens": row["output_tokens"],
            "cached_tokens": row["cached_tokens"],
            "round_count": row["round_count"],
            "tool_call_count": row["tool_call_count"],
            "tool_error_count": row["tool_error_count"],
            "message_ids": tuple(json.loads(row["message_ids_json"])),
            "memory_ids": tuple(json.loads(row["memory_ids_json"])),
            "context_budget": (
                None
                if context_budget_raw is None
                else ContextBudget.model_validate_json(context_budget_raw)
            ),
            "content_captured": bool(row["content_captured"]),
            "attributes": json.loads(row["attributes_json"]),
            "spans": spans,
        }
    )


def _build_run_filter_sql(
    *,
    status: TraceStatus | None,
    role_id: str | None,
) -> tuple[str, list[object]]:
    """构造 runs 查询的 WHERE 子句和参数列表。"""
    clauses: list[str] = []
    params: list[object] = []
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    if role_id is not None:
        clauses.append("role_id = ?")
        params.append(role_id)
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    return where_sql, params


class TraceStore:
    """封装 traces.sqlite3 上运行轨迹的事务写入、查询与过期淘汰。"""

    def __init__(self, connection: sqlite3.Connection) -> None:
        """使用调用方管理的 SQLite 连接初始化轨迹仓储，并记录单调时钟基线。"""
        self.connection = connection
        self._last_pruned_monotonic = time.monotonic()

    def record(self, trace: RunTrace) -> None:
        """在单事务内写入 RunTrace 与全部有序 Span，并按 24 小时节流触发过期清理。"""
        with self.connection:
            self.connection.execute(
                f"""INSERT INTO runs ({_RUN_COLUMNS})
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    trace.run_id,
                    trace.trace_id,
                    trace.schema_version,
                    trace.role_id,
                    trace.conversation_id,
                    trace.trigger,
                    trace.status,
                    trace.stop_reason,
                    trace.started_at,
                    trace.ended_at,
                    trace.elapsed_ms,
                    trace.model,
                    trace.input_tokens,
                    trace.output_tokens,
                    trace.cached_tokens,
                    trace.round_count,
                    trace.tool_call_count,
                    trace.tool_error_count,
                    json.dumps(list(trace.message_ids), ensure_ascii=False),
                    json.dumps(list(trace.memory_ids), ensure_ascii=False),
                    (
                        None
                        if trace.context_budget is None
                        else trace.context_budget.model_dump_json()
                    ),
                    int(trace.content_captured),
                    json.dumps(trace.attributes, ensure_ascii=False),
                ),
            )
            self.connection.executemany(
                f"""INSERT INTO spans ({_SPAN_COLUMNS})
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (
                        span.span_id,
                        trace.run_id,
                        span.parent_span_id,
                        span.sequence,
                        span.operation,
                        span.name,
                        span.status,
                        span.error_type,
                        span.round_number,
                        span.started_at,
                        span.ended_at,
                        span.elapsed_ms,
                        span.ttft_ms,
                        span.model,
                        span.finish_reason,
                        span.input_tokens,
                        span.output_tokens,
                        span.cached_tokens,
                        span.tool_name,
                        span.tool_call_id,
                        (
                            None
                            if span.tool_is_error is None
                            else int(span.tool_is_error)
                        ),
                        (
                            None
                            if span.context_budget is None
                            else span.context_budget.model_dump_json()
                        ),
                        json.dumps(span.attributes, ensure_ascii=False),
                        (
                            None
                            if span.payload is None
                            else span.payload.model_dump_json()
                        ),
                    )
                    for span in trace.spans
                ],
            )
        self._maybe_prune()

    def get_run(self, run_id: str) -> RunTrace | None:
        """按 run_id 读取单条完整运行轨迹，不存在时返回 None。"""
        row = self.connection.execute(
            f"SELECT {_RUN_COLUMNS} FROM runs WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        if row is None:
            return None
        spans = tuple(
            _row_to_span(span_row)
            for span_row in self.connection.execute(
                f"SELECT {_SPAN_COLUMNS} FROM spans WHERE run_id = ? ORDER BY sequence ASC",
                (run_id,),
            )
        )
        return _row_to_run(row, spans)

    def list_runs(
        self,
        *,
        status: TraceStatus | None = None,
        role_id: str | None = None,
        limit: int = 50,
    ) -> tuple[RunTrace, ...]:
        """按启动时间倒序列出满足过滤条件的完整运行轨迹。"""
        if limit < 0:
            raise ValueError("limit 不能为负数。")
        if limit == 0:
            return ()
        return tuple(self.iter_runs(status=status, role_id=role_id, limit=limit))

    def iter_runs(
        self,
        *,
        status: TraceStatus | None = None,
        role_id: str | None = None,
        limit: int | None = None,
        batch_size: int = 100,
    ) -> Iterator[RunTrace]:
        """分批流式迭代满足条件的完整运行轨迹，避免全量导出时一次性加载全部行。"""
        if limit is not None and limit < 0:
            raise ValueError("limit 不能为负数。")
        if batch_size <= 0:
            raise ValueError("batch_size 必须大于 0。")
        if limit == 0:
            return

        where_sql, base_params = _build_run_filter_sql(status=status, role_id=role_id)
        offset = 0
        yielded = 0
        while True:
            fetch_size = (
                batch_size if limit is None else min(batch_size, limit - yielded)
            )
            if fetch_size <= 0:
                break
            rows = self.connection.execute(
                f"""SELECT {_RUN_COLUMNS} FROM runs
                    {where_sql}
                    ORDER BY started_at DESC, rowid DESC
                    LIMIT ? OFFSET ?""",
                (*base_params, fetch_size, offset),
            ).fetchall()
            if not rows:
                break
            run_ids = tuple(str(row["run_id"]) for row in rows)
            spans_by_run = self._load_spans_by_run(run_ids)
            for row in rows:
                run_id = str(row["run_id"])
                yield _row_to_run(row, spans_by_run.get(run_id, ()))
                yielded += 1
            if len(rows) < fetch_size:
                break
            offset += len(rows)

    def prune_expired(
        self, *, retention_days: int = 90, now: datetime | None = None
    ) -> int:
        """删除超过保留天数的 status='ok' 运行记录（级联删除 spans），永久保留 error 与 cancelled。"""
        if retention_days < 0:
            raise ValueError("retention_days 不能为负数。")
        if now is None:
            reference_now = datetime.now(UTC)
        elif now.tzinfo is None:
            reference_now = now.replace(tzinfo=UTC)
        else:
            reference_now = now.astimezone(UTC)
        cutoff = (reference_now - timedelta(days=retention_days)).strftime(
            "%Y-%m-%dT%H:%M:%S.%fZ"
        )
        with self.connection:
            cursor = self.connection.execute(
                "DELETE FROM runs WHERE status = 'ok' AND started_at < ?",
                (cutoff,),
            )
        return int(cursor.rowcount)

    def _load_spans_by_run(
        self, run_ids: tuple[str, ...]
    ) -> dict[str, tuple[TraceSpan, ...]]:
        """批量按 run_id 读取并按 sequence 升序分组对应的 TraceSpan。"""
        grouped: dict[str, list[TraceSpan]] = {}
        for start in range(0, len(run_ids), _SPAN_BATCH_QUERY_SIZE):
            chunk = run_ids[start : start + _SPAN_BATCH_QUERY_SIZE]
            placeholders = ", ".join("?" for _ in chunk)
            rows = self.connection.execute(
                f"""SELECT {_SPAN_COLUMNS} FROM spans
                    WHERE run_id IN ({placeholders})
                    ORDER BY run_id, sequence ASC""",
                chunk,
            ).fetchall()
            for row in rows:
                run_id = str(row["run_id"])
                grouped.setdefault(run_id, []).append(_row_to_span(row))
        return {run_id: tuple(spans) for run_id, spans in grouped.items()}

    def _maybe_prune(self) -> None:
        """在写入成功后按 24 小时单调时钟节流执行非关键过期清理。"""
        now_monotonic = time.monotonic()
        if now_monotonic - self._last_pruned_monotonic < _PRUNE_INTERVAL_SECONDS:
            return
        self._last_pruned_monotonic = now_monotonic
        try:
            self.prune_expired()
        except sqlite3.Error:
            return


class FailingTraceSink:
    """轨迹库启动失败时的降级写入器，每次调用 record 都会抛出 OSError。"""

    def __init__(self, reason: str = "运行轨迹数据库不可用。") -> None:
        """保存降级原因摘要以便诊断和报错。"""
        self.reason = reason

    def record(self, trace: RunTrace) -> None:
        """拒绝落盘并抛出 OSError，由应用层转为非致命警告。"""
        raise OSError(self.reason)
