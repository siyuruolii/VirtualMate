"""持久化统一治理的角色记忆，提供受控读写、去重合并、note 过期、CJK FTS5 检索与单事务整理。"""

import json
import secrets
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Final, Literal

from virtualmate.storage import build_fts_query, tokenize_for_fts

from .governance import (
    check_admission_redlines,
    is_near_duplicate,
    is_note_expired,
    normalize_keywords,
    resolve_note_expires_at,
    validate_consolidation_plan,
)
from .memory import (
    ConsolidationPlan,
    MemoryCategory,
    MemoryConsolidationResult,
    MemoryMaintenanceState,
    MemoryMutationAction,
    MemoryMutationResult,
    MemoryStatus,
    RoleMemory,
)

_UNSET: Final[object] = object()
_RECOMMEND_ACTIVE_THRESHOLD: Final[int] = 20
_RECOMMEND_WRITES_THRESHOLD: Final[int] = 10

_MEMORY_SELECT_COLUMNS: Final[str] = (
    "id, role_id, category, text, keywords, status, pinned, "
    "superseded_by, source_entry_id, expires_at, created_at, updated_at, last_recalled_at"
)


def _normalize_id(memory_id: str) -> str:
    """规范化记忆标识并去掉可选前导井号。"""
    stripped = memory_id.strip()
    return stripped[1:] if stripped.startswith("#") else stripped


def _today_local() -> str:
    """返回本机当前本地日期（YYYY-MM-DD）。"""
    return datetime.now().date().isoformat()


def _now_iso() -> str:
    """返回当前 UTC ISO 时间戳字符串。"""
    return datetime.now(UTC).isoformat()


def _build_search_text(text: str, keywords: Sequence[str]) -> str:
    """将记忆正文与关键词列表拼接后转换为 CJK 友好 FTS5 索引文本。"""
    return tokenize_for_fts(" ".join((text, *keywords)))


def _row_to_memory(row: sqlite3.Row) -> RoleMemory:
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


class RoleMemories:
    """按角色隔离读写、治理、检索并单事务整理角色记忆。"""

    def __init__(self, connection: sqlite3.Connection) -> None:
        """使用调用方管理的 SQLite 连接访问角色记忆。"""
        self.connection = connection

    def _generate_id(self) -> str:
        """生成紧凑短标识 m_<8hex>，极小概率冲突时自动重试。"""
        for _ in range(16):
            candidate = f"m_{secrets.token_hex(4)}"
            exists = self.connection.execute(
                "SELECT 1 FROM role_memories WHERE id = ?", (candidate,)
            ).fetchone()
            if exists is None:
                return candidate
        raise RuntimeError("无法生成唯一记忆标识。")

    def _bump_writes(self, role_id: str, delta: int = 1) -> None:
        """在当前事务内累加自上次整理以来的新增写入计数。"""
        self.connection.execute(
            """INSERT INTO role_memory_maintenance
               (role_id, last_consolidated_at, writes_since_consolidation)
               VALUES (?, NULL, ?)
               ON CONFLICT(role_id) DO UPDATE SET
                   writes_since_consolidation =
                       writes_since_consolidation + excluded.writes_since_consolidation""",
            (role_id, delta),
        )

    def _query_fts(
        self,
        sql_template: str,
        strict_q: str,
        relaxed_q: str | None,
        params_before_match: tuple[object, ...],
        limit: int,
    ) -> list[sqlite3.Row]:
        """执行 FTS5 精确匹配，零命中且存在降级表达式时回退 relaxed_q。"""
        rows = self.connection.execute(
            sql_template, (*params_before_match, strict_q, limit)
        ).fetchall()
        if not rows and relaxed_q is not None:
            rows = self.connection.execute(
                sql_template, (*params_before_match, relaxed_q, limit)
            ).fetchall()
        return rows

    def _touch_recalled(self, memory_ids: Sequence[str], timestamp: str) -> None:
        """仅刷新活跃命中记忆的 last_recalled_at，不改动 updated_at 以保缓存稳定。"""
        if not memory_ids:
            return
        placeholders = ", ".join("?" for _ in memory_ids)
        with self.connection:
            self.connection.execute(
                f"""UPDATE role_memories
                    SET last_recalled_at = ?
                    WHERE status = 'active' AND id IN ({placeholders})""",
                (timestamp, *memory_ids),
            )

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
            today_local=today_local or _today_local(),
        )
        timestamp = now or _now_iso()
        with self.connection:
            memory = RoleMemory(
                id=self._generate_id(),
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
                    _build_search_text(memory.text, memory.keywords),
                ),
            )
            self._bump_writes(role_id, 1)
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
            rows = self._query_fts(sql, strict_q, relaxed_q, tuple(params), 500)
            return [_row_to_memory(row) for row in rows]

        rows = self.connection.execute(
            f"""SELECT m.id, m.role_id, m.category, m.text, m.keywords, m.status, m.pinned,
                       m.superseded_by, m.source_entry_id, m.expires_at,
                       m.created_at, m.updated_at, m.last_recalled_at
                FROM role_memories AS m
                WHERE {where_sql}
                ORDER BY m.pinned DESC, m.updated_at DESC, m.position ASC""",
            tuple(params),
        ).fetchall()
        return [_row_to_memory(row) for row in rows]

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
        normalized_id = _normalize_id(memory_id)
        timestamp = now or _now_iso()
        resolved_today = today_local or _today_local()

        with self.connection:
            row = self.connection.execute(
                f"SELECT {_MEMORY_SELECT_COLUMNS} FROM role_memories WHERE id = ? AND role_id = ?",
                (normalized_id, role_id),
            ).fetchone()
            if row is None:
                raise ValueError("该角色的记忆不存在。")
            existing = _row_to_memory(row)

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
                    _build_search_text(updated.text, updated.keywords),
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
        normalized_id = _normalize_id(memory_id)
        timestamp = now or _now_iso()
        with self.connection:
            row = self.connection.execute(
                f"SELECT {_MEMORY_SELECT_COLUMNS} FROM role_memories WHERE id = ? AND role_id = ?",
                (normalized_id, role_id),
            ).fetchone()
            if row is None:
                raise ValueError("该角色的记忆不存在。")
            existing = _row_to_memory(row)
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
        if isinstance(replaces_ids, (str, bytes)):
            raise ValueError("replaces_ids 必须是标识序列，不能是单个字符串。")
        redline = check_admission_redlines(text)
        if redline is not None:
            raise ValueError(redline)
        normalized_kw = normalize_keywords(keywords)
        resolved_expires = resolve_note_expires_at(
            category=category,
            expires_at=expires_at,
            ttl_days=ttl_days,
            today_local=today_local or _today_local(),
        )
        timestamp = now or _now_iso()

        resolved_replaces: list[str] = []
        seen_replaces: set[str] = set()
        for raw_rid in replaces_ids:
            rid = _normalize_id(raw_rid)
            if not rid:
                raise ValueError("被替代的记忆标识不能为空。")
            if rid not in seen_replaces:
                seen_replaces.add(rid)
                resolved_replaces.append(rid)

        with self.connection:
            active_rows = self.connection.execute(
                f"""SELECT {_MEMORY_SELECT_COLUMNS}
                    FROM role_memories
                    WHERE role_id = ? AND status = 'active'
                    ORDER BY pinned DESC, updated_at DESC, position ASC""",
                (role_id,),
            ).fetchall()
            active_memories = [_row_to_memory(row) for row in active_rows]
            active_by_id = {memory.id: memory for memory in active_memories}

            for rid in resolved_replaces:
                if rid not in active_by_id:
                    raise ValueError(f"要替换的活跃记忆不存在：{rid}。")

            inherited_pinned = pinned or any(
                active_by_id[rid].pinned for rid in resolved_replaces
            )
            replaces_set = set(resolved_replaces)
            remaining_active = [
                memory for memory in active_memories if memory.id not in replaces_set
            ]

            duplicate_target = next(
                (
                    memory
                    for memory in remaining_active
                    if is_near_duplicate(text, memory.text)
                ),
                None,
            )
            if duplicate_target is not None:
                merged_kw = normalize_keywords(
                    (*duplicate_target.keywords, *normalized_kw)
                )
                merged_pinned = duplicate_target.pinned or inherited_pinned
                merged_expires = (
                    resolved_expires
                    if duplicate_target.category == "note"
                    and resolved_expires is not None
                    else duplicate_target.expires_at
                )
                refreshed = duplicate_target.model_copy(
                    update={
                        "keywords": merged_kw,
                        "pinned": merged_pinned,
                        "expires_at": merged_expires,
                        "updated_at": timestamp,
                    }
                )
                self.connection.execute(
                    """UPDATE role_memories
                       SET keywords = ?, pinned = ?, expires_at = ?, updated_at = ?, search_text = ?
                       WHERE id = ? AND role_id = ?""",
                    (
                        json.dumps(list(refreshed.keywords), ensure_ascii=False),
                        int(refreshed.pinned),
                        refreshed.expires_at,
                        refreshed.updated_at,
                        _build_search_text(refreshed.text, refreshed.keywords),
                        refreshed.id,
                        role_id,
                    ),
                )
                for rid in resolved_replaces:
                    self.connection.execute(
                        """UPDATE role_memories
                           SET status = 'archived', superseded_by = ?, updated_at = ?
                           WHERE id = ? AND role_id = ?""",
                        (refreshed.id, timestamp, rid, role_id),
                    )
                return MemoryMutationResult(
                    action="deduplicated",
                    memory=refreshed,
                    archived_ids=tuple(resolved_replaces),
                )

            new_memory = RoleMemory(
                id=self._generate_id(),
                role_id=role_id,
                category=category,
                text=text,
                keywords=normalized_kw,
                status="active",
                pinned=inherited_pinned,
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
                   ) VALUES (?, ?, ?, ?, ?, 'active', ?, NULL, ?, ?, ?, ?, NULL, ?)""",
                (
                    new_memory.id,
                    new_memory.role_id,
                    new_memory.category,
                    new_memory.text,
                    json.dumps(list(new_memory.keywords), ensure_ascii=False),
                    int(new_memory.pinned),
                    new_memory.source_entry_id,
                    new_memory.expires_at,
                    new_memory.created_at,
                    new_memory.updated_at,
                    _build_search_text(new_memory.text, new_memory.keywords),
                ),
            )
            for rid in resolved_replaces:
                self.connection.execute(
                    """UPDATE role_memories
                       SET status = 'archived', superseded_by = ?, updated_at = ?
                       WHERE id = ? AND role_id = ?""",
                    (new_memory.id, timestamp, rid, role_id),
                )
            self._bump_writes(role_id, 1)

        action: MemoryMutationAction
        if not resolved_replaces:
            action = "created"
        elif len(resolved_replaces) == 1:
            action = "evolved"
        else:
            action = "merged"
        return MemoryMutationResult(
            action=action,
            memory=new_memory,
            archived_ids=tuple(resolved_replaces),
        )

    def archive(
        self, role_id: str, memory_id: str, *, now: str | None = None
    ) -> RoleMemory:
        """将指定活跃记忆温和转入 archived，不可用或已归档时抛出 ValueError。"""
        normalized_id = _normalize_id(memory_id)
        timestamp = now or _now_iso()
        with self.connection:
            row = self.connection.execute(
                f"SELECT {_MEMORY_SELECT_COLUMNS} FROM role_memories WHERE id = ? AND role_id = ?",
                (normalized_id, role_id),
            ).fetchone()
            if row is None:
                raise ValueError("该角色的记忆不存在。")
            existing = _row_to_memory(row)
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
        normalized_id = _normalize_id(memory_id)
        timestamp = now or _now_iso()
        resolved_today = (
            today_utc
            or datetime.fromisoformat(timestamp).astimezone(UTC).date().isoformat()
        )
        with self.connection:
            row = self.connection.execute(
                f"SELECT {_MEMORY_SELECT_COLUMNS} FROM role_memories WHERE id = ? AND role_id = ?",
                (normalized_id, role_id),
            ).fetchone()
            if row is None:
                raise ValueError("该角色的记忆不存在。")
            existing = _row_to_memory(row)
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
        normalized_id = _normalize_id(memory_id)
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
        now_iso = now or _now_iso()
        today_utc = datetime.fromisoformat(now_iso).astimezone(UTC).date().isoformat()
        rows = self.connection.execute(
            f"""SELECT {_MEMORY_SELECT_COLUMNS}
                FROM role_memories
                WHERE role_id = ? AND status = 'active' AND category = 'note'""",
            (role_id,),
        ).fetchall()
        expired_ids = tuple(
            memory.id
            for memory in (_row_to_memory(row) for row in rows)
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
            rows = self.connection.execute(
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
            rows = self._query_fts(sql, strict_q, relaxed_q, tuple(params), limit)

        results = [_row_to_memory(row) for row in rows]
        timestamp = now or _now_iso()
        active_ids = [memory.id for memory in results if memory.status == "active"]
        self._touch_recalled(active_ids, timestamp)
        if not active_ids:
            return results
        return [
            memory.model_copy(update={"last_recalled_at": timestamp})
            if memory.status == "active"
            else memory
            for memory in results
        ]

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
        if limit <= 0 or not query.strip():
            return []
        recall_q, _ = build_fts_query(query, mode="recall")
        if recall_q is None:
            return []

        excluded = [_normalize_id(item) for item in exclude_ids if item.strip()]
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

        rows = self.connection.execute(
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

        results = [_row_to_memory(row) for row in rows]
        timestamp = now or _now_iso()
        self._touch_recalled([memory.id for memory in results], timestamp)
        return [
            memory.model_copy(update={"last_recalled_at": timestamp})
            for memory in results
        ]

    def apply_consolidation_plan(
        self,
        role_id: str,
        plan: ConsolidationPlan,
        *,
        today_local: str | None = None,
        now: str | None = None,
    ) -> MemoryConsolidationResult:
        """在单个 SQLite 事务内校验 4 条硬护栏并原子执行增量合并与归档安全网更新。"""
        resolved_today = today_local or _today_local()
        timestamp = now or _now_iso()

        with self.connection:
            active_rows = self.connection.execute(
                f"""SELECT {_MEMORY_SELECT_COLUMNS}
                    FROM role_memories
                    WHERE role_id = ? AND status = 'active'
                    ORDER BY pinned DESC, updated_at DESC, position ASC""",
                (role_id,),
            ).fetchall()
            active_memories = [_row_to_memory(row) for row in active_rows]
            active_by_id = {memory.id: memory for memory in active_memories}

            errors = validate_consolidation_plan(
                active_memories, plan, today_local=resolved_today
            )
            if errors:
                if any("熔断" in err for err in errors):
                    return MemoryConsolidationResult(
                        circuit_breaker_tripped=True,
                        warning="; ".join(errors),
                    )
                raise ValueError("; ".join(errors))

            created_ids: list[str] = []
            archived_ids: list[str] = []
            merged_source_count = 0

            for merge_op in plan.merges:
                replaces = tuple(_normalize_id(rid) for rid in merge_op.replaces_ids)
                replaced_memories = [active_by_id[rid] for rid in replaces]
                merged_source_count += len(replaces)
                inherited_pinned = merge_op.pinned or any(
                    memory.pinned for memory in replaced_memories
                )
                normalized_kw = normalize_keywords(merge_op.keywords)
                resolved_expires = resolve_note_expires_at(
                    category=merge_op.category,
                    expires_at=merge_op.expires_at,
                    ttl_days=merge_op.ttl_days,
                    today_local=resolved_today,
                )
                source_ids = {memory.source_entry_id for memory in replaced_memories}
                shared_source_id = (
                    next(iter(source_ids)) if len(source_ids) == 1 else None
                )

                new_memory = RoleMemory(
                    id=self._generate_id(),
                    role_id=role_id,
                    category=merge_op.category,
                    text=merge_op.text,
                    keywords=normalized_kw,
                    status="active",
                    pinned=inherited_pinned,
                    superseded_by=None,
                    source_entry_id=shared_source_id,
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
                       ) VALUES (?, ?, ?, ?, ?, 'active', ?, NULL, ?, ?, ?, ?, NULL, ?)""",
                    (
                        new_memory.id,
                        new_memory.role_id,
                        new_memory.category,
                        new_memory.text,
                        json.dumps(list(new_memory.keywords), ensure_ascii=False),
                        int(new_memory.pinned),
                        new_memory.source_entry_id,
                        new_memory.expires_at,
                        new_memory.created_at,
                        new_memory.updated_at,
                        _build_search_text(new_memory.text, new_memory.keywords),
                    ),
                )
                created_ids.append(new_memory.id)
                for rid in replaces:
                    self.connection.execute(
                        """UPDATE role_memories
                           SET status = 'archived', superseded_by = ?, updated_at = ?
                           WHERE id = ? AND role_id = ?""",
                        (new_memory.id, timestamp, rid, role_id),
                    )
                    archived_ids.append(rid)

            for archive_op in plan.archives:
                mid = _normalize_id(archive_op.memory_id)
                self.connection.execute(
                    """UPDATE role_memories
                       SET status = 'archived', updated_at = ?
                       WHERE id = ? AND role_id = ?""",
                    (timestamp, mid, role_id),
                )
                archived_ids.append(mid)

            self.connection.execute(
                """INSERT INTO role_memory_maintenance
                   (role_id, last_consolidated_at, writes_since_consolidation)
                   VALUES (?, ?, 0)
                   ON CONFLICT(role_id) DO UPDATE SET
                       last_consolidated_at = excluded.last_consolidated_at,
                       writes_since_consolidation = 0""",
                (role_id, timestamp),
            )

        return MemoryConsolidationResult(
            merged_source_count=merged_source_count,
            created_count=len(created_ids),
            archived_count=len(archived_ids),
            created_ids=tuple(created_ids),
            archived_ids=tuple(archived_ids),
            circuit_breaker_tripped=False,
            warning=None,
        )
