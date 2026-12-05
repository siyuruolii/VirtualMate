"""持久化角色身份、角色卡设定、头像文件名与可选工作区目录，并在数据库记录和角色模型之间转换。"""

import sqlite3
from datetime import UTC, datetime
from typing import cast
from uuid import uuid4

from .role import Role

_KEEP_AVATAR = object()
_KEEP_WORKSPACE_DIR = object()
_ROLE_COLUMNS = (
    "id, name, soul, summary, relationship, example_dialogue, "
    "avatar, workspace_dir, created_at, updated_at"
)


def _row_to_role(row: sqlite3.Row) -> Role:
    """将数据库角色记录转换为 Role 领域模型，读取时跳过工作区目录存在性校验。"""
    return Role.model_validate(
        {
            "id": row["id"],
            "name": row["name"],
            "soul": row["soul"],
            "summary": row["summary"],
            "relationship": row["relationship"],
            "example_dialogue": row["example_dialogue"],
            "avatar": row["avatar"],
            "workspace_dir": row["workspace_dir"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        },
        context={"check_dir_exists": False},
    )


class Roles:
    """封装角色表在 SQLite 连接上的增删改查操作。"""

    def __init__(self, connection: sqlite3.Connection) -> None:
        """使用调用方管理的 SQLite 连接访问角色记录。"""
        self.connection = connection

    def create(
        self,
        name: str,
        soul: str,
        *,
        summary: str | None = None,
        relationship: str | None = None,
        example_dialogue: str | None = None,
        avatar: str | None = None,
        workspace_dir: str | None = None,
    ) -> Role:
        """校验角色字段，为新角色分配稳定标识与 UTC 时间戳并写入数据库。"""
        now = datetime.now(UTC).isoformat()
        role = Role(
            id=uuid4().hex,
            name=name,
            soul=soul,
            summary=summary,
            relationship=relationship,
            example_dialogue=example_dialogue,
            avatar=avatar,
            workspace_dir=workspace_dir,
            created_at=now,
            updated_at=now,
        )
        with self.connection:
            self.connection.execute(
                f"INSERT INTO roles ({_ROLE_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    role.id,
                    role.name,
                    role.soul,
                    role.summary,
                    role.relationship,
                    role.example_dialogue,
                    role.avatar,
                    role.workspace_dir,
                    role.created_at,
                    role.updated_at,
                ),
            )
        return role

    def list(self) -> list[Role]:
        """按入库顺序（rowid）返回角色列表。"""
        return [
            _row_to_role(row)
            for row in self.connection.execute(
                f"SELECT {_ROLE_COLUMNS} FROM roles ORDER BY rowid"
            )
        ]

    def get(self, role_id: str) -> Role:
        """按稳定标识查询角色，记录不存在时抛出业务错误。"""
        row = self.connection.execute(
            f"SELECT {_ROLE_COLUMNS} FROM roles WHERE id = ?", (role_id,)
        ).fetchone()
        if row is None:
            raise ValueError("角色不存在。")
        return _row_to_role(row)

    def update(
        self,
        role_id: str,
        *,
        name: str,
        soul: str,
        summary: str | None = None,
        relationship: str | None = None,
        example_dialogue: str | None = None,
        avatar: str | None | object = _KEEP_AVATAR,
        workspace_dir: str | None | object = _KEEP_WORKSPACE_DIR,
    ) -> Role:
        """更新指定角色的可编辑字段，保留 id、created_at 与 rowid；默认保留既有头像与工作区。"""
        existing = self.get(role_id)
        next_avatar = existing.avatar if avatar is _KEEP_AVATAR else avatar
        next_workspace_dir = (
            existing.workspace_dir
            if workspace_dir is _KEEP_WORKSPACE_DIR
            else workspace_dir
        )
        updated = Role.model_validate(
            {
                "id": existing.id,
                "name": name,
                "soul": soul,
                "summary": summary,
                "relationship": relationship,
                "example_dialogue": example_dialogue,
                "avatar": cast("str | None", next_avatar),
                "workspace_dir": cast("str | None", next_workspace_dir),
                "created_at": existing.created_at,
                "updated_at": datetime.now(UTC).isoformat(),
            },
            context={"check_dir_exists": workspace_dir is not _KEEP_WORKSPACE_DIR},
        )
        with self.connection:
            changed = self.connection.execute(
                """UPDATE roles
                   SET name = ?,
                       soul = ?,
                       summary = ?,
                       relationship = ?,
                       example_dialogue = ?,
                       avatar = ?,
                       workspace_dir = ?,
                       updated_at = ?
                   WHERE id = ?""",
                (
                    updated.name,
                    updated.soul,
                    updated.summary,
                    updated.relationship,
                    updated.example_dialogue,
                    updated.avatar,
                    updated.workspace_dir,
                    updated.updated_at,
                    role_id,
                ),
            )
            if changed.rowcount != 1:
                raise ValueError("角色不存在。")
        return updated

    def delete(self, role_id: str) -> str | None:
        """单事务级联删除角色并返回其原有头像文件名，不存在时抛出业务错误。"""
        with self.connection:
            row = self.connection.execute(
                "DELETE FROM roles WHERE id = ? RETURNING avatar",
                (role_id,),
            ).fetchone()
        if row is None:
            raise ValueError("角色不存在。")
        return None if row["avatar"] is None else str(row["avatar"])

    def list_avatar_filenames(self) -> set[str]:
        """返回当前数据库已引用的全部非空头像文件名集合。"""
        return {
            str(row["avatar"])
            for row in self.connection.execute(
                "SELECT avatar FROM roles WHERE avatar IS NOT NULL"
            )
        }
