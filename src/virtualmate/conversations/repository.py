from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import uuid4


@dataclass(frozen=True)
class Conversation:
    id: str
    role_id: str
    created_at: str
    title: str


@dataclass(frozen=True)
class StoredMessage:
    id: str
    role: str
    text: str


class Conversations:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    def create(self, role_id: str) -> Conversation:
        conversation = Conversation(
            uuid4().hex, role_id, datetime.now(UTC).isoformat(), "新对话"
        )
        with self.connection:
            self.connection.execute(
                "INSERT INTO conversations VALUES (?, ?, ?, ?)",
                (conversation.id, role_id, conversation.created_at, conversation.title),
            )
        return conversation

    def list_for_role(self, role_id: str) -> list[Conversation]:
        return [
            Conversation(**dict(row))
            for row in self.connection.execute(
                "SELECT * FROM conversations WHERE role_id = ? ORDER BY created_at DESC",
                (role_id,),
            )
        ]

    def get(self, conversation_id: str) -> Conversation:
        row = self.connection.execute(
            "SELECT * FROM conversations WHERE id = ?", (conversation_id,)
        ).fetchone()
        if row is None:
            raise ValueError("对话不存在。")
        return Conversation(**dict(row))

    def messages(self, conversation_id: str) -> list[StoredMessage]:
        self.get(conversation_id)
        return [
            StoredMessage(**dict(row))
            for row in self.connection.execute(
                "SELECT id, role, text FROM messages WHERE conversation_id = ? ORDER BY position",
                (conversation_id,),
            )
        ]

    def save_turn(
        self, conversation_id: str, user: StoredMessage, assistant: StoredMessage
    ) -> None:
        with self.connection:
            self.connection.executemany(
                "INSERT INTO messages (id, conversation_id, role, text) VALUES (?, ?, ?, ?)",
                [
                    (message.id, conversation_id, message.role, message.text)
                    for message in (user, assistant)
                ],
            )
            self.connection.execute(
                "UPDATE conversations SET title = ? WHERE id = ? AND title = '新对话'",
                (user.text[:24], conversation_id),
            )
