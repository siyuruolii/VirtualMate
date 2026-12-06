"""初始化独立轨迹 SQLite WAL 连接、版本校验与安全关闭流程。"""

import sqlite3
from contextlib import suppress
from pathlib import Path

from .repository import FailingTraceSink, TraceStore

TRACE_SCHEMA_VERSION = 1

_RUN_COLUMNS = (
    "run_id, trace_id, schema_version, role_id, conversation_id, trigger, status, "
    "stop_reason, started_at, ended_at, elapsed_ms, model, input_tokens, "
    "output_tokens, cached_tokens, round_count, tool_call_count, tool_error_count, "
    "message_ids_json, memory_ids_json, context_budget_json, content_captured, "
    "attributes_json"
)
_RUN_INDEX_DDLS = (
    "CREATE INDEX IF NOT EXISTS idx_runs_started_at ON runs(started_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_runs_status_started_at ON runs(status, started_at)",
    "CREATE INDEX IF NOT EXISTS idx_runs_role_started_at ON runs(role_id, started_at DESC)",
)


def _build_runs_table_ddl(table_name: str, *, if_not_exists: bool = False) -> str:
    """构造 runs（或迁移临时表）的 SQLite DDL，确保建表与原地重建定义一致。"""
    exists_clause = "IF NOT EXISTS " if if_not_exists else ""
    return f"""
        CREATE TABLE {exists_clause}{table_name} (
            run_id TEXT PRIMARY KEY,
            trace_id TEXT NOT NULL,
            schema_version INTEGER NOT NULL DEFAULT 1,
            role_id TEXT,
            conversation_id TEXT,
            trigger TEXT NOT NULL CHECK (trigger IN ('send', 'continue', 'retry', 'direct', 'consolidate', 'wakeup', 'subagent')),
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
            attributes_json TEXT NOT NULL DEFAULT '{{}}'
        )
    """


def _ensure_cached_tokens_columns(connection: sqlite3.Connection) -> None:
    """为旧版 v1 轨迹库的 runs 与 spans 表幂等补充 cached_tokens 列。"""
    for table_name in ("runs", "spans"):
        columns = {
            str(row["name"])
            for row in connection.execute(f"PRAGMA table_info({table_name})").fetchall()
        }
        if "cached_tokens" not in columns:
            connection.execute(
                f"ALTER TABLE {table_name} "
                "ADD COLUMN cached_tokens INTEGER "
                "CHECK (cached_tokens IS NULL OR cached_tokens >= 0)"
            )


def _ensure_runs_trigger_schema(connection: sqlite3.Connection) -> None:
    """检查 runs.trigger CHECK 约束并在旧版轨迹库上幂等重建 runs 表以支持全部触发来源。

    在禁用外键期间于显式事务内完成建新表、全量迁移、删旧表与重建索引，随后恢复
    PRAGMA foreign_keys = ON 并执行 PRAGMA foreign_key_check 校验级联引用完整性。
    """
    row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'runs'"
    ).fetchone()
    ddl_sql = str(row[0] or "") if row is not None else ""
    if row is None or (
        "'consolidate'" in ddl_sql and "'wakeup'" in ddl_sql and "'subagent'" in ddl_sql
    ):
        return

    if connection.in_transaction:
        connection.commit()
    connection.execute("PRAGMA foreign_keys = OFF")
    try:
        with connection:
            connection.execute("BEGIN")
            connection.execute(_build_runs_table_ddl("runs_migrated"))
            connection.execute(
                f"INSERT INTO runs_migrated ({_RUN_COLUMNS}) "
                f"SELECT {_RUN_COLUMNS} FROM runs"
            )
            connection.execute("DROP TABLE runs")
            connection.execute("ALTER TABLE runs_migrated RENAME TO runs")
            for index_sql in _RUN_INDEX_DDLS:
                connection.execute(index_sql)
    finally:
        connection.execute("PRAGMA foreign_keys = ON")

    violations = connection.execute("PRAGMA foreign_key_check").fetchall()
    if violations:
        raise sqlite3.IntegrityError(
            f"迁移 runs 表后检测到 {len(violations)} 条外键完整性违规。"
        )


def connect_traces(path: Path) -> sqlite3.Connection:
    """创建或打开轨迹数据库，校验 user_version、配置 WAL 模式并初始化表与索引。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA busy_timeout = 5000")
    connection.execute("PRAGMA foreign_keys = ON")

    version = int(connection.execute("PRAGMA user_version").fetchone()[0])
    tables = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    if (tables and version != TRACE_SCHEMA_VERSION) or (
        version not in (0, TRACE_SCHEMA_VERSION)
    ):
        connection.close()
        raise ValueError(
            f"不支持的轨迹数据库结构版本（user_version={version}，期望 {TRACE_SCHEMA_VERSION}）。"
        )

    runs_ddl = _build_runs_table_ddl("runs", if_not_exists=True)
    run_indexes_sql = ";\n        ".join(_RUN_INDEX_DDLS)
    connection.executescript(f"""
        PRAGMA journal_mode = WAL;
        PRAGMA synchronous = NORMAL;

        {runs_ddl};

        CREATE TABLE IF NOT EXISTS spans (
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
            cached_tokens INTEGER CHECK (cached_tokens IS NULL OR cached_tokens >= 0),
            tool_name TEXT,
            tool_call_id TEXT,
            tool_is_error INTEGER CHECK (tool_is_error IS NULL OR tool_is_error IN (0, 1)),
            context_budget_json TEXT,
            attributes_json TEXT NOT NULL DEFAULT '{{}}',
            payload_json TEXT,
            UNIQUE (run_id, sequence)
        );

        {run_indexes_sql};
        CREATE INDEX IF NOT EXISTS idx_spans_run_seq ON spans(run_id, sequence);
        CREATE INDEX IF NOT EXISTS idx_spans_op_tool ON spans(operation, tool_name, status);

        PRAGMA user_version = {TRACE_SCHEMA_VERSION};
    """)
    _ensure_cached_tokens_columns(connection)
    _ensure_runs_trigger_schema(connection)
    return connection


def close_traces(connection: sqlite3.Connection | None) -> None:
    """尽力执行 WAL checkpoint 截断并确保关闭 SQLite 连接，避免 Windows 文件句柄残留。"""
    if connection is None:
        return
    try:
        with suppress(sqlite3.Error):
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        connection.close()


def open_traces_best_effort(
    db_path: Path,
) -> tuple[sqlite3.Connection, TraceStore] | tuple[None, FailingTraceSink]:
    """尽力打开轨迹数据库并返回连接与仓储；失败时降级返回 (None, FailingTraceSink())。"""
    try:
        connection = connect_traces(db_path)
    except (sqlite3.Error, OSError, ValueError) as exc:
        return None, FailingTraceSink(f"无法打开轨迹数据库：{type(exc).__name__}")
    return connection, TraceStore(connection)
