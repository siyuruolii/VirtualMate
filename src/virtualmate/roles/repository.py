import sqlite3
from uuid import uuid4

from .models import Role


class Roles:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    def create(self, name: str, soul: str) -> Role:
        role = Role(id=uuid4().hex, name=name, soul=soul)
        with self.connection:
            self.connection.execute(
                "INSERT INTO roles VALUES (?, ?, ?)",
                (role.id, role.name, role.soul),
            )
        return role

    def list(self) -> list[Role]:
        return [
            Role(**dict(row))
            for row in self.connection.execute(
                "SELECT id, name, soul FROM roles ORDER BY rowid"
            )
        ]

    def get(self, role_id: str) -> Role:
        row = self.connection.execute(
            "SELECT * FROM roles WHERE id = ?", (role_id,)
        ).fetchone()
        if row is None:
            raise ValueError("角色不存在。")
        return Role(**dict(row))
