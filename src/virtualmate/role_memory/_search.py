"""提供角色记忆 CJK FTS5 关键词检索、溢出召回与命中时间戳刷新逻辑。"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence

from virtualmate.storage import build_fts_query

from ._helpers import normalize_id, now_utc_iso, row_to_memory
from .memory import MemoryCategory, RoleMemory


def query_fts(
    connection: sqlite3.Connection,
    sql_template: str,
    strict_q: str,
    relaxed_q: str | None,
    params_before_match: tuple[object, ...],
    limit: int,
) -> list[sqlite3.Row]:
    """执行 FTS5 精确匹配，零命中且存在降级表达式时回退 relaxed_q。"""
    rows = connection.execute(
        sql_template, (*params_before_match, strict_q, limit)
    ).fetchall()
    if not rows and relaxed_q is not None:
        rows = connection.execute(
            sql_template, (*params_before_match, relaxed_q, limit)
        ).fetchall()
    return rows


def touch_recalled(
    connection: sqlite3.Connection, memory_ids: Sequence[str], timestamp: str
) -> None:
    """仅刷新活跃命中记忆的 last_recalled_at，不改动 updated_at 以保缓存稳定。"""
    if not memory_ids:
        return
    placeholders = ", ".join("?" for _ in memory_ids)
    with connection:
        connection.execute(
            f"""UPDATE role_memories
                SET last_recalled_at = ?
                WHERE status = 'active' AND id IN ({placeholders})""",
            (timestamp, *memory_ids),
        )


def search_for_role(
    connection: sqlite3.Connection,
    role_id: str,
    query: str | None = None,
    *,
    category: MemoryCategory | None = None,
    include_archived: bool = False,
    limit: int = 5,
    now: str | None = None,
) -> list[RoleMemory]:
    """按 CJK FTS5 关键词检索或空 query 分类浏览记忆，并刷新活跃命中项 last_recalled_at。"""
    if limit <= 0:
        return []
    conditions = ["m.role_id = ?"]
    params: list[object] = [role_id]
    if not include_archived:
        conditions.append("m.status = 'active'")
    if category is not None:
        conditions.append("m.category = ?")
        params.append(category)
    where_sql = " AND ".join(conditions)

    if query is None or not query.strip():
        rows = connection.execute(
            f"""SELECT m.id, m.role_id, m.category, m.text, m.keywords, m.status, m.pinned,
                       m.superseded_by, m.source_entry_id, m.expires_at,
                       m.created_at, m.updated_at, m.last_recalled_at
                FROM role_memories AS m
                WHERE {where_sql}
                ORDER BY CASE m.status WHEN 'active' THEN 0 ELSE 1 END,
                         m.pinned DESC, m.updated_at DESC, m.position ASC
                LIMIT ?""",
            (*params, limit),
        ).fetchall()
    else:
        strict_q, relaxed_q = build_fts_query(query, mode="search")
        if strict_q is None:
            return []
        sql = f"""
            SELECT m.id, m.role_id, m.category, m.text, m.keywords, m.status, m.pinned,
                   m.superseded_by, m.source_entry_id, m.expires_at,
                   m.created_at, m.updated_at, m.last_recalled_at
            FROM role_memories AS m
            JOIN role_memories_fts ON role_memories_fts.rowid = m.position
            WHERE {where_sql} AND role_memories_fts MATCH ?
            ORDER BY bm25(role_memories_fts), m.pinned DESC, m.updated_at DESC, m.position ASC
            LIMIT ?
        """
        rows = query_fts(connection, sql, strict_q, relaxed_q, tuple(params), limit)

    results = [row_to_memory(row) for row in rows]
    timestamp = now or now_utc_iso()
    active_ids = [memory.id for memory in results if memory.status == "active"]
    touch_recalled(connection, active_ids, timestamp)
    if not active_ids:
        return results
    return [
        memory.model_copy(update={"last_recalled_at": timestamp})
        if memory.status == "active"
        else memory
        for memory in results
    ]


def recall_overflow(
    connection: sqlite3.Connection,
    role_id: str,
    query: str,
    *,
    exclude_ids: Sequence[str] = (),
    limit: int = 5,
    now: str | None = None,
) -> list[RoleMemory]:
    """在排除常驻核心记忆后用自然语言输入检索相关溢出记忆，仅刷新 last_recalled_at。"""
    if limit <= 0 or not query.strip():
        return []
    recall_q, _ = build_fts_query(query, mode="recall")
    if recall_q is None:
        return []

    excluded = [normalize_id(item) for item in exclude_ids if item.strip()]
    conditions = [
        "m.role_id = ?",
        "m.status = 'active'",
        "role_memories_fts MATCH ?",
    ]
    params: list[object] = [role_id, recall_q]
    if excluded:
        placeholders = ", ".join("?" for _ in excluded)
        conditions.append(f"m.id NOT IN ({placeholders})")
        params.extend(excluded)
    where_sql = " AND ".join(conditions)
    params.append(limit)

    rows = connection.execute(
        f"""SELECT m.id, m.role_id, m.category, m.text, m.keywords, m.status, m.pinned,
                   m.superseded_by, m.source_entry_id, m.expires_at,
                   m.created_at, m.updated_at, m.last_recalled_at
            FROM role_memories AS m
            JOIN role_memories_fts ON role_memories_fts.rowid = m.position
            WHERE {where_sql}
            ORDER BY bm25(role_memories_fts), m.pinned DESC, m.updated_at DESC, m.position ASC
            LIMIT ?""",
        tuple(params),
    ).fetchall()

    results = [row_to_memory(row) for row in rows]
    timestamp = now or now_utc_iso()
    touch_recalled(connection, [memory.id for memory in results], timestamp)
    return [
        memory.model_copy(update={"last_recalled_at": timestamp}) for memory in results
    ]
