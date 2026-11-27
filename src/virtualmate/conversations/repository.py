"""持久化每个角色的单一对话与统一只增会话记录流，提供用户历史和完整时间线双视图。"""

import json
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from uuid import uuid4

from pydantic import TypeAdapter

from virtualmate.messages import Message

from .conversation import Conversation
from .entry import ConversationEntry, MessageEntry, ToolResultPrunedEntry

message_adapter = TypeAdapter[Message](Message)


def _deserialize_entry(row: sqlite3.Row) -> ConversationEntry:
    """按记录种类将数据库行反序列化为对应的会话记录项模型。"""
    kind = row["kind"]
    if kind == "message":
        return MessageEntry(
            entry_id=row["entry_id"],
            conversation_id=row["conversation_id"],
            position=row["position"],
            created_at=row["created_at"],
            message=message_adapter.validate_json(row["payload"]),
        )
    if kind == "tool_result_pruned":
        payload = json.loads(row["payload"])
        if not isinstance(payload, dict) or set(payload.keys()) != {
            "target_message_ids"
        }:
            raise ValueError("历史工具结果裁剪记录载荷格式无效。")
        raw_ids = payload["target_message_ids"]
        if not isinstance(raw_ids, list) or not all(
            isinstance(item, str) for item in raw_ids
        ):
            raise ValueError("历史工具结果裁剪记录缺少有效的目标消息标识。")
        return ToolResultPrunedEntry(
            entry_id=row["entry_id"],
            conversation_id=row["conversation_id"],
            position=row["position"],
            created_at=row["created_at"],
            target_message_ids=tuple(raw_ids),
        )
    raise ValueError(f"不支持的会话记录种类：{kind!r}。")


class Conversations:
    """管理角色对话以及对话内按顺序追加的会话记录项。"""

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
        """按记录位置还原角色原始消息历史视图，尚未创建对话时返回空列表。"""
        return [
            MessageEntry(
                entry_id=row["entry_id"],
                conversation_id=row["conversation_id"],
                position=row["position"],
                created_at=row["created_at"],
                message=message_adapter.validate_json(row["payload"]),
            )
            for row in self.connection.execute(
                """SELECT entry_id, conversation_id, position, created_at, payload
                   FROM conversation_entries
                   WHERE conversation_id = (SELECT id FROM conversations WHERE role_id = ?)
                     AND kind = 'message'
                   ORDER BY position""",
                (role_id,),
            )
        ]

    def timeline_for_role(self, role_id: str) -> list[ConversationEntry]:
        """按记录位置返回包含消息与上下文事实的完整时间线，尚未创建对话时返回空列表。"""
        return [
            _deserialize_entry(row)
            for row in self.connection.execute(
                """SELECT entry_id, conversation_id, position, kind, created_at, payload
                   FROM conversation_entries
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
        """按顺序在同一事务写入消息记录项，任一条失败时整批回滚。"""
        entries: list[MessageEntry] = []
        with self.connection:
            for message in messages:
                entry_id = uuid4().hex
                created_at = datetime.now(UTC).isoformat()
                row = self.connection.execute(
                    """INSERT INTO conversation_entries
                       (entry_id, conversation_id, position, kind, created_at, message_id, payload)
                       SELECT ?, ?, COALESCE(MAX(position), 0) + 1, 'message', ?, ?, ?
                       FROM conversation_entries WHERE conversation_id = ?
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

    def append_tool_result_pruned(
        self, conversation_id: str, target_message_ids: Sequence[str]
    ) -> ToolResultPrunedEntry:
        """去重保序并写入一条历史工具结果裁剪事实记录，空输入、单字符串或空白标识将抛出 ValueError。"""
        if isinstance(target_message_ids, (str, bytes)):
            raise ValueError("裁剪目标消息标识集合不能是单个字符串。")
        deduplicated: list[str] = []
        seen: set[str] = set()
        for message_id in target_message_ids:
            if not isinstance(message_id, str) or not message_id.strip():
                raise ValueError("裁剪目标消息标识不能为空。")
            if message_id not in seen:
                seen.add(message_id)
                deduplicated.append(message_id)
        if not deduplicated:
            raise ValueError("裁剪记录至少需要一个目标消息标识。")

        entry_id = uuid4().hex
        created_at = datetime.now(UTC).isoformat()
        payload = json.dumps({"target_message_ids": deduplicated}, ensure_ascii=False)
        with self.connection:
            row = self.connection.execute(
                """INSERT INTO conversation_entries
                   (entry_id, conversation_id, position, kind, created_at, message_id, payload)
                   SELECT ?, ?, COALESCE(MAX(position), 0) + 1, 'tool_result_pruned', ?, NULL, ?
                   FROM conversation_entries WHERE conversation_id = ?
                   RETURNING position""",
                (
                    entry_id,
                    conversation_id,
                    created_at,
                    payload,
                    conversation_id,
                ),
            ).fetchone()
        return ToolResultPrunedEntry(
            entry_id=entry_id,
            conversation_id=conversation_id,
            position=row["position"],
            created_at=created_at,
            target_message_ids=tuple(deduplicated),
        )
