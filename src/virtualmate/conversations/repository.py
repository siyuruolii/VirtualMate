"""持久化每个角色的单一对话和有序会话记录项，负责消息的 JSON 映射。"""

import sqlite3
from datetime import UTC, datetime
from uuid import uuid4

from pydantic import TypeAdapter

from virtualmate.messages import Message

from .conversation import Conversation
from .entry import MessageEntry

message_adapter = TypeAdapter[Message](Message)


class Conversations:
    def __init__(self, connection: sqlite3.Connection) -> None:
        """使用调用方管理的 SQLite 连接访问对话和会话记录项。"""
        self.connection = connection

    def for_role(self, role_id: str) -> Conversation:
        """按角色复用或首次创建对话，使用数据库唯一约束维持角色与对话的对应关系。"""
        with self.connection:
            self.connection.execute(
                """INSERT INTO conversations (id, role_id, created_at)
                   VALUES (?, ?, ?) ON CONFLICT(role_id) DO NOTHING""",
                (uuid4().hex, role_id, datetime.now(UTC).isoformat()),
            )
            row = self.connection.execute(
                "SELECT * FROM conversations WHERE role_id = ?", (role_id,)
            ).fetchone()
        return Conversation(**dict(row))

    def entries_for_role(self, role_id: str) -> list[MessageEntry]:
        """按记录位置还原角色历史，尚未创建对话时返回空列表。"""
        return [
            MessageEntry(
                entry_id=row["entry_id"],
                conversation_id=row["conversation_id"],
                position=row["position"],
                created_at=row["created_at"],
                message=message_adapter.validate_json(row["message"]),
            )
            for row in self.connection.execute(
                """SELECT * FROM message_entries
                   WHERE conversation_id = (SELECT id FROM conversations WHERE role_id = ?)
                   ORDER BY position""",
                (role_id,),
            )
        ]

    def append(self, conversation_id: str, message: Message) -> MessageEntry:
        """单独提交一条消息并返回它在对话中的记录项。"""
        return self.append_batch(conversation_id, (message,))[0]

    def append_batch(
        self, conversation_id: str, messages: tuple[Message, ...]
    ) -> list[MessageEntry]:
        """按顺序在同一事务写入消息，任一条失败时整批回滚。"""
        entries = []
        with self.connection:
            for message in messages:
                entry_id = uuid4().hex
                created_at = datetime.now(UTC).isoformat()
                row = self.connection.execute(
                    """INSERT INTO message_entries
                       (entry_id, conversation_id, position, created_at, message_id, message)
                       SELECT ?, ?, COALESCE(MAX(position), 0) + 1, ?, ?, ?
                       FROM message_entries WHERE conversation_id = ?
                       RETURNING position""",
                    (
                        entry_id,
                        conversation_id,
                        created_at,
                        message.message_id,
                        message.model_dump_json(),
                        conversation_id,
                    ),
                ).fetchone()
                entries.append(
                    MessageEntry(
                        entry_id=entry_id,
                        conversation_id=conversation_id,
                        position=row["position"],
                        created_at=created_at,
                        message=message,
                    )
                )
        return entries
