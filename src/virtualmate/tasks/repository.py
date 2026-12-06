"""持久化后台任务注册表，提供按角色隔离的任务创建、尾部刷新、单事务终态流转与启动对账。"""

import sqlite3
from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

from .task import (
    TERMINAL_TASK_STATUSES,
    BackgroundTask,
    RecoveryPolicy,
    StartupTaskReconciliation,
    TaskKind,
    TaskStatus,
)

_TASK_COLUMNS = (
    "id, role_id, kind, recovery_policy, status, summary, "
    "origin_run_id, origin_tool_call_id, metadata_json, output_tail, "
    "output_truncated, checkpoint_json, exit_code, error_message, "
    "created_at, started_at, ended_at, updated_at"
)


def _now_utc_iso() -> str:
    """返回当前 UTC ISO 时间戳字符串。"""
    return datetime.now(UTC).isoformat()


def _row_to_task(row: sqlite3.Row) -> BackgroundTask:
    """将 SQLite 任务记录行反序列化为不可变 BackgroundTask 领域模型。"""
    return BackgroundTask(
        id=row["id"],
        role_id=row["role_id"],
        kind=row["kind"],
        recovery_policy=row["recovery_policy"],
        status=row["status"],
        summary=row["summary"],
        origin_run_id=row["origin_run_id"],
        origin_tool_call_id=row["origin_tool_call_id"],
        metadata_json=row["metadata_json"],
        output_tail=row["output_tail"],
        output_truncated=bool(row["output_truncated"]),
        checkpoint_json=row["checkpoint_json"],
        exit_code=row["exit_code"],
        error_message=row["error_message"],
        created_at=row["created_at"],
        started_at=row["started_at"],
        ended_at=row["ended_at"],
        updated_at=row["updated_at"],
    )


class TaskRegistry:
    """封装 task_registry 表在 SQLite 连接上的全生命周期持久化操作。"""

    def __init__(self, connection: sqlite3.Connection) -> None:
        """使用调用方管理的 SQLite 连接访问后台任务注册表。"""
        self.connection = connection

    def create(
        self,
        role_id: str,
        kind: TaskKind,
        summary: str,
        *,
        task_id: str | None = None,
        recovery_policy: RecoveryPolicy = "ephemeral",
        status: Literal["pending", "running"] = "running",
        origin_run_id: str | None = None,
        origin_tool_call_id: str | None = None,
        metadata_json: str = "{}",
        checkpoint_json: str | None = None,
        started_at: str | None = None,
        now: str | None = None,
    ) -> BackgroundTask:
        """校验任务字段并向 task_registry 写入新的待执行或运行中后台任务。"""
        timestamp = now or _now_utc_iso()
        resolved_id = task_id if task_id is not None else f"task_{uuid4().hex[:12]}"
        resolved_started = (
            (started_at if started_at is not None else timestamp)
            if status == "running"
            else started_at
        )
        task = BackgroundTask(
            id=resolved_id,
            role_id=role_id,
            kind=kind,
            recovery_policy=recovery_policy,
            status=status,
            summary=summary,
            origin_run_id=origin_run_id,
            origin_tool_call_id=origin_tool_call_id,
            metadata_json=metadata_json,
            output_tail="",
            output_truncated=False,
            checkpoint_json=checkpoint_json,
            exit_code=None,
            error_message=None,
            created_at=timestamp,
            started_at=resolved_started,
            ended_at=None,
            updated_at=timestamp,
        )
        with self.connection:
            self.connection.execute(
                f"""INSERT INTO task_registry ({_TASK_COLUMNS})
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    task.id,
                    task.role_id,
                    task.kind,
                    task.recovery_policy,
                    task.status,
                    task.summary,
                    task.origin_run_id,
                    task.origin_tool_call_id,
                    task.metadata_json,
                    task.output_tail,
                    int(task.output_truncated),
                    task.checkpoint_json,
                    task.exit_code,
                    task.error_message,
                    task.created_at,
                    task.started_at,
                    task.ended_at,
                    task.updated_at,
                ),
            )
        return task

    def get(self, task_id: str, *, role_id: str | None = None) -> BackgroundTask | None:
        """按任务标识与可选角色范围查询任务记录，不存在或越权时返回 None。"""
        normalized_id = task_id.strip()
        if not normalized_id:
            return None
        if role_id is None:
            row = self.connection.execute(
                f"SELECT {_TASK_COLUMNS} FROM task_registry WHERE id = ?",
                (normalized_id,),
            ).fetchone()
        else:
            row = self.connection.execute(
                f"SELECT {_TASK_COLUMNS} FROM task_registry WHERE id = ? AND role_id = ?",
                (normalized_id, role_id),
            ).fetchone()
        return None if row is None else _row_to_task(row)

    def list_for_role(
        self,
        role_id: str,
        *,
        active_only: bool = False,
        limit: int = 20,
    ) -> list[BackgroundTask]:
        """按活动态优先与最近更新时间倒序返回指定角色的后台任务列表。"""
        if limit <= 0:
            return []
        status_clause = "AND status IN ('pending', 'running')" if active_only else ""
        rows = self.connection.execute(
            f"""SELECT {_TASK_COLUMNS}
                FROM task_registry
                WHERE role_id = ? {status_clause}
                ORDER BY
                    CASE WHEN status IN ('pending', 'running') THEN 0 ELSE 1 END ASC,
                    updated_at DESC,
                    created_at DESC,
                    rowid DESC
                LIMIT ?""",
            (role_id, limit),
        ).fetchall()
        return [_row_to_task(row) for row in rows]

    def count_active_for_role(self, role_id: str) -> int:
        """统计指定角色当前处于 pending 或 running 状态的活动后台任务数。"""
        row = self.connection.execute(
            """SELECT COUNT(*) FROM task_registry
               WHERE role_id = ? AND status IN ('pending', 'running')""",
            (role_id,),
        ).fetchone()
        return int(row[0]) if row is not None else 0

    def update_output_tail(
        self,
        task_id: str,
        output_tail: str,
        *,
        output_truncated: bool = False,
        now: str | None = None,
    ) -> BackgroundTask | None:
        """刷新活动任务的有界尾部输出与截断标记，任务已终态或不存在时返回 None。"""
        normalized_id = task_id.strip()
        if not normalized_id:
            return None
        timestamp = now or _now_utc_iso()
        with self.connection:
            row = self.connection.execute(
                f"""UPDATE task_registry
                    SET output_tail = ?,
                        output_truncated = ?,
                        updated_at = ?
                    WHERE id = ? AND status IN ('pending', 'running')
                    RETURNING {_TASK_COLUMNS}""",
                (output_tail, int(output_truncated), timestamp, normalized_id),
            ).fetchone()
        return None if row is None else _row_to_task(row)

    def complete_in_tx(
        self,
        task_id: str,
        status: TaskStatus,
        *,
        output_tail: str | None = None,
        output_truncated: bool | None = None,
        exit_code: int | None = None,
        error_message: str | None = None,
        checkpoint_json: str | None = None,
        metadata_json: str | None = None,
        now: str | None = None,
    ) -> BackgroundTask | None:
        """在调用方事务内将活动任务原子流转为终态；若不存在或已终态则返回 None。"""
        if status not in TERMINAL_TASK_STATUSES:
            raise ValueError(f"任务结束状态无效：{status!r}。")
        if exit_code is not None and isinstance(exit_code, bool):
            raise ValueError("任务退出码不能是布尔值。")
        normalized_id = task_id.strip()
        if not normalized_id:
            return None
        timestamp = now or _now_utc_iso()
        truncated_int = None if output_truncated is None else int(output_truncated)
        row = self.connection.execute(
            f"""UPDATE task_registry
                SET status = ?,
                    ended_at = ?,
                    updated_at = ?,
                    exit_code = ?,
                    error_message = ?,
                    output_tail = COALESCE(?, output_tail),
                    output_truncated = COALESCE(?, output_truncated),
                    checkpoint_json = COALESCE(?, checkpoint_json),
                    metadata_json = COALESCE(?, metadata_json)
                WHERE id = ? AND status IN ('pending', 'running')
                RETURNING {_TASK_COLUMNS}""",
            (
                status,
                timestamp,
                timestamp,
                exit_code,
                error_message,
                output_tail,
                truncated_int,
                checkpoint_json,
                metadata_json,
                normalized_id,
            ),
        ).fetchone()
        return None if row is None else _row_to_task(row)

    def complete(
        self,
        task_id: str,
        status: TaskStatus,
        *,
        output_tail: str | None = None,
        output_truncated: bool | None = None,
        exit_code: int | None = None,
        error_message: str | None = None,
        checkpoint_json: str | None = None,
        metadata_json: str | None = None,
        now: str | None = None,
    ) -> BackgroundTask | None:
        """在独立事务中将活动任务流转为终态并返回更新后的任务记录。"""
        with self.connection:
            return self.complete_in_tx(
                task_id,
                status,
                output_tail=output_tail,
                output_truncated=output_truncated,
                exit_code=exit_code,
                error_message=error_message,
                checkpoint_json=checkpoint_json,
                metadata_json=metadata_json,
                now=now,
            )

    def reconcile_startup_in_tx(
        self,
        *,
        now: str | None = None,
        error_message: str | None = "应用重启导致后台任务中断。",
    ) -> StartupTaskReconciliation:
        """在启动事务内将残留 ephemeral 活动任务标记为 interrupted，并收集可恢复任务标识。"""
        timestamp = now or _now_utc_iso()
        ephemeral_rows = self.connection.execute(
            """SELECT id FROM task_registry
               WHERE status IN ('pending', 'running') AND recovery_policy = 'ephemeral'
               ORDER BY created_at ASC, rowid ASC"""
        ).fetchall()
        interrupted_ids = tuple(str(row["id"]) for row in ephemeral_rows)
        if interrupted_ids:
            self.connection.execute(
                """UPDATE task_registry
                   SET status = 'interrupted',
                       ended_at = ?,
                       updated_at = ?,
                       error_message = COALESCE(error_message, ?)
                   WHERE status IN ('pending', 'running') AND recovery_policy = 'ephemeral'""",
                (timestamp, timestamp, error_message),
            )
        resumable_rows = self.connection.execute(
            """SELECT id FROM task_registry
               WHERE status IN ('pending', 'running') AND recovery_policy = 'resumable'
               ORDER BY created_at ASC, rowid ASC"""
        ).fetchall()
        resumable_ids = tuple(str(row["id"]) for row in resumable_rows)
        return StartupTaskReconciliation(
            interrupted_task_ids=interrupted_ids,
            resumable_task_ids=resumable_ids,
        )
