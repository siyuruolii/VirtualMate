import sqlite3
from dataclasses import dataclass
from uuid import uuid4


@dataclass(frozen=True)
class RoleMemory:
    id: str
    role_id: str
    text: str


class RoleMemories:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    def add(self, role_id: str, text: str) -> RoleMemory:
        text = text.strip()
        if not text:
            raise ValueError("请填写记忆内容。")
        memory = RoleMemory(uuid4().hex, role_id, text)
        with self.connection:
            self.connection.execute(
                "INSERT INTO role_memories (id, role_id, text) VALUES (?, ?, ?)",
                (memory.id, memory.role_id, memory.text),
            )
        return memory

    def list_for_role(self, role_id: str) -> list[RoleMemory]:
        return [
            RoleMemory(**dict(row))
            for row in self.connection.execute(
                "SELECT id, role_id, text FROM role_memories WHERE role_id = ? ORDER BY position",
                (role_id,),
            )
        ]
