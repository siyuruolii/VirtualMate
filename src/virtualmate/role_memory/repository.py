"""持久化统一治理的角色记忆，提供受控读写、去重合并、note 过期、CJK FTS5 检索与单事务整理。"""

import json
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Final, Literal

from virtualmate.storage import build_fts_query

from ._helpers import (
    MEMORY_SELECT_COLUMNS,
    build_search_text,
    bump_memory_writes,
    generate_memory_id,
    normalize_id,
    now_utc_iso,
    row_to_memory,
    today_local_date,
)
from ._search import query_fts, recall_overflow, search_for_role
from ._writes import apply_consolidation_plan, save_governed
from .governance import (
    check_admission_redlines,
    is_note_expired,
    normalize_keywords,
    resolve_note_expires_at,
)
from .memory import (
    ConsolidationPlan,
    MemoryCategory,
    MemoryConsolidationResult,
    MemoryMaintenanceState,
    MemoryMutationResult,
    MemoryStatus,
    RoleMemory,
)

_UNSET: Final[object] = object()
_RECOMMEND_ACTIVE_THRESHOLD: Final[int] = 20
_RECOMMEND_WRITES_THRESHOLD: Final[int] = 10


class RoleMemories:
    """按角色隔离读写、治理、检索并单事务整理角色记忆。"""

    def __init__(self, connection: sqlite3.Connection) -> None:
        """使用调用方管理的 SQLite 连接访问角色记忆。"""
        self.connection = connection

    def maintenance_state(self, role_id: str) -> MemoryMaintenanceState:
        """查询指定角色的最近整理时间、写入累积量及是否建议触发整理。"""
        maint_row = self.connection.execute(
            """SELECT last_consolidated_at, writes_since_consolidation
               FROM role_memory_maintenance WHERE role_id = ?""",
            (role_id,),
        ).fetchone()
        active_row = self.connection.execute(
            "SELECT COUNT(*) FROM role_memories WHERE role_id = ? AND status = 'active'",
            (role_id,),
        ).fetchone()
        active_count = int(active_row[0]) if active_row is not None else 0
        last_consolidated_at = (
            maint_row["last_consolidated_at"] if maint_row is not None else None
        )
        writes_since = (
            int(maint_row["writes_since_consolidation"]) if maint_row is not None else 0
        )
        should_recommend = (
            active_count > _RECOMMEND_ACTIVE_THRESHOLD
            or writes_since >= _RECOMMEND_WRITES_THRESHOLD
        )
        return MemoryMaintenanceState(
            last_consolidated_at=last_consolidated_at,
            writes_since_consolidation=writes_since,
            active_count=active_count,
            should_recommend_consolidation=should_recommend,
        )

    def add(
        self,
        role_id: str,
        text: str,
        *,
        category: MemoryCategory = "preference",
        keywords: Sequence[str] = (),
        pinned: bool = False,
        expires_at: str | None = None,
        ttl_days: int | None = None,
        source_entry_id: str | None = None,
        today_local: str | None = None,
        now: str | None = None,
    ) -> RoleMemory:
        """校验准入红线、关键词与时效参数，为指定角色新增一条活跃记忆。"""
        redline = check_admission_redlines(text)
        if redline is not None:
            raise ValueError(redline)
        normalized_kw = normalize_keywords(keywords)
        resolved_expires = resolve_note_expires_at(
            category=category,
            expires_at=expires_at,
            ttl_days=ttl_days,
            today_local=today_local or today_local_date(),
        )
        timestamp = now or now_utc_iso()
        with self.connection:
            memory = RoleMemory(
                id=generate_memory_id(self.connection),
                role_id=role_id,
                category=category,
                text=text,
                keywords=normalized_kw,
                status="active",
                pinned=pinned,
                superseded_by=None,
                source_entry_id=source_entry_id,
                expires_at=resolved_expires,
                created_at=timestamp,
                updated_at=timestamp,
                last_recalled_at=None,
            )
            self.connection.execute(
                """INSERT INTO role_memories (
                       id, role_id, category, text, keywords, status, pinned,
                       superseded_by, source_entry_id, expires_at,
                       created_at, updated_at, last_recalled_at, search_text
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, NULL, ?)""",
                (
                    memory.id,
                    memory.role_id,
                    memory.category,
                    memory.text,
                    json.dumps(list(memory.keywords), ensure_ascii=False),
                    memory.status,
                    int(memory.pinned),
                    memory.source_entry_id,
                    memory.expires_at,
                    memory.created_at,
                    memory.updated_at,
                    build_search_text(memory.text, memory.keywords),
                ),
            )
            bump_memory_writes(self.connection, role_id, 1)
        return memory

    def list_for_role(
        self,
        role_id: str,
        *,
        status: MemoryStatus | Literal["all"] = "active",
        category: MemoryCategory | None = None,
        query: str | None = None,
    ) -> list[RoleMemory]:
        """按状态、分类与可选关键词查询返回指定角色的记忆列表。"""
        conditions = ["m.role_id = ?"]
        params: list[object] = [role_id]
        if status != "all":
            conditions.append("m.status = ?")
            params.append(status)
        if category is not None:
            conditions.append("m.category = ?")
            params.append(category)

        where_sql = " AND ".join(conditions)
        if query is not None and query.strip():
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
            rows = query_fts(
                self.connection, sql, strict_q, relaxed_q, tuple(params), 500
            )
            return [row_to_memory(row) for row in rows]

        rows = self.connection.execute(
            f"""SELECT m.id, m.role_id, m.category, m.text, m.keywords, m.status, m.pinned,
                       m.superseded_by, m.source_entry_id, m.expires_at,
                       m.created_at, m.updated_at, m.last_recalled_at
                FROM role_memories AS m
                WHERE {where_sql}
                ORDER BY m.pinned DESC, m.updated_at DESC, m.position ASC""",
            tuple(params),
        ).fetchall()
        return [row_to_memory(row) for row in rows]

    def get_for_role(self, role_id: str, memory_id: str) -> RoleMemory | None:
        """按角色与记忆标识精确查询单条记忆（含已归档），不存在或不属于该角色时返回 None。"""
        normalized_id = normalize_id(memory_id)
        row = self.connection.execute(
            f"SELECT {MEMORY_SELECT_COLUMNS} FROM role_memories WHERE id = ? AND role_id = ?",
            (normalized_id, role_id),
        ).fetchone()
        return row_to_memory(row) if row is not None else None

    def update(
        self,
        role_id: str,
        memory_id: str,
        text: str,
        *,
        category: MemoryCategory | None = None,
        keywords: Sequence[str] | None = None,
        pinned: bool | None = None,
        expires_at: str | None | object = _UNSET,
        ttl_days: int | None | object = _UNSET,
        today_local: str | None = None,
        now: str | None = None,
    ) -> RoleMemory:
        """更新指定角色拥有记忆的内容、分类、关键词、置顶或过期日期，保持兼容默认参数。"""
        redline = check_admission_redlines(text)
        if redline is not None:
            raise ValueError(redline)
        normalized_id = normalize_id(memory_id)
        timestamp = now or now_utc_iso()
        resolved_today = today_local or today_local_date()

        with self.connection:
            row = self.connection.execute(
                f"SELECT {MEMORY_SELECT_COLUMNS} FROM role_memories WHERE id = ? AND role_id = ?",
                (normalized_id, role_id),
            ).fetchone()
            if row is None:
                raise ValueError("该角色的记忆不存在。")
            existing = row_to_memory(row)

            next_category: MemoryCategory = (
                category if category is not None else existing.category
            )
            next_keywords = (
                normalize_keywords(keywords)
                if keywords is not None
                else existing.keywords
            )
            next_pinned = existing.pinned if pinned is None else pinned

            if next_category != "note":
                has_explicit_expiry = (
                    expires_at is not _UNSET and expires_at is not None
                ) or (ttl_days is not _UNSET and ttl_days is not None)
                if has_explicit_expiry:
                    raise ValueError("仅 note 分类允许设置 expires_at 或 ttl_days。")
                next_expires_at: str | None = None
            elif expires_at is _UNSET and ttl_days is _UNSET:
                next_expires_at = existing.expires_at
            else:
                passed_expires = None if expires_at is _UNSET else expires_at
                passed_ttl = None if ttl_days is _UNSET else ttl_days
                if passed_expires is not None and not isinstance(passed_expires, str):
                    raise ValueError("expires_at 必须为字符串或 None。")
                if passed_ttl is not None and (
                    isinstance(passed_ttl, bool) or not isinstance(passed_ttl, int)
                ):
                    raise ValueError("ttl_days 必须为整数或 None。")
                next_expires_at = resolve_note_expires_at(
                    category=next_category,
                    expires_at=passed_expires,
                    ttl_days=passed_ttl,
                    today_local=resolved_today,
                )

            updated = RoleMemory(
                id=existing.id,
                role_id=existing.role_id,
                category=next_category,
                text=text,
                keywords=next_keywords,
                status=existing.status,
                pinned=next_pinned,
                superseded_by=existing.superseded_by,
                source_entry_id=existing.source_entry_id,
                expires_at=next_expires_at,
                created_at=existing.created_at,
                updated_at=timestamp,
                last_recalled_at=existing.last_recalled_at,
            )
            self.connection.execute(
                """UPDATE role_memories
                   SET category = ?, text = ?, keywords = ?, pinned = ?,
                       expires_at = ?, updated_at = ?, search_text = ?
                   WHERE id = ? AND role_id = ?""",
                (
                    updated.category,
                    updated.text,
                    json.dumps(list(updated.keywords), ensure_ascii=False),
                    int(updated.pinned),
                    updated.expires_at,
                    updated.updated_at,
                    build_search_text(updated.text, updated.keywords),
                    updated.id,
                    role_id,
                ),
            )
        return updated

    def set_pinned(
        self,
        role_id: str,
        memory_id: str,
        pinned: bool,
        *,
        now: str | None = None,
    ) -> RoleMemory:
        """切换指定记忆的置顶状态并刷新更新时间。"""
        normalized_id = normalize_id(memory_id)
        timestamp = now or now_utc_iso()
        with self.connection:
            row = self.connection.execute(
                f"SELECT {MEMORY_SELECT_COLUMNS} FROM role_memories WHERE id = ? AND role_id = ?",
                (normalized_id, role_id),
            ).fetchone()
            if row is None:
                raise ValueError("该角色的记忆不存在。")
            existing = row_to_memory(row)
            updated = existing.model_copy(
                update={"pinned": pinned, "updated_at": timestamp}
            )
            self.connection.execute(
                "UPDATE role_memories SET pinned = ?, updated_at = ? WHERE id = ? AND role_id = ?",
                (int(pinned), timestamp, normalized_id, role_id),
            )
        return updated

    def save_governed(
        self,
        role_id: str,
        *,
        text: str,
        category: MemoryCategory,
        keywords: Sequence[str] = (),
        replaces_ids: Sequence[str] = (),
        pinned: bool = False,
        expires_at: str | None = None,
        ttl_days: int | None = None,
        source_entry_id: str | None = None,
        today_local: str | None = None,
        now: str | None = None,
    ) -> MemoryMutationResult:
        """单事务执行红线校验、防泛化去重、pinned 继承与旧条目软归档替代。"""
        return save_governed(
            self.connection,
            role_id,
            text=text,
            category=category,
            keywords=keywords,
            replaces_ids=replaces_ids,
            pinned=pinned,
            expires_at=expires_at,
            ttl_days=ttl_days,
            source_entry_id=source_entry_id,
            today_local=today_local,
            now=now,
        )

    def archive(
        self, role_id: str, memory_id: str, *, now: str | None = None
    ) -> RoleMemory:
        """将指定活跃记忆温和转入 archived，不可用或已归档时抛出 ValueError。"""
        normalized_id = normalize_id(memory_id)
        timestamp = now or now_utc_iso()
        with self.connection:
            row = self.connection.execute(
                f"SELECT {MEMORY_SELECT_COLUMNS} FROM role_memories WHERE id = ? AND role_id = ?",
                (normalized_id, role_id),
            ).fetchone()
            if row is None:
                raise ValueError("该角色的记忆不存在。")
            existing = row_to_memory(row)
            if existing.status != "active":
                raise ValueError("该记忆已处于归档状态。")
            archived = existing.model_copy(
                update={"status": "archived", "updated_at": timestamp}
            )
            self.connection.execute(
                "UPDATE role_memories SET status = 'archived', updated_at = ? WHERE id = ? AND role_id = ?",
                (timestamp, normalized_id, role_id),
            )
        return archived

    def restore(
        self,
        role_id: str,
        memory_id: str,
        *,
        today_utc: str | None = None,
        now: str | None = None,
    ) -> RoleMemory:
        """恢复已归档记忆至 active，清除 superseded_by 并在 note 已过期时清除 expires_at。"""
        normalized_id = normalize_id(memory_id)
        timestamp = now or now_utc_iso()
        resolved_today = (
            today_utc
            or datetime.fromisoformat(timestamp).astimezone(UTC).date().isoformat()
        )
        with self.connection:
            row = self.connection.execute(
                f"SELECT {MEMORY_SELECT_COLUMNS} FROM role_memories WHERE id = ? AND role_id = ?",
                (normalized_id, role_id),
            ).fetchone()
            if row is None:
                raise ValueError("该角色的记忆不存在。")
            existing = row_to_memory(row)
            next_expires = existing.expires_at
            if (
                existing.category == "note"
                and existing.expires_at is not None
                and existing.expires_at < resolved_today
            ):
                next_expires = None
            restored = existing.model_copy(
                update={
                    "status": "active",
                    "superseded_by": None,
                    "expires_at": next_expires,
                    "updated_at": timestamp,
                }
            )
            self.connection.execute(
                """UPDATE role_memories
                   SET status = 'active', superseded_by = NULL, expires_at = ?, updated_at = ?
                   WHERE id = ? AND role_id = ?""",
                (next_expires, timestamp, normalized_id, role_id),
            )
        return restored

    def delete(self, role_id: str, memory_id: str) -> None:
        """物理删除指定角色拥有的记忆，找不到匹配记录时抛出 ValueError。"""
        normalized_id = normalize_id(memory_id)
        with self.connection:
            changed = self.connection.execute(
                "DELETE FROM role_memories WHERE id = ? AND role_id = ?",
                (normalized_id, role_id),
            )
            if changed.rowcount != 1:
                raise ValueError("该角色的记忆不存在。")

    def expire_stale_notes(
        self, role_id: str, *, now: str | None = None
    ) -> tuple[str, ...]:
        """将已过截止日期或未置顶超 14 天未更新的活跃 note 惰性转入 archived。"""
        now_iso = now or now_utc_iso()
        today_utc = datetime.fromisoformat(now_iso).astimezone(UTC).date().isoformat()
        rows = self.connection.execute(
            f"""SELECT {MEMORY_SELECT_COLUMNS}
                FROM role_memories
                WHERE role_id = ? AND status = 'active' AND category = 'note'""",
            (role_id,),
        ).fetchall()
        expired_ids = tuple(
            memory.id
            for memory in (row_to_memory(row) for row in rows)
            if is_note_expired(memory, today_utc=today_utc, now_iso=now_iso)
        )
        if not expired_ids:
            return ()
        placeholders = ", ".join("?" for _ in expired_ids)
        with self.connection:
            self.connection.execute(
                f"""UPDATE role_memories
                    SET status = 'archived', updated_at = ?
                    WHERE role_id = ? AND id IN ({placeholders})""",
                (now_iso, role_id, *expired_ids),
            )
        return expired_ids

    def search_for_role(
        self,
        role_id: str,
        query: str | None = None,
        *,
        category: MemoryCategory | None = None,
        include_archived: bool = False,
        limit: int = 5,
        now: str | None = None,
    ) -> list[RoleMemory]:
        """按 CJK FTS5 关键词检索或空 query 分类浏览记忆，并刷新活跃命中项 last_recalled_at。"""
        return search_for_role(
            self.connection,
            role_id,
            query,
            category=category,
            include_archived=include_archived,
            limit=limit,
            now=now,
        )

    def recall_overflow(
        self,
        role_id: str,
        query: str,
        *,
        exclude_ids: Sequence[str] = (),
        limit: int = 5,
        now: str | None = None,
    ) -> list[RoleMemory]:
        """在排除常驻核心记忆后用自然语言输入检索相关溢出记忆，仅刷新 last_recalled_at。"""
        return recall_overflow(
            self.connection,
            role_id,
            query,
            exclude_ids=exclude_ids,
            limit=limit,
            now=now,
        )

    def apply_consolidation_plan(
        self,
        role_id: str,
        plan: ConsolidationPlan,
        *,
        today_local: str | None = None,
        now: str | None = None,
    ) -> MemoryConsolidationResult:
        """在单个 SQLite 事务内校验 4 条硬护栏并原子执行增量合并与归档安全网更新。"""
        return apply_consolidation_plan(
            self.connection,
            role_id,
            plan,
            today_local=today_local,
            now=now,
        )
