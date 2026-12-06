"""验证独立 SQLite 轨迹库建表、读写、90 天淘汰、24 小时节流、降级与 CLI 行为。"""

import json
import os
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from pydantic import JsonValue

from virtualmate.agent import (
    AgentEndEvent,
    AgentToolResult,
    ChatPayload,
    CompactionPayload,
    CompactionRecorded,
    ContextBudget,
    ContextPayload,
    ExecuteToolPayload,
    InvokeAgentPayload,
    MemoryConsolidationRecorded,
    MemoryFlushRecorded,
    MessageEndEvent,
    PersistenceRecorded,
    RunTrace,
    RunTrigger,
    StopReason,
    SubagentRecorded,
    ToolApprovalRequestedEvent,
    ToolApprovalResolvedEvent,
    ToolExecutionEndEvent,
    ToolExecutionStartEvent,
    TraceCaptureConfig,
    TraceObserver,
    TraceSpan,
    TraceStatus,
    TurnEndEvent,
    TurnStartEvent,
)
from virtualmate.agent.trace import advance_utc_iso
from virtualmate.agent.trace._inference import infer_stop_reason
from virtualmate.evaluation.assertions import assert_span_tree_valid
from virtualmate.messages import AssistantMessage, TextContent, ToolCallContent, Usage
from virtualmate.traces import (
    TRACE_SCHEMA_VERSION,
    FailingTraceSink,
    TraceStore,
    close_traces,
    connect_traces,
    export_runs_jsonl,
    import_runs_jsonl,
    iter_runs_jsonl,
    open_traces_best_effort,
)


def _sample_budget(history_count: int = 1) -> ContextBudget:
    return ContextBudget(
        instructions_chars=120,
        memory_count=1,
        memory_chars=24,
        history_message_count=history_count,
        history_chars=48 * history_count,
        tool_definition_count=2,
        tool_definitions_chars=300,
        total_input_chars=444 + 48 * history_count,
        estimated_input_tokens=150,
    )


def _make_trace(
    run_id: str,
    *,
    role_id: str | None = "role-1",
    conversation_id: str | None = "conv-1",
    trigger: RunTrigger = "send",
    status: TraceStatus = "ok",
    stop_reason: StopReason = "completed",
    started_at: str = "2026-11-26T12:00:00.000000Z",
    ended_at: str = "2026-11-26T12:00:01.250000Z",
    content_captured: bool = False,
) -> RunTrace:
    root_id = f"{run_id[:12]}0000"
    context_id = f"{run_id[:12]}0001"
    chat_id = f"{run_id[:12]}0002"
    tool_id = f"{run_id[:12]}0003"
    budget = _sample_budget(1)
    next_budget = _sample_budget(2)

    spans = (
        TraceSpan(
            span_id=root_id,
            parent_span_id=None,
            sequence=0,
            operation="invoke_agent",
            name="invoke_agent",
            status=status,
            error_type="model_error" if status == "error" else None,
            started_at=started_at,
            ended_at=ended_at,
            elapsed_ms=1250.0,
            model="gpt-4o-mini",
            input_tokens=100,
            output_tokens=40,
            attributes={"round_count": 1},
            payload=(
                InvokeAgentPayload(
                    user_input_preview="你好，请帮我查时间",
                    final_reply_preview="现在是中午十二点。",
                    truncated=False,
                )
                if content_captured
                else None
            ),
        ),
        TraceSpan(
            span_id=context_id,
            parent_span_id=root_id,
            sequence=1,
            operation="context",
            name="context",
            status="ok",
            started_at=started_at,
            ended_at=started_at,
            elapsed_ms=2.5,
            context_budget=budget,
            payload=(
                ContextPayload(
                    instructions_preview="你是耐心助手",
                    user_input_preview="你好，请帮我查时间",
                )
                if content_captured
                else None
            ),
        ),
        TraceSpan(
            span_id=chat_id,
            parent_span_id=root_id,
            sequence=2,
            operation="chat",
            name="chat",
            status=status,
            error_type="model_error" if status == "error" else None,
            round_number=1,
            started_at=started_at,
            ended_at=ended_at,
            elapsed_ms=900.0,
            ttft_ms=120.5,
            model="gpt-4o-mini",
            finish_reason="tool_calls" if status == "ok" else "error",
            input_tokens=100,
            output_tokens=40,
            context_budget=next_budget,
            payload=(
                ChatPayload(
                    reply_preview="让我查一下时间",
                    tool_calls_requested=("get_local_time",),
                )
                if content_captured
                else None
            ),
        ),
        TraceSpan(
            span_id=tool_id,
            parent_span_id=root_id,
            sequence=3,
            operation="execute_tool",
            name="execute_tool:get_local_time",
            status="ok" if status != "cancelled" else "cancelled",
            error_type="interrupted" if status == "cancelled" else None,
            round_number=1,
            started_at=started_at,
            ended_at=ended_at,
            elapsed_ms=15.0,
            tool_name="get_local_time",
            tool_call_id="call-1",
            tool_is_error=status == "cancelled",
            attributes={"progress_count": 1},
            payload=(
                ExecuteToolPayload(
                    tool_args={"timezone": "Asia/Shanghai"},
                    tool_result_summary="2026-11-26 20:00:00",
                )
                if content_captured
                else None
            ),
        ),
    )

    return RunTrace(
        schema_version=1,
        run_id=run_id,
        trace_id=run_id,
        role_id=role_id,
        conversation_id=conversation_id,
        trigger=trigger,
        status=status,
        stop_reason=stop_reason,
        started_at=started_at,
        ended_at=ended_at,
        elapsed_ms=1250.0,
        model="gpt-4o-mini",
        input_tokens=100,
        output_tokens=40,
        round_count=1,
        tool_call_count=1,
        tool_error_count=1 if status == "cancelled" else 0,
        message_ids=("msg-1", "msg-2"),
        memory_ids=("mem-1",),
        context_budget=budget,
        content_captured=content_captured,
        attributes={"trigger": trigger},
        spans=spans,
    )


class TracesStoreTest(unittest.TestCase):
    def test_connect_traces_schema_pragmas_and_version_mismatch(self) -> None:
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "nested" / "traces.sqlite3"
            conn = connect_traces(db_path)
            try:
                version = int(conn.execute("PRAGMA user_version").fetchone()[0])
                journal_mode = str(
                    conn.execute("PRAGMA journal_mode").fetchone()[0]
                ).lower()
                foreign_keys = int(conn.execute("PRAGMA foreign_keys").fetchone()[0])
                busy_timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
                tables = {
                    str(row[0])
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    ).fetchall()
                }
                indexes = {
                    str(row[0])
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'index'"
                    ).fetchall()
                }
            finally:
                close_traces(conn)

            self.assertEqual(version, TRACE_SCHEMA_VERSION)
            self.assertEqual(journal_mode, "wal")
            self.assertEqual(foreign_keys, 1)
            self.assertEqual(busy_timeout, 5000)
            self.assertTrue({"runs", "spans"}.issubset(tables))
            self.assertTrue(
                {
                    "idx_runs_started_at",
                    "idx_runs_status_started_at",
                    "idx_runs_role_started_at",
                    "idx_spans_run_seq",
                    "idx_spans_op_tool",
                }.issubset(indexes)
            )

            # Existing DB with unexpected user_version must raise ValueError
            bad_version_db = Path(directory) / "bad_version.sqlite3"
            with closing(sqlite3.connect(bad_version_db)) as raw:
                raw.execute("PRAGMA user_version = 2")
            with self.assertRaises(ValueError):
                connect_traces(bad_version_db)

            # Existing tables with user_version = 0 must raise ValueError
            unversioned_db = Path(directory) / "unversioned.sqlite3"
            with closing(sqlite3.connect(unversioned_db)) as raw:
                raw.execute("CREATE TABLE legacy (id TEXT PRIMARY KEY)")
            with self.assertRaises(ValueError):
                connect_traces(unversioned_db)

    def test_close_traces_checkpoints_wal_and_allows_temp_cleanup(self) -> None:
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "traces.sqlite3"
            conn = connect_traces(db_path)
            store = TraceStore(conn)
            store.record(_make_trace("a" * 32))
            close_traces(conn)

            # Calling close_traces(None) is safe
            close_traces(None)

            # Re-open in read-only or normal mode to confirm data checkpointed cleanly
            with closing(sqlite3.connect(db_path)) as verify_conn:
                count = int(
                    verify_conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
                )
            self.assertEqual(count, 1)

    def test_roundtrip_metadata_only_and_content_captured(self) -> None:
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "traces.sqlite3"
            conn = connect_traces(db_path)
            try:
                store = TraceStore(conn)
                metadata_only = _make_trace(
                    "1" * 32,
                    role_id="role-a",
                    started_at="2026-11-26T10:00:00.000000Z",
                    content_captured=False,
                )
                captured = _make_trace(
                    "2" * 32,
                    role_id="role-b",
                    started_at="2026-11-26T11:00:00.000000Z",
                    content_captured=True,
                )
                store.record(metadata_only)
                store.record(captured)

                loaded_meta = store.get_run("1" * 32)
                self.assertEqual(loaded_meta, metadata_only)
                assert loaded_meta is not None
                self.assertFalse(loaded_meta.content_captured)
                self.assertTrue(all(s.payload is None for s in loaded_meta.spans))

                loaded_captured = store.get_run("2" * 32)
                self.assertEqual(loaded_captured, captured)
                self.assertIsNone(store.get_run("missing"))

                all_runs = store.list_runs()
                self.assertEqual([r.run_id for r in all_runs], ["2" * 32, "1" * 32])
                self.assertEqual(
                    [r.run_id for r in store.list_runs(role_id="role-a")],
                    ["1" * 32],
                )
                self.assertEqual(
                    [r.run_id for r in store.list_runs(limit=1)],
                    ["2" * 32],
                )
            finally:
                close_traces(conn)

    def test_prune_expired_deletes_only_old_ok_runs_and_cascades_spans(self) -> None:
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "traces.sqlite3"
            conn = connect_traces(db_path)
            try:
                store = TraceStore(conn)
                now = datetime(2026, 11, 26, 12, 0, 0, tzinfo=UTC)
                old_ts = (now - timedelta(days=91)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
                fresh_ts = (now - timedelta(days=89)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

                store.record(_make_trace("a" * 32, status="ok", started_at=old_ts))
                store.record(_make_trace("b" * 32, status="ok", started_at=fresh_ts))
                store.record(
                    _make_trace(
                        "c" * 32,
                        status="error",
                        stop_reason="model_error",
                        started_at=old_ts,
                    )
                )
                store.record(
                    _make_trace(
                        "d" * 32,
                        status="cancelled",
                        stop_reason="cancelled",
                        started_at=old_ts,
                    )
                )

                deleted = store.prune_expired(retention_days=90, now=now)
                self.assertEqual(deleted, 1)
                self.assertIsNone(store.get_run("a" * 32))
                self.assertIsNotNone(store.get_run("b" * 32))
                self.assertIsNotNone(store.get_run("c" * 32))
                self.assertIsNotNone(store.get_run("d" * 32))

                orphan_spans = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM spans WHERE run_id = ?",
                        ("a" * 32,),
                    ).fetchone()[0]
                )
                self.assertEqual(orphan_spans, 0)
            finally:
                close_traces(conn)

    def test_record_throttles_prune_to_24_hours(self) -> None:
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "traces.sqlite3"
            conn = connect_traces(db_path)
            try:
                old_ts = "2020-01-01T00:00:00.000000Z"
                fresh_ts = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
                with patch(
                    "virtualmate.traces.repository.time.monotonic",
                    side_effect=[1000.0, 2000.0, 3000.0, 1000.0 + 86400.0],
                ):
                    store = TraceStore(conn)
                    store.record(_make_trace("1" * 32, status="ok", started_at=old_ts))
                    # Within 24h: old trace is NOT pruned yet
                    store.record(
                        _make_trace("2" * 32, status="ok", started_at=fresh_ts)
                    )
                    self.assertIsNotNone(store.get_run("1" * 32))
                    # After 24h: prune runs and removes old ok trace
                    store.record(
                        _make_trace("3" * 32, status="ok", started_at=fresh_ts)
                    )
                    self.assertIsNone(store.get_run("1" * 32))
                    self.assertIsNotNone(store.get_run("2" * 32))
                    self.assertIsNotNone(store.get_run("3" * 32))
            finally:
                close_traces(conn)

    def test_open_traces_best_effort_and_failing_trace_sink(self) -> None:
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "traces.sqlite3"
            conn, sink = open_traces_best_effort(db_path)
            self.assertIsNotNone(conn)
            self.assertIsInstance(sink, TraceStore)
            close_traces(conn)

            # Bad user_version triggers fallback to FailingTraceSink
            bad_db = Path(directory) / "bad.sqlite3"
            with closing(sqlite3.connect(bad_db)) as raw:
                raw.execute("PRAGMA user_version = 99")
            fallback_conn, fallback_sink = open_traces_best_effort(bad_db)
            self.assertIsNone(fallback_conn)
            self.assertIsInstance(fallback_sink, FailingTraceSink)
            with self.assertRaises(OSError):
                fallback_sink.record(_make_trace("9" * 32))

    def test_jsonl_export_and_import_roundtrip(self) -> None:
        with TemporaryDirectory() as directory:
            src_db = Path(directory) / "src.sqlite3"
            dst_db = Path(directory) / "dst.sqlite3"
            jsonl_path = Path(directory) / "exports" / "runs.jsonl"

            src_conn = connect_traces(src_db)
            dst_conn = connect_traces(dst_db)
            try:
                src_store = TraceStore(src_conn)
                t1 = _make_trace(
                    "1" * 32,
                    status="ok",
                    started_at="2026-11-26T10:00:00.000000Z",
                    content_captured=True,
                )
                t2 = _make_trace(
                    "2" * 32,
                    status="error",
                    stop_reason="model_error",
                    started_at="2026-11-26T11:00:00.000000Z",
                    content_captured=False,
                )
                src_store.record(t1)
                src_store.record(t2)

                exported = export_runs_jsonl(src_store, jsonl_path)
                self.assertEqual(exported, 2)
                streamed = list(iter_runs_jsonl(jsonl_path))
                self.assertEqual(streamed, [t2, t1])

                dst_store = TraceStore(dst_conn)
                imported = import_runs_jsonl(dst_store, jsonl_path)
                self.assertEqual(imported, 2)
                self.assertEqual(dst_store.get_run("1" * 32), t1)
                self.assertEqual(dst_store.get_run("2" * 32), t2)
            finally:
                close_traces(src_conn)
                close_traces(dst_conn)

    def test_cli_inspect_and_export_safe_under_cp1252(self) -> None:
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "traces.sqlite3"
            out_path = Path(directory) / "cli_out.jsonl"
            conn = connect_traces(db_path)
            try:
                store = TraceStore(conn)
                trace = _make_trace(
                    "f" * 32,
                    role_id="角色-小岚",
                    content_captured=True,
                )
                store.record(trace)
            finally:
                close_traces(conn)

            env = {**os.environ, "PYTHONIOENCODING": "cp1252"}
            inspect_proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "virtualmate.traces",
                    "inspect",
                    "--db",
                    str(db_path),
                    "--status",
                    "ok",
                    "--limit",
                    "5",
                ],
                capture_output=True,
                text=True,
                encoding="cp1252",
                env=env,
                check=False,
            )
            self.assertEqual(inspect_proc.returncode, 0, inspect_proc.stderr)
            inspected = json.loads(inspect_proc.stdout)
            self.assertEqual(len(inspected), 1)
            self.assertEqual(inspected[0]["run_id"], "f" * 32)
            self.assertEqual(inspected[0]["role_id"], "角色-小岚")

            export_proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "virtualmate.traces",
                    "export",
                    "--db",
                    str(db_path),
                    "--output",
                    str(out_path),
                ],
                capture_output=True,
                text=True,
                encoding="cp1252",
                env=env,
                check=False,
            )
            self.assertEqual(export_proc.returncode, 0, export_proc.stderr)
            export_summary = json.loads(export_proc.stdout)
            self.assertEqual(export_summary["exported"], 1)
            self.assertEqual(list(iter_runs_jsonl(out_path)), [trace])

    def test_context_budget_backward_compat_and_pruning_metrics_roundtrip(
        self,
    ) -> None:
        legacy_json = json.dumps(
            {
                "instructions_chars": 120,
                "memory_count": 1,
                "memory_chars": 24,
                "history_message_count": 3,
                "history_chars": 200,
                "tool_definition_count": 2,
                "tool_definitions_chars": 300,
                "total_input_chars": 620,
                "estimated_input_tokens": 155,
                "compaction_applied": False,
                "dropped_message_count": 0,
            }
        )
        parsed = ContextBudget.model_validate_json(legacy_json)
        self.assertEqual(parsed.pruned_tool_result_count, 0)
        self.assertEqual(parsed.pruned_chars, 0)

        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "traces.sqlite3"
            conn = connect_traces(db_path)
            try:
                store = TraceStore(conn)
                pruned_budget = ContextBudget(
                    instructions_chars=120,
                    memory_count=0,
                    memory_chars=0,
                    history_message_count=5,
                    history_chars=400,
                    tool_definition_count=1,
                    tool_definitions_chars=180,
                    total_input_chars=700,
                    estimated_input_tokens=320,
                    compaction_applied=True,
                    dropped_message_count=0,
                    pruned_tool_result_count=2,
                    pruned_chars=3450,
                )
                base_trace = _make_trace("c" * 32, content_captured=False)
                pruned_spans = tuple(
                    span.model_copy(update={"context_budget": pruned_budget})
                    if span.context_budget is not None
                    else span
                    for span in base_trace.spans
                )
                pruned_trace = base_trace.model_copy(
                    update={"context_budget": pruned_budget, "spans": pruned_spans}
                )
                store.record(pruned_trace)
                loaded = store.get_run("c" * 32)
                self.assertEqual(loaded, pruned_trace)
                assert loaded is not None and loaded.context_budget is not None
                self.assertTrue(loaded.context_budget.compaction_applied)
                self.assertEqual(loaded.context_budget.pruned_tool_result_count, 2)
                self.assertEqual(loaded.context_budget.pruned_chars, 3450)

                # Simulate a legacy row stored before pruned_* fields existed
                conn.execute(
                    "UPDATE runs SET context_budget_json = ? WHERE run_id = ?",
                    (legacy_json, "c" * 32),
                )
                conn.execute(
                    "UPDATE spans SET context_budget_json = ? WHERE run_id = ? AND context_budget_json IS NOT NULL",
                    (legacy_json, "c" * 32),
                )
                conn.commit()
                legacy_loaded = store.get_run("c" * 32)
                assert (
                    legacy_loaded is not None
                    and legacy_loaded.context_budget is not None
                )
                self.assertEqual(
                    legacy_loaded.context_budget.pruned_tool_result_count, 0
                )
                self.assertEqual(legacy_loaded.context_budget.pruned_chars, 0)
                self.assertEqual(
                    legacy_loaded.context_budget.compacted_message_count, 0
                )
                self.assertEqual(legacy_loaded.context_budget.summary_chars, 0)
            finally:
                close_traces(conn)

    def test_compaction_span_payload_roundtrip_and_non_fatal_persistence_stop_reason(
        self,
    ) -> None:
        """验证 CompactionPayload 持久化往返，且轮间裁剪/压缩写库失败不误判为 persistence_error。"""
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "traces.sqlite3"
            conn = connect_traces(db_path)
            try:
                store = TraceStore(conn)
                base = _make_trace(
                    "d" * 32,
                    status="error",
                    stop_reason="context_overflow",
                    content_captured=True,
                )
                comp_budget = ContextBudget(
                    instructions_chars=120,
                    memory_count=1,
                    memory_chars=24,
                    history_message_count=2,
                    history_chars=96,
                    tool_definition_count=2,
                    tool_definitions_chars=300,
                    total_input_chars=700,
                    estimated_input_tokens=220,
                    compaction_applied=True,
                    compacted_message_count=6,
                    summary_chars=184,
                )
                comp_span = TraceSpan(
                    span_id="dddddddddddd0004",
                    parent_span_id=base.spans[0].span_id,
                    sequence=4,
                    operation="compaction",
                    name="compaction",
                    status="error",
                    error_type="compaction_error",
                    round_number=2,
                    started_at=base.started_at,
                    ended_at=base.ended_at,
                    elapsed_ms=42.0,
                    model="gpt-4o-mini",
                    input_tokens=50,
                    output_tokens=10,
                    context_budget=comp_budget,
                    attributes={"trigger": "overflow", "outcome": "error"},
                    payload=CompactionPayload(
                        summary_preview="摘要预览", summary_truncated=False
                    ),
                )
                comp_trace = base.model_copy(
                    update={
                        "context_budget": comp_budget,
                        "spans": (*base.spans, comp_span),
                    }
                )
                store.record(comp_trace)
                loaded = store.get_run("d" * 32)
                self.assertEqual(loaded, comp_trace)
            finally:
                close_traces(conn)

        # Even when round_number is set, persistence_kind in ("compaction", "tool_result_pruned")
        # must NOT be misclassified as fatal persistence_error.
        observer = TraceObserver("e" * 32, role_id="role-1", trigger="send")
        ts = "2026-11-28T12:00:00.000000Z"
        for kind in ("tool_result_pruned", "compaction"):
            observer.on_persistence(
                PersistenceRecorded(
                    operation="persistence",
                    status="error",
                    started_at=ts,
                    ended_at=ts,
                    elapsed_ms=1.0,
                    round_number=2,
                    error_type="storage_error",
                    persistence_kind=kind,
                )
            )
        non_fatal_trace = observer.finalize("error", stop_reason=None, error_type=None)
        self.assertNotEqual(non_fatal_trace.stop_reason, "persistence_error")
        self.assertEqual(non_fatal_trace.stop_reason, "internal_error")

        # persistence_kind="messages" failure DOES classify as persistence_error
        msg_observer = TraceObserver("f" * 32, role_id="role-1", trigger="send")
        msg_observer.on_persistence(
            PersistenceRecorded(
                operation="persistence",
                status="error",
                started_at=ts,
                ended_at=ts,
                elapsed_ms=1.0,
                round_number=2,
                error_type="storage_error",
                persistence_kind="messages",
            )
        )
        msg_trace = msg_observer.finalize("error")
        self.assertEqual(msg_trace.stop_reason, "persistence_error")

    def test_connect_traces_migrates_legacy_runs_trigger_check_preserving_data_and_cascade(
        self,
    ) -> None:
        """验证旧版 v1 traces.sqlite3 在 connect_traces() 后原地升级 runs.trigger 约束并保留历史与级联。"""
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "traces.sqlite3"
            with closing(sqlite3.connect(db_path)) as legacy_conn:
                legacy_conn.row_factory = sqlite3.Row
                legacy_conn.executescript("""
                    PRAGMA journal_mode = WAL;
                    PRAGMA synchronous = NORMAL;
                    PRAGMA foreign_keys = ON;

                    CREATE TABLE runs (
                        run_id TEXT PRIMARY KEY,
                        trace_id TEXT NOT NULL,
                        schema_version INTEGER NOT NULL DEFAULT 1,
                        role_id TEXT,
                        conversation_id TEXT,
                        trigger TEXT NOT NULL CHECK (trigger IN ('send', 'continue', 'retry', 'direct')),
                        status TEXT NOT NULL CHECK (status IN ('ok', 'error', 'cancelled')),
                        stop_reason TEXT NOT NULL CHECK (length(trim(stop_reason)) > 0),
                        started_at TEXT NOT NULL,
                        ended_at TEXT NOT NULL,
                        elapsed_ms REAL NOT NULL CHECK (elapsed_ms >= 0),
                        model TEXT,
                        input_tokens INTEGER CHECK (input_tokens IS NULL OR input_tokens >= 0),
                        output_tokens INTEGER CHECK (output_tokens IS NULL OR output_tokens >= 0),
                        round_count INTEGER NOT NULL DEFAULT 0 CHECK (round_count >= 0),
                        tool_call_count INTEGER NOT NULL DEFAULT 0 CHECK (tool_call_count >= 0),
                        tool_error_count INTEGER NOT NULL DEFAULT 0 CHECK (tool_error_count >= 0),
                        message_ids_json TEXT NOT NULL DEFAULT '[]',
                        memory_ids_json TEXT NOT NULL DEFAULT '[]',
                        context_budget_json TEXT,
                        content_captured INTEGER NOT NULL DEFAULT 0 CHECK (content_captured IN (0, 1)),
                        attributes_json TEXT NOT NULL DEFAULT '{}'
                    );

                    CREATE TABLE spans (
                        span_id TEXT PRIMARY KEY,
                        run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
                        parent_span_id TEXT REFERENCES spans(span_id) ON DELETE CASCADE,
                        sequence INTEGER NOT NULL CHECK (sequence >= 0),
                        operation TEXT NOT NULL CHECK (length(trim(operation)) > 0),
                        name TEXT NOT NULL CHECK (length(trim(name)) > 0),
                        status TEXT NOT NULL CHECK (status IN ('ok', 'error', 'cancelled')),
                        error_type TEXT,
                        round_number INTEGER CHECK (round_number IS NULL OR round_number >= 1),
                        started_at TEXT NOT NULL,
                        ended_at TEXT NOT NULL,
                        elapsed_ms REAL NOT NULL CHECK (elapsed_ms >= 0),
                        ttft_ms REAL CHECK (ttft_ms IS NULL OR ttft_ms >= 0),
                        model TEXT,
                        finish_reason TEXT,
                        input_tokens INTEGER CHECK (input_tokens IS NULL OR input_tokens >= 0),
                        output_tokens INTEGER CHECK (output_tokens IS NULL OR output_tokens >= 0),
                        tool_name TEXT,
                        tool_call_id TEXT,
                        tool_is_error INTEGER CHECK (tool_is_error IS NULL OR tool_is_error IN (0, 1)),
                        context_budget_json TEXT,
                        attributes_json TEXT NOT NULL DEFAULT '{}',
                        payload_json TEXT,
                        UNIQUE (run_id, sequence)
                    );

                    CREATE INDEX idx_runs_started_at ON runs(started_at DESC);
                    CREATE INDEX idx_runs_status_started_at ON runs(status, started_at);
                    CREATE INDEX idx_runs_role_started_at ON runs(role_id, started_at DESC);
                    CREATE INDEX idx_spans_run_seq ON spans(run_id, sequence);
                    CREATE INDEX idx_spans_op_tool ON spans(operation, tool_name, status);

                    PRAGMA user_version = 1;
                """)
                legacy_trace_1 = _make_trace(
                    "1" * 32,
                    role_id="role-legacy-1",
                    trigger="send",
                    started_at="2026-11-20T10:00:00.000000Z",
                    ended_at="2026-11-20T10:00:01.250000Z",
                )
                legacy_trace_2 = _make_trace(
                    "2" * 32,
                    role_id="role-legacy-2",
                    trigger="direct",
                    started_at="2026-11-21T10:00:00.000000Z",
                    ended_at="2026-11-21T10:00:01.250000Z",
                )
                legacy_runs_cols = (
                    "run_id, trace_id, schema_version, role_id, conversation_id, trigger, "
                    "status, stop_reason, started_at, ended_at, elapsed_ms, model, "
                    "input_tokens, output_tokens, round_count, tool_call_count, tool_error_count, "
                    "message_ids_json, memory_ids_json, context_budget_json, content_captured, "
                    "attributes_json"
                )
                legacy_spans_cols = (
                    "span_id, run_id, parent_span_id, sequence, operation, name, status, error_type, "
                    "round_number, started_at, ended_at, elapsed_ms, ttft_ms, model, finish_reason, "
                    "input_tokens, output_tokens, tool_name, tool_call_id, tool_is_error, "
                    "context_budget_json, attributes_json, payload_json"
                )
                for trace in (legacy_trace_1, legacy_trace_2):
                    legacy_conn.execute(
                        f"INSERT INTO runs ({legacy_runs_cols}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
                    for span in trace.spans:
                        legacy_conn.execute(
                            f"INSERT INTO spans ({legacy_spans_cols}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
                            ),
                        )
                with self.assertRaises(sqlite3.IntegrityError):
                    legacy_conn.execute(
                        f"INSERT INTO runs ({legacy_runs_cols}) VALUES (?, ?, 1, 'r', 'c', 'consolidate', 'ok', 'completed', ?, ?, 1.0, 'm', 1, 1, 1, 0, 0, '[]', '[]', NULL, 0, '{{}}')",
                        (
                            "9" * 32,
                            "9" * 32,
                            legacy_trace_1.started_at,
                            legacy_trace_1.ended_at,
                        ),
                    )
                legacy_conn.commit()

            conn = connect_traces(db_path)
            try:
                self.assertEqual(
                    int(conn.execute("PRAGMA user_version").fetchone()[0]), 1
                )
                self.assertEqual(
                    int(conn.execute("PRAGMA foreign_keys").fetchone()[0]), 1
                )
                self.assertEqual(
                    conn.execute("PRAGMA foreign_key_check").fetchall(), []
                )
                runs_sql = str(
                    conn.execute(
                        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'runs'"
                    ).fetchone()[0]
                )
                self.assertIn("'consolidate'", runs_sql)

                store = TraceStore(conn)
                self.assertEqual(store.get_run("1" * 32), legacy_trace_1)
                self.assertEqual(store.get_run("2" * 32), legacy_trace_2)

                consolidate_trace = _make_trace(
                    "3" * 32,
                    role_id="role-legacy-1",
                    conversation_id=None,
                    trigger="consolidate",
                    started_at="2026-11-22T10:00:00.000000Z",
                    ended_at="2026-11-22T10:00:01.250000Z",
                )
                store.record(consolidate_trace)
                self.assertEqual(store.get_run("3" * 32), consolidate_trace)

                # Deleting a migrated run must cascade to delete its spans.
                with conn:
                    conn.execute("DELETE FROM runs WHERE run_id = ?", ("1" * 32,))
                self.assertIsNone(store.get_run("1" * 32))
                self.assertEqual(
                    int(
                        conn.execute(
                            "SELECT COUNT(*) FROM spans WHERE run_id = ?", ("1" * 32,)
                        ).fetchone()[0]
                    ),
                    0,
                )
                self.assertEqual(
                    int(
                        conn.execute(
                            "SELECT COUNT(*) FROM spans WHERE run_id = ?", ("2" * 32,)
                        ).fetchone()[0]
                    ),
                    len(legacy_trace_2.spans),
                )
            finally:
                close_traces(conn)

            # Re-opening via connect_traces() must be idempotent.
            reopened = connect_traces(db_path)
            try:
                self.assertEqual(
                    int(reopened.execute("PRAGMA user_version").fetchone()[0]), 1
                )
                self.assertEqual(
                    reopened.execute("PRAGMA foreign_key_check").fetchall(), []
                )
                reopened_store = TraceStore(reopened)
                self.assertIsNone(reopened_store.get_run("1" * 32))
                self.assertEqual(reopened_store.get_run("2" * 32), legacy_trace_2)
                self.assertEqual(reopened_store.get_run("3" * 32), consolidate_trace)
            finally:
                close_traces(reopened)

    def test_connect_traces_migrates_consolidate_db_for_wakeup_zero_content(
        self,
    ) -> None:
        """验证仅含 'consolidate' 的旧轨迹库经 connect_traces() 原地升级支持 'wakeup' 与零正文属性。"""
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "traces_legacy_consolidate.sqlite3"
            legacy_conn = sqlite3.connect(db_path)
            try:
                legacy_conn.executescript(
                    """
                    CREATE TABLE runs (
                        run_id TEXT PRIMARY KEY,
                        trace_id TEXT NOT NULL,
                        schema_version INTEGER NOT NULL DEFAULT 1,
                        role_id TEXT,
                        conversation_id TEXT,
                        trigger TEXT NOT NULL CHECK (trigger IN ('send', 'continue', 'retry', 'direct', 'consolidate')),
                        status TEXT NOT NULL CHECK (status IN ('ok', 'error', 'cancelled')),
                        stop_reason TEXT NOT NULL CHECK (length(trim(stop_reason)) > 0),
                        started_at TEXT NOT NULL,
                        ended_at TEXT NOT NULL,
                        elapsed_ms REAL NOT NULL CHECK (elapsed_ms >= 0),
                        model TEXT,
                        input_tokens INTEGER CHECK (input_tokens IS NULL OR input_tokens >= 0),
                        output_tokens INTEGER CHECK (output_tokens IS NULL OR output_tokens >= 0),
                        cached_tokens INTEGER CHECK (cached_tokens IS NULL OR cached_tokens >= 0),
                        round_count INTEGER NOT NULL DEFAULT 0 CHECK (round_count >= 0),
                        tool_call_count INTEGER NOT NULL DEFAULT 0 CHECK (tool_call_count >= 0),
                        tool_error_count INTEGER NOT NULL DEFAULT 0 CHECK (tool_error_count >= 0),
                        message_ids_json TEXT NOT NULL DEFAULT '[]',
                        memory_ids_json TEXT NOT NULL DEFAULT '[]',
                        context_budget_json TEXT,
                        content_captured INTEGER NOT NULL DEFAULT 0 CHECK (content_captured IN (0, 1)),
                        attributes_json TEXT NOT NULL DEFAULT '{}'
                    );
                    CREATE TABLE spans (
                        span_id TEXT PRIMARY KEY,
                        run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
                        parent_span_id TEXT,
                        sequence INTEGER NOT NULL CHECK (sequence >= 0),
                        operation TEXT NOT NULL,
                        name TEXT NOT NULL,
                        status TEXT NOT NULL CHECK (status IN ('ok', 'error', 'cancelled')),
                        error_type TEXT,
                        round_number INTEGER,
                        started_at TEXT NOT NULL,
                        ended_at TEXT NOT NULL,
                        elapsed_ms REAL NOT NULL CHECK (elapsed_ms >= 0),
                        ttft_ms REAL CHECK (ttft_ms IS NULL OR ttft_ms >= 0),
                        model TEXT,
                        finish_reason TEXT,
                        tool_name TEXT,
                        tool_call_id TEXT,
                        tool_is_error INTEGER,
                        input_tokens INTEGER,
                        output_tokens INTEGER,
                        cached_tokens INTEGER,
                        context_budget_json TEXT,
                        attributes_json TEXT NOT NULL DEFAULT '{}',
                        payload_json TEXT,
                        UNIQUE (run_id, sequence)
                    );
                    PRAGMA user_version = 1;
                    """
                )
            finally:
                legacy_conn.close()

            conn = connect_traces(db_path)
            try:
                runs_sql = str(
                    conn.execute(
                        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'runs'"
                    ).fetchone()[0]
                )
                self.assertIn("'wakeup'", runs_sql)
                self.assertIn("'subagent'", runs_sql)
                self.assertEqual(
                    conn.execute("PRAGMA foreign_key_check").fetchall(), []
                )

                store = TraceStore(conn)
                wakeup_trace = _make_trace(
                    "9" * 32,
                    role_id="role-wakeup",
                    conversation_id="conv-1",
                    trigger="wakeup",
                    started_at="2026-11-23T10:00:00.000000Z",
                    ended_at="2026-11-23T10:00:01.000000Z",
                ).model_copy(
                    update={
                        "content_captured": False,
                        "attributes": {
                            "wakeup_event_count": 2,
                            "wakeup_max_trust": "workspace",
                        },
                    }
                )
                store.record(wakeup_trace)
                self.assertEqual(store.get_run("9" * 32), wakeup_trace)

                # Also verify v1 DB that already had 'wakeup' (but not 'subagent') migrates idempotently
                subagent_db = Path(directory) / "traces_legacy_wakeup.sqlite3"
                wakeup_legacy = sqlite3.connect(subagent_db)
                try:
                    wakeup_legacy.executescript(
                        """
                        CREATE TABLE runs (
                            run_id TEXT PRIMARY KEY,
                            trace_id TEXT NOT NULL,
                            schema_version INTEGER NOT NULL DEFAULT 1,
                            role_id TEXT,
                            conversation_id TEXT,
                            trigger TEXT NOT NULL CHECK (trigger IN ('send', 'continue', 'retry', 'direct', 'consolidate', 'wakeup')),
                            status TEXT NOT NULL CHECK (status IN ('ok', 'error', 'cancelled')),
                            stop_reason TEXT NOT NULL CHECK (length(trim(stop_reason)) > 0),
                            started_at TEXT NOT NULL,
                            ended_at TEXT NOT NULL,
                            elapsed_ms REAL NOT NULL CHECK (elapsed_ms >= 0),
                            model TEXT,
                            input_tokens INTEGER,
                            output_tokens INTEGER,
                            cached_tokens INTEGER,
                            round_count INTEGER NOT NULL DEFAULT 0,
                            tool_call_count INTEGER NOT NULL DEFAULT 0,
                            tool_error_count INTEGER NOT NULL DEFAULT 0,
                            message_ids_json TEXT NOT NULL DEFAULT '[]',
                            memory_ids_json TEXT NOT NULL DEFAULT '[]',
                            context_budget_json TEXT,
                            content_captured INTEGER NOT NULL DEFAULT 0,
                            attributes_json TEXT NOT NULL DEFAULT '{}'
                        );
                        CREATE TABLE spans (
                            span_id TEXT PRIMARY KEY,
                            run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
                            parent_span_id TEXT,
                            sequence INTEGER NOT NULL CHECK (sequence >= 0),
                            operation TEXT NOT NULL,
                            name TEXT NOT NULL,
                            status TEXT NOT NULL CHECK (status IN ('ok', 'error', 'cancelled')),
                            error_type TEXT,
                            round_number INTEGER,
                            started_at TEXT NOT NULL,
                            ended_at TEXT NOT NULL,
                            elapsed_ms REAL NOT NULL CHECK (elapsed_ms >= 0),
                            ttft_ms REAL,
                            model TEXT,
                            finish_reason TEXT,
                            tool_name TEXT,
                            tool_call_id TEXT,
                            tool_is_error INTEGER,
                            input_tokens INTEGER,
                            output_tokens INTEGER,
                            cached_tokens INTEGER,
                            context_budget_json TEXT,
                            attributes_json TEXT NOT NULL DEFAULT '{}',
                            payload_json TEXT,
                            UNIQUE (run_id, sequence)
                        );
                        PRAGMA user_version = 1;
                        """
                    )
                finally:
                    wakeup_legacy.close()
                sub_conn = connect_traces(subagent_db)
                try:
                    sub_sql = str(
                        sub_conn.execute(
                            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'runs'"
                        ).fetchone()[0]
                    )
                    self.assertIn("'subagent'", sub_sql)
                    sub_store = TraceStore(sub_conn)
                    sub_trace = _make_trace(
                        "a" * 32,
                        role_id="role-sub",
                        conversation_id="conv-1",
                        trigger="subagent",
                        started_at="2026-12-06T10:00:00.000000Z",
                        ended_at="2026-12-06T10:00:01.000000Z",
                    ).model_copy(
                        update={
                            "content_captured": False,
                            "attributes": {
                                "task_id": "task_bg_1",
                                "profile": "general",
                            },
                        }
                    )
                    sub_store.record(sub_trace)
                    self.assertEqual(sub_store.get_run("a" * 32), sub_trace)
                finally:
                    close_traces(sub_conn)
            finally:
                close_traces(conn)

    def test_cached_tokens_roundtrip_observer_aggregation_and_v1_migration(
        self,
    ) -> None:
        """验证 cached_tokens 存取、JSONL 往返、TraceObserver 聚合与两类旧版 v1 轨迹库幂等迁移。"""
        base_trace = _make_trace("a" * 32)
        cached_spans = tuple(
            span.model_copy(update={"cached_tokens": 64})
            if span.operation in ("invoke_agent", "chat")
            else span
            for span in base_trace.spans
        )
        cached_trace = base_trace.model_copy(
            update={"cached_tokens": 64, "spans": cached_spans}
        )

        # 1. Store + JSONL roundtrip + legacy JSON without cached_tokens
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "traces.sqlite3"
            jsonl_path = Path(directory) / "runs.jsonl"
            conn = connect_traces(db_path)
            try:
                store = TraceStore(conn)
                store.record(cached_trace)
                self.assertEqual(store.get_run("a" * 32), cached_trace)
                self.assertEqual(export_runs_jsonl(store, jsonl_path), 1)
                self.assertEqual(list(iter_runs_jsonl(jsonl_path)), [cached_trace])
            finally:
                close_traces(conn)

            legacy_dict = cached_trace.model_dump(mode="json")
            legacy_dict.pop("cached_tokens", None)
            for span_dict in legacy_dict["spans"]:
                span_dict.pop("cached_tokens", None)
            validated_legacy = RunTrace.model_validate_json(json.dumps(legacy_dict))
            self.assertIsNone(validated_legacy.cached_tokens)
            self.assertTrue(
                all(span.cached_tokens is None for span in validated_legacy.spans)
            )

        # 2. TraceObserver aggregation across chat + compaction + memory_flush + memory_consolidation
        ts = "2026-11-30T12:00:00.000000Z"
        observer = TraceObserver("b" * 32, role_id="role-1", trigger="send")
        observer.on_event(TurnStartEvent(run_id="b" * 32, round_number=1))
        observer.on_event(
            MessageEndEvent(
                run_id="b" * 32,
                message_id="m1",
                message=AssistantMessage(
                    message_id="m1",
                    content=(TextContent(text="step1"),),
                    model="m",
                    usage=Usage(input_tokens=100, output_tokens=10, cached_tokens=40),
                    finish_reason="tool_calls",
                ),
            )
        )
        observer.on_memory_flush(
            MemoryFlushRecorded(
                run_id="b" * 32,
                trigger="inter_round",
                outcome="ok",
                started_at=ts,
                ended_at=ts,
                elapsed_ms=5.0,
                round_number=2,
                model="m",
                input_tokens=50,
                output_tokens=5,
                cached_tokens=0,
            )
        )
        observer.on_memory_consolidation(
            MemoryConsolidationRecorded(
                run_id="b" * 32,
                trigger="compaction",
                outcome="ok",
                started_at=ts,
                ended_at=ts,
                elapsed_ms=5.0,
                round_number=2,
                model="m",
                input_tokens=60,
                output_tokens=6,
                cached_tokens=20,
            )
        )
        observer.on_compaction(
            CompactionRecorded(
                run_id="b" * 32,
                trigger="inter_round",
                outcome="compacted",
                started_at=ts,
                ended_at=ts,
                elapsed_ms=5.0,
                round_number=2,
                model="m",
                input_tokens=70,
                output_tokens=7,
                cached_tokens=30,
            )
        )
        observer.on_event(TurnStartEvent(run_id="b" * 32, round_number=2))
        observer.on_event(
            MessageEndEvent(
                run_id="b" * 32,
                message_id="m2",
                message=AssistantMessage(
                    message_id="m2",
                    content=(TextContent(text="done"),),
                    model="m",
                    usage=Usage(input_tokens=120, output_tokens=12, cached_tokens=None),
                    finish_reason="stop",
                ),
            )
        )
        observer.on_event(AgentEndEvent(run_id="b" * 32, messages=[], status="ok"))
        agg_trace = observer.finalize("ok")
        self.assertEqual(agg_trace.cached_tokens, 90)
        self.assertEqual(agg_trace.spans[0].cached_tokens, 90)
        chat_spans = [sp for sp in agg_trace.spans if sp.operation == "chat"]
        self.assertEqual([sp.cached_tokens for sp in chat_spans], [40, None])

        # Unreported cache metrics remain None (not coerced to 0)
        no_cache_observer = TraceObserver("c" * 32, role_id="role-1", trigger="send")
        no_cache_observer.on_event(TurnStartEvent(run_id="c" * 32, round_number=1))
        no_cache_observer.on_event(
            MessageEndEvent(
                run_id="c" * 32,
                message_id="m3",
                message=AssistantMessage(
                    message_id="m3",
                    content=(TextContent(text="ok"),),
                    model="m",
                    usage=Usage(input_tokens=50, output_tokens=5),
                    finish_reason="stop",
                ),
            )
        )
        no_cache_trace = no_cache_observer.finalize("ok")
        self.assertIsNone(no_cache_trace.cached_tokens)

        # 3. Migration of (a) v1 DB with 'consolidate' but without cached_tokens
        #    and (b) older v1 DB without BOTH 'consolidate' and cached_tokens
        for case_name, trigger_sql in (
            (
                "with_consolidate_without_cached_tokens",
                "CHECK (trigger IN ('send', 'continue', 'retry', 'direct', 'consolidate'))",
            ),
            (
                "without_consolidate_and_without_cached_tokens",
                "CHECK (trigger IN ('send', 'continue', 'retry', 'direct'))",
            ),
        ):
            with self.subTest(case=case_name), TemporaryDirectory() as directory:
                db_path = Path(directory) / "legacy.sqlite3"
                with closing(sqlite3.connect(db_path)) as raw:
                    raw.executescript(f"""
                        PRAGMA foreign_keys = ON;
                        CREATE TABLE runs (
                            run_id TEXT PRIMARY KEY,
                            trace_id TEXT NOT NULL,
                            schema_version INTEGER NOT NULL DEFAULT 1,
                            role_id TEXT,
                            conversation_id TEXT,
                            trigger TEXT NOT NULL {trigger_sql},
                            status TEXT NOT NULL CHECK (status IN ('ok', 'error', 'cancelled')),
                            stop_reason TEXT NOT NULL CHECK (length(trim(stop_reason)) > 0),
                            started_at TEXT NOT NULL,
                            ended_at TEXT NOT NULL,
                            elapsed_ms REAL NOT NULL CHECK (elapsed_ms >= 0),
                            model TEXT,
                            input_tokens INTEGER CHECK (input_tokens IS NULL OR input_tokens >= 0),
                            output_tokens INTEGER CHECK (output_tokens IS NULL OR output_tokens >= 0),
                            round_count INTEGER NOT NULL DEFAULT 0 CHECK (round_count >= 0),
                            tool_call_count INTEGER NOT NULL DEFAULT 0 CHECK (tool_call_count >= 0),
                            tool_error_count INTEGER NOT NULL DEFAULT 0 CHECK (tool_error_count >= 0),
                            message_ids_json TEXT NOT NULL DEFAULT '[]',
                            memory_ids_json TEXT NOT NULL DEFAULT '[]',
                            context_budget_json TEXT,
                            content_captured INTEGER NOT NULL DEFAULT 0 CHECK (content_captured IN (0, 1)),
                            attributes_json TEXT NOT NULL DEFAULT '{{}}'
                        );
                        CREATE TABLE spans (
                            span_id TEXT PRIMARY KEY,
                            run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
                            parent_span_id TEXT REFERENCES spans(span_id) ON DELETE CASCADE,
                            sequence INTEGER NOT NULL CHECK (sequence >= 0),
                            operation TEXT NOT NULL CHECK (length(trim(operation)) > 0),
                            name TEXT NOT NULL CHECK (length(trim(name)) > 0),
                            status TEXT NOT NULL CHECK (status IN ('ok', 'error', 'cancelled')),
                            error_type TEXT,
                            round_number INTEGER CHECK (round_number IS NULL OR round_number >= 1),
                            started_at TEXT NOT NULL,
                            ended_at TEXT NOT NULL,
                            elapsed_ms REAL NOT NULL CHECK (elapsed_ms >= 0),
                            ttft_ms REAL CHECK (ttft_ms IS NULL OR ttft_ms >= 0),
                            model TEXT,
                            finish_reason TEXT,
                            input_tokens INTEGER CHECK (input_tokens IS NULL OR input_tokens >= 0),
                            output_tokens INTEGER CHECK (output_tokens IS NULL OR output_tokens >= 0),
                            tool_name TEXT,
                            tool_call_id TEXT,
                            tool_is_error INTEGER CHECK (tool_is_error IS NULL OR tool_is_error IN (0, 1)),
                            context_budget_json TEXT,
                            attributes_json TEXT NOT NULL DEFAULT '{{}}',
                            payload_json TEXT,
                            UNIQUE (run_id, sequence)
                        );
                        CREATE INDEX idx_runs_started_at ON runs(started_at DESC);
                        CREATE INDEX idx_runs_status_started_at ON runs(status, started_at);
                        CREATE INDEX idx_runs_role_started_at ON runs(role_id, started_at DESC);
                        CREATE INDEX idx_spans_run_seq ON spans(run_id, sequence);
                        CREATE INDEX idx_spans_op_tool ON spans(operation, tool_name, status);
                        PRAGMA user_version = 1;
                    """)
                    raw.execute(
                        """INSERT INTO runs (
                            run_id, trace_id, schema_version, role_id, conversation_id, trigger,
                            status, stop_reason, started_at, ended_at, elapsed_ms, model,
                            input_tokens, output_tokens
                        ) VALUES (?, ?, 1, 'r1', 'c1', 'send', 'ok', 'completed', ?, ?, 10.0, 'm', 20, 5)""",
                        ("0" * 32, "0" * 32, ts, ts),
                    )
                    raw.execute(
                        """INSERT INTO spans (
                            span_id, run_id, parent_span_id, sequence, operation, name,
                            status, started_at, ended_at, elapsed_ms
                        ) VALUES ('root000000000000', ?, NULL, 0, 'invoke_agent', 'invoke_agent', 'ok', ?, ?, 10.0)""",
                        ("0" * 32, ts, ts),
                    )
                    raw.commit()

                migrated_conn = connect_traces(db_path)
                try:
                    migrated_store = TraceStore(migrated_conn)
                    legacy_loaded = migrated_store.get_run("0" * 32)
                    assert legacy_loaded is not None
                    self.assertIsNone(legacy_loaded.cached_tokens)
                    self.assertIsNone(legacy_loaded.spans[0].cached_tokens)

                    new_trace = cached_trace.model_copy(
                        update={
                            "run_id": "e" * 32,
                            "trace_id": "e" * 32,
                            "trigger": "consolidate",
                        }
                    )
                    migrated_store.record(new_trace)
                    self.assertEqual(migrated_store.get_run("e" * 32), new_trace)

                    with migrated_conn:
                        migrated_conn.execute(
                            "DELETE FROM runs WHERE run_id = ?", ("0" * 32,)
                        )
                    self.assertEqual(
                        migrated_conn.execute("PRAGMA foreign_key_check").fetchall(), []
                    )
                finally:
                    close_traces(migrated_conn)

                # Second open is idempotent
                reopened_conn = connect_traces(db_path)
                try:
                    self.assertEqual(
                        TraceStore(reopened_conn).get_run("e" * 32), new_trace
                    )
                finally:
                    close_traces(reopened_conn)

    def test_tool_approval_span_and_security_attributes_zero_content_persistence(
        self,
    ) -> None:
        run_id = "f" * 32
        secret_cmd = "cat /etc/shadow"
        secret_reason = "SECRET_REJECT_REASON"
        secret_intent = "SECRET_INTENT_TEXT"
        observer = TraceObserver(run_id, role_id="role-1", trigger="send")
        observer.on_event(TurnStartEvent(run_id=run_id, round_number=1))
        observer.on_event(
            MessageEndEvent(
                run_id=run_id,
                message_id="m-assist",
                message=AssistantMessage(
                    message_id="m-assist",
                    content=(
                        ToolCallContent(
                            tool_call_id="tc-1",
                            name="bash",
                            arguments={"command": secret_cmd},
                        ),
                    ),
                    model="m",
                    finish_reason="tool_calls",
                ),
            )
        )
        observer.on_event(
            ToolApprovalRequestedEvent(
                run_id=run_id,
                approval_id="app-1",
                tool_call_id="tc-1",
                tool_name="bash",
                domain="host_command",
                risk_level="L3",
                source="builtin",
                summary=f"执行本机命令：{secret_cmd}",
                display={"command": secret_cmd, "cwd": "/tmp", "timeout": 5},
                tainted=True,
                taint_warning="来源：read",
                claimed_intent=secret_intent,
            )
        )
        observer.on_event(
            ToolApprovalResolvedEvent(
                run_id=run_id,
                approval_id="app-1",
                tool_call_id="tc-1",
                tool_name="bash",
                decision="rejected",
                reason=secret_reason,
            )
        )
        observer.on_event(
            ToolExecutionStartEvent(
                run_id=run_id,
                tool_call_id="tc-1",
                tool_name="bash",
                args={"command": secret_cmd},
                intent=secret_intent,
            )
        )
        observer.on_event(
            ToolExecutionEndEvent(
                run_id=run_id,
                tool_call_id="tc-1",
                tool_name="bash",
                result=AgentToolResult(
                    content=(TextContent(text=f"拒绝：{secret_reason}"),),
                    details={
                        "error_type": "denied",
                        "veto_code": "sensitive_path",
                        "loop_guard_triggered": False,
                        "content_trust": "workspace",
                        "secrets_scrubbed": True,
                    },
                ),
                is_error=True,
            )
        )
        observer.on_event(
            TurnEndEvent(run_id=run_id, round_number=1, status="ok", tool_results=[])
        )
        observer.on_event(AgentEndEvent(run_id=run_id, messages=[], status="ok"))
        trace = observer.finalize("ok")

        self.assertFalse(trace.content_captured)
        serialized = trace.model_dump_json()
        for forbidden in (secret_cmd, secret_reason, secret_intent):
            self.assertNotIn(forbidden, serialized)

        approval_span = next(s for s in trace.spans if s.operation == "tool_approval")
        self.assertEqual(approval_span.attributes["domain"], "host_command")
        self.assertEqual(approval_span.attributes["risk_level"], "L3")
        self.assertEqual(approval_span.attributes["source"], "builtin")
        self.assertEqual(approval_span.attributes["decision"], "rejected")
        self.assertIs(approval_span.attributes["tainted"], True)
        self.assertIn("wait_ms", approval_span.attributes)

        exec_span = next(s for s in trace.spans if s.operation == "execute_tool")
        self.assertEqual(exec_span.attributes["content_trust"], "workspace")
        self.assertIs(exec_span.attributes["secrets_scrubbed"], True)
        self.assertIs(exec_span.attributes["loop_guard_triggered"], False)
        self.assertEqual(exec_span.attributes["veto_code"], "sensitive_path")
        self.assertNotIn("retry_count", exec_span.attributes)

        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "traces.sqlite3"
            conn = connect_traces(db_path)
            try:
                self.assertEqual(
                    int(conn.execute("PRAGMA user_version").fetchone()[0]),
                    TRACE_SCHEMA_VERSION,
                )
                store = TraceStore(conn)
                store.record(trace)
                loaded = store.get_run(run_id)
                self.assertEqual(loaded, trace)
            finally:
                close_traces(conn)

    def test_execute_tool_span_records_positive_int_retry_count_only(self) -> None:
        """验证 execute_tool 跨度仅记录正整数 retry_count（排除 bool/0），且维持零正文不变量。"""
        run_id = "e" * 32
        secret_arg = "SECRET_ARG_VALUE"
        secret_out = "SECRET_OUTPUT_VALUE"
        observer = TraceObserver(run_id, role_id="role-1", trigger="send")
        observer.on_event(TurnStartEvent(run_id=run_id, round_number=1))
        detail_cases: tuple[dict[str, JsonValue], ...] = (
            {"retry_count": 2, "content_trust": "trusted"},
            {"retry_count": 0, "content_trust": "trusted"},
            {"retry_count": True, "content_trust": "trusted"},
        )
        for idx, details in enumerate(detail_cases, start=1):
            tc_id = f"tc-retry-{idx}"
            observer.on_event(
                ToolExecutionStartEvent(
                    run_id=run_id,
                    tool_call_id=tc_id,
                    tool_name="read_file",
                    args={"path": secret_arg},
                )
            )
            observer.on_event(
                ToolExecutionEndEvent(
                    run_id=run_id,
                    tool_call_id=tc_id,
                    tool_name="read_file",
                    result=AgentToolResult(
                        content=(TextContent(text=secret_out),),
                        details=details,
                    ),
                    is_error=False,
                )
            )
        observer.on_event(
            TurnEndEvent(run_id=run_id, round_number=1, status="ok", tool_results=[])
        )
        observer.on_event(AgentEndEvent(run_id=run_id, messages=[], status="ok"))
        trace = observer.finalize("ok")

        self.assertFalse(trace.content_captured)
        serialized = trace.model_dump_json()
        self.assertNotIn(secret_arg, serialized)
        self.assertNotIn(secret_out, serialized)

        exec_spans = [s for s in trace.spans if s.operation == "execute_tool"]
        self.assertEqual(len(exec_spans), 3)
        self.assertEqual(exec_spans[0].attributes.get("retry_count"), 2)
        self.assertNotIn("retry_count", exec_spans[1].attributes)
        self.assertNotIn("retry_count", exec_spans[2].attributes)
        for span in exec_spans:
            self.assertIsNone(span.payload)

    def test_subagent_span_clamping_zero_payload_and_stop_reason_isolation(
        self,
    ) -> None:
        """验证 on_subagent 时间夹紧与父边界扩张、零正文强制清空 payload 及子代理错误不劫持父 stop_reason。"""
        run_id = "9" * 32
        observer = TraceObserver(
            run_id,
            role_id="role-1",
            trigger="send",
            capture=TraceCaptureConfig(capture_content=False),
        )
        observer.on_event(TurnStartEvent(run_id=run_id, round_number=1))
        observer.on_event(
            ToolExecutionStartEvent(
                run_id=run_id,
                tool_call_id="tc-spawn",
                tool_name="spawn",
                args={"task": "secret task"},
            )
        )
        early_ts = "2020-01-01T00:00:00.000000Z"
        future_start = "2099-01-01T00:00:00.000000Z"
        future_end = advance_utc_iso(future_start, 25.0)
        observer.on_subagent(
            SubagentRecorded(
                run_id="sub-1",
                parent_tool_call_id="tc-spawn",
                tool_name="spawn",
                status="error",
                stop_reason="max_requests",
                started_at=early_ts,
                ended_at=future_end,
                elapsed_ms=25.0,
                round_count=6,
                tool_call_count=1,
                tool_error_count=1,
                model="sub-model",
                input_tokens=40,
                output_tokens=10,
                cached_tokens=5,
                error_type="request_limit",
                spans=(
                    TraceSpan(
                        span_id="subchat000000001",
                        parent_span_id="child-root",
                        sequence=1,
                        operation="subagent_chat",
                        name="subagent_chat",
                        status="error",
                        error_type="request_limit",
                        round_number=6,
                        started_at=early_ts,
                        ended_at=early_ts,
                        elapsed_ms=1.0,
                        payload=ChatPayload(reply_preview="SHOULD_BE_STRIPPED"),
                    ),
                    TraceSpan(
                        span_id="subtool000000002",
                        parent_span_id="child-root",
                        sequence=2,
                        operation="subagent_execute_tool",
                        name="subagent_execute_tool:read_file",
                        status="error",
                        error_type="tool_error",
                        round_number=1,
                        started_at=future_start,
                        ended_at=future_end,
                        elapsed_ms=25.0,
                        tool_name="read_file",
                        tool_call_id="sub-call-1",
                        tool_is_error=True,
                        payload=ExecuteToolPayload(tool_result_summary="LEAK"),
                    ),
                ),
            )
        )
        observer.on_event(
            ToolExecutionEndEvent(
                run_id=run_id,
                tool_call_id="tc-spawn",
                tool_name="spawn",
                result=AgentToolResult(
                    content=(TextContent(text="子代理达到上限"),),
                    details={"content_trust": "trusted"},
                ),
                is_error=True,
            )
        )
        observer.on_event(
            TurnEndEvent(run_id=run_id, round_number=1, status="ok", tool_results=[])
        )
        observer.on_event(AgentEndEvent(run_id=run_id, messages=[], status="ok"))
        trace = observer.finalize("error", error_type="unexpected_error")

        assert_span_tree_valid(trace)
        self.assertNotIn("SHOULD_BE_STRIPPED", trace.model_dump_json())
        self.assertNotIn("LEAK", trace.model_dump_json())
        self.assertEqual(trace.input_tokens, 40)
        self.assertEqual(trace.output_tokens, 10)
        self.assertEqual(trace.cached_tokens, 5)
        self.assertEqual(trace.stop_reason, "internal_error")
        self.assertEqual(
            infer_stop_reason(
                trace.spans,
                status="error",
                error_type=None,
                last_finish_reason=None,
            ),
            "internal_error",
        )
        parent_span = next(
            s
            for s in trace.spans
            if s.operation == "execute_tool" and s.tool_name == "spawn"
        )
        self.assertGreaterEqual(parent_span.ended_at, future_end)
        self.assertGreater(parent_span.elapsed_ms, 0.0)


if __name__ == "__main__":
    unittest.main()
