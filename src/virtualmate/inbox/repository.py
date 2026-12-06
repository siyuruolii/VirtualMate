"""持久化按角色隔离的事件收件箱，提供幂等入队、FIFO 待投递查询、原子认领与启动过期清理。"""

import sqlite3
from datetime import UTC, datetime
from uuid import uuid4

from .event import (
    EventTrust,
    InboxEvent,
    InboxSource,
    StartupInboxReconciliation,
)

_INBOX_COLUMNS = (
    "seq, id, role_id, source, kind, trust, dedupe_key, task_id, "
    "deliver_on_restart, status, payload_json, created_at, "
    "consumed_at, consumed_run_id, consumed_entry_id"
)


def _now_utc_iso() -> str:
    """返回当前 UTC ISO 时间戳字符串。"""
    return datetime.now(UTC).isoformat()


def _row_to_event(row: sqlite3.Row) -> InboxEvent:
    """将 SQLite 收件箱记录行反序列化为不可变 InboxEvent 领域模型。"""
    return InboxEvent(
        seq=row["seq"],
        id=row["id"],
        role_id=row["role_id"],
        source=row["source"],
        kind=row["kind"],
        trust=row["trust"],
        dedupe_key=row["dedupe_key"],
        task_id=row["task_id"],
        deliver_on_restart=bool(row["deliver_on_restart"]),
        status=row["status"],
        payload_json=row["payload_json"],
        created_at=row["created_at"],
        consumed_at=row["consumed_at"],
        consumed_run_id=row["consumed_run_id"],
        consumed_entry_id=row["consumed_entry_id"],
    )


class EventInbox:
    """封装 inbox 表在 SQLite 连接上的事件入队、认领与启动清理操作。"""

    def __init__(self, connection: sqlite3.Connection) -> None:
        """使用调用方管理的 SQLite 连接访问事件收件箱。"""
        self.connection = connection

    def enqueue_in_tx(
        self,
        role_id: str,
        *,
        source: InboxSource,
        kind: str,
        trust: EventTrust,
        payload_json: str = "{}",
        dedupe_key: str | None = None,
        task_id: str | None = None,
        deliver_on_restart: bool = False,
        event_id: str | None = None,
        now: str | None = None,
    ) -> InboxEvent | None:
        """在调用方事务内幂等写入一条 pending 事件；命中 (role_id, dedupe_key) 去重约束时返回 None。"""
        timestamp = now or _now_utc_iso()
        resolved_id = event_id if event_id is not None else f"evt_{uuid4().hex[:12]}"
        candidate = InboxEvent(
            seq=1,
            id=resolved_id,
            role_id=role_id,
            source=source,
            kind=kind,
            trust=trust,
            dedupe_key=dedupe_key,
            task_id=task_id,
            deliver_on_restart=deliver_on_restart,
            status="pending",
            payload_json=payload_json,
            created_at=timestamp,
        )
        row = self.connection.execute(
            f"""INSERT INTO inbox (
                    id, role_id, source, kind, trust, dedupe_key, task_id,
                    deliver_on_restart, status, payload_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                ON CONFLICT(role_id, dedupe_key) DO NOTHING
                RETURNING {_INBOX_COLUMNS}""",
            (
                candidate.id,
                candidate.role_id,
                candidate.source,
                candidate.kind,
                candidate.trust,
                candidate.dedupe_key,
                candidate.task_id,
                int(candidate.deliver_on_restart),
                candidate.payload_json,
                candidate.created_at,
            ),
        ).fetchone()
        return None if row is None else _row_to_event(row)

    def enqueue(
        self,
        role_id: str,
        *,
        source: InboxSource,
        kind: str,
        trust: EventTrust,
        payload_json: str = "{}",
        dedupe_key: str | None = None,
        task_id: str | None = None,
        deliver_on_restart: bool = False,
        event_id: str | None = None,
        now: str | None = None,
    ) -> InboxEvent | None:
        """在独立事务中幂等写入一条 pending 事件；命中去重约束时返回 None。"""
        with self.connection:
            return self.enqueue_in_tx(
                role_id,
                source=source,
                kind=kind,
                trust=trust,
                payload_json=payload_json,
                dedupe_key=dedupe_key,
                task_id=task_id,
                deliver_on_restart=deliver_on_restart,
                event_id=event_id,
                now=now,
            )

    def has_pending(self, role_id: str) -> bool:
        """判断指定角色是否存在尚未消费的 pending 收件箱事件。"""
        row = self.connection.execute(
            "SELECT 1 FROM inbox WHERE role_id = ? AND status = 'pending' LIMIT 1",
            (role_id,),
        ).fetchone()
        return row is not None

    def list_pending(
        self, role_id: str, *, limit: int | None = None
    ) -> list[InboxEvent]:
        """按 seq 递增的 FIFO 顺序返回指定角色当前所有 pending 事件。"""
        if limit is not None and limit <= 0:
            return []
        if limit is None:
            rows = self.connection.execute(
                f"""SELECT {_INBOX_COLUMNS}
                    FROM inbox
                    WHERE role_id = ? AND status = 'pending'
                    ORDER BY seq ASC""",
                (role_id,),
            ).fetchall()
        else:
            rows = self.connection.execute(
                f"""SELECT {_INBOX_COLUMNS}
                    FROM inbox
                    WHERE role_id = ? AND status = 'pending'
                    ORDER BY seq ASC
                    LIMIT ?""",
                (role_id, limit),
            ).fetchall()
        return [_row_to_event(row) for row in rows]

    def claim_pending_in_tx(
        self,
        role_id: str,
        *,
        consumed_run_id: str | None = None,
        consumed_entry_id: str | None = None,
        now: str | None = None,
    ) -> list[InboxEvent]:
        """在调用方事务内原子认领指定角色的全部 pending 事件，并按 seq 递增返回。"""
        if consumed_run_id is not None and not consumed_run_id.strip():
            raise ValueError("consumed_run_id 不能为空白字符串。")
        if consumed_entry_id is not None and not consumed_entry_id.strip():
            raise ValueError("consumed_entry_id 不能为空白字符串。")
        timestamp = now or _now_utc_iso()
        rows = self.connection.execute(
            f"""UPDATE inbox
                SET status = 'consumed',
                    consumed_at = ?,
                    consumed_run_id = ?,
                    consumed_entry_id = ?
                WHERE role_id = ? AND status = 'pending'
                RETURNING {_INBOX_COLUMNS}""",
            (timestamp, consumed_run_id, consumed_entry_id, role_id),
        ).fetchall()
        events = [_row_to_event(row) for row in rows]
        events.sort(key=lambda item: item.seq)
        return events

    def expire_non_restartable_in_tx(self) -> StartupInboxReconciliation:
        """在启动事务内将不支持跨重启投递的 pending 事件静默标记为 expired。"""
        rows = self.connection.execute(
            """UPDATE inbox
               SET status = 'expired'
               WHERE status = 'pending' AND deliver_on_restart = 0
               RETURNING seq, id"""
        ).fetchall()
        sorted_rows = sorted(rows, key=lambda row: int(row["seq"]))
        expired_ids = tuple(str(row["id"]) for row in sorted_rows)
        retained_row = self.connection.execute(
            "SELECT COUNT(*) FROM inbox WHERE status = 'pending'"
        ).fetchone()
        retained_count = int(retained_row[0]) if retained_row is not None else 0
        return StartupInboxReconciliation(
            expired_event_ids=expired_ids,
            retained_pending_count=retained_count,
        )
