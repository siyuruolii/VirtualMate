import sqlite3
from datetime import UTC, datetime
from uuid import uuid4

from pydantic import TypeAdapter

from virtualmate.messages import Message

from .models import Conversation, MessageEntry

message_adapter = TypeAdapter[Message](Message)


class Conversations:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    def for_role(self, role_id: str) -> Conversation:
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
        entry_id = uuid4().hex
        created_at = datetime.now(UTC).isoformat()
        with self.connection:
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
        return MessageEntry(
            entry_id=entry_id,
            conversation_id=conversation_id,
            position=row["position"],
            created_at=created_at,
            message=message,
        )
