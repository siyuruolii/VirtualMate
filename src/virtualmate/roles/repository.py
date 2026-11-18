import sqlite3
from dataclasses import dataclass
from uuid import uuid4


@dataclass(frozen=True)
class Role:
    id: str
    name: str
    instructions: str


class Roles:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    def create(self, name: str, instructions: str) -> Role:
        name, instructions = name.strip(), instructions.strip()
        if not name or not instructions:
            raise ValueError("请填写角色名称和性格设定。")
        role = Role(uuid4().hex, name, instructions)
        with self.connection:
            self.connection.execute(
                "INSERT INTO roles VALUES (?, ?, ?)",
                (role.id, role.name, role.instructions),
            )
        return role

    def list(self) -> list[Role]:
        return [
            Role(**dict(row))
            for row in self.connection.execute(
                "SELECT id, name, instructions FROM roles ORDER BY rowid"
            )
        ]

    def get(self, role_id: str) -> Role:
        row = self.connection.execute(
            "SELECT * FROM roles WHERE id = ?", (role_id,)
        ).fetchone()
        if row is None:
            raise ValueError("角色不存在。")
        return Role(**dict(row))
