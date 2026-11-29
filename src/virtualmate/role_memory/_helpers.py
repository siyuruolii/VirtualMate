"""提供角色记忆持久化内部共享的标识规范化、FTS 文本构建、行映射与写入计数辅助函数。"""

from __future__ import annotations

import json
import secrets
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Final

from virtualmate.storage import tokenize_for_fts

from .memory import RoleMemory

MEMORY_SELECT_COLUMNS: Final[str] = (
    "id, role_id, category, text, keywords, status, pinned, "
    "superseded_by, source_entry_id, expires_at, created_at, updated_at, last_recalled_at"
)


def normalize_id(memory_id: str) -> str:
    """规范化记忆标识并去掉可选前导井号。"""
    stripped = memory_id.strip()
    return stripped[1:] if stripped.startswith("#") else stripped


def today_local_date() -> str:
    """返回本机当前本地日期（YYYY-MM-DD）。"""
    return datetime.now().date().isoformat()


def now_utc_iso() -> str:
    """返回当前 UTC ISO 时间戳字符串。"""
    return datetime.now(UTC).isoformat()


def build_search_text(text: str, keywords: Sequence[str]) -> str:
    """将记忆正文与关键词列表拼接后转换为 CJK 友好 FTS5 索引文本。"""
    return tokenize_for_fts(" ".join((text, *keywords)))


def row_to_memory(row: sqlite3.Row) -> RoleMemory:
    """将数据库记录行反序列化为不可变 RoleMemory 模型。"""
    raw_keywords = json.loads(row["keywords"])
    return RoleMemory(
        id=row["id"],
        role_id=row["role_id"],
        category=row["category"],
        text=row["text"],
        keywords=tuple(raw_keywords),
        status=row["status"],
        pinned=bool(row["pinned"]),
        superseded_by=row["superseded_by"],
        source_entry_id=row["source_entry_id"],
        expires_at=row["expires_at"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        last_recalled_at=row["last_recalled_at"],
    )


def generate_memory_id(connection: sqlite3.Connection) -> str:
    """生成紧凑短标识 m_<8hex>，极小概率冲突时自动重试。"""
    for _ in range(16):
        candidate = f"m_{secrets.token_hex(4)}"
        exists = connection.execute(
            "SELECT 1 FROM role_memories WHERE id = ?", (candidate,)
        ).fetchone()
        if exists is None:
            return candidate
    raise RuntimeError("无法生成唯一记忆标识。")


def bump_memory_writes(
    connection: sqlite3.Connection, role_id: str, delta: int = 1
) -> None:
    """在当前事务内累加自上次整理以来的新增写入计数。"""
    connection.execute(
        """INSERT INTO role_memory_maintenance
           (role_id, last_consolidated_at, writes_since_consolidation)
           VALUES (?, NULL, ?)
           ON CONFLICT(role_id) DO UPDATE SET
               writes_since_consolidation =
                   writes_since_consolidation + excluded.writes_since_consolidation""",
        (role_id, delta),
    )
