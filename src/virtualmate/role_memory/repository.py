"""持久化手动管理的角色记忆，按角色限定读写范围。"""

import sqlite3
from uuid import uuid4

from .memory import RoleMemory


class RoleMemories:
    def __init__(self, connection: sqlite3.Connection) -> None:
        """使用调用方管理的 SQLite 连接访问角色记忆。"""
        self.connection = connection

    def add(self, role_id: str, text: str) -> RoleMemory:
        """校验文本并为指定角色保存一条带新标识的记忆。"""
        memory = RoleMemory(id=uuid4().hex, role_id=role_id, text=text)
        with self.connection:
            self.connection.execute(
                "INSERT INTO role_memories (id, role_id, text) VALUES (?, ?, ?)",
                (memory.id, memory.role_id, memory.text),
            )
        return memory

    def list_for_role(self, role_id: str) -> list[RoleMemory]:
        """按创建顺序返回指定角色的记忆。"""
        return [
            RoleMemory(**dict(row))
            for row in self.connection.execute(
                "SELECT id, role_id, text FROM role_memories WHERE role_id = ? ORDER BY position",
                (role_id,),
            )
        ]

    def update(self, role_id: str, memory_id: str, text: str) -> RoleMemory:
        """只更新指定角色拥有的记忆文本，保留标识和顺序。"""
        memory = RoleMemory(id=memory_id, role_id=role_id, text=text)
        with self.connection:
            changed = self.connection.execute(
                "UPDATE role_memories SET text = ? WHERE id = ? AND role_id = ?",
                (memory.text, memory_id, role_id),
            )
            if changed.rowcount != 1:
                raise ValueError("该角色的记忆不存在。")
        return memory

    def delete(self, role_id: str, memory_id: str) -> None:
        """删除指定角色拥有的记忆，找不到匹配记录时抛出业务错误。"""
        with self.connection:
            changed = self.connection.execute(
                "DELETE FROM role_memories WHERE id = ? AND role_id = ?",
                (memory_id, role_id),
            )
            if changed.rowcount != 1:
                raise ValueError("该角色的记忆不存在。")
