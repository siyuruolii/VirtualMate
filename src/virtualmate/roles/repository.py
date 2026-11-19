"""持久化角色身份、名称与角色灵魂，并在数据库记录和角色模型之间转换。"""

import sqlite3
from uuid import uuid4

from .role import Role


class Roles:
    def __init__(self, connection: sqlite3.Connection) -> None:
        """使用调用方管理的 SQLite 连接访问角色记录。"""
        self.connection = connection

    def create(self, name: str, soul: str) -> Role:
        """校验名称和角色灵魂，为新角色分配标识并写入数据库。"""
        role = Role(id=uuid4().hex, name=name, soul=soul)
        with self.connection:
            self.connection.execute(
                "INSERT INTO roles VALUES (?, ?, ?)",
                (role.id, role.name, role.soul),
            )
        return role

    def list(self) -> list[Role]:
        """按入库顺序返回角色列表。"""
        return [
            Role(**dict(row))
            for row in self.connection.execute(
                "SELECT id, name, soul FROM roles ORDER BY rowid"
            )
        ]

    def get(self, role_id: str) -> Role:
        """按稳定标识查询角色，记录不存在时抛出业务错误。"""
        row = self.connection.execute(
            "SELECT * FROM roles WHERE id = ?", (role_id,)
        ).fetchone()
        if row is None:
            raise ValueError("角色不存在。")
        return Role(**dict(row))
