"""提供角色记忆受控去重写入与单事务硬护栏整理落盘逻辑。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence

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
from .governance import (
    check_admission_redlines,
    is_near_duplicate,
    normalize_keywords,
    resolve_note_expires_at,
    validate_consolidation_plan,
)
from .memory import (
    ConsolidationPlan,
    MemoryCategory,
    MemoryConsolidationResult,
    MemoryMutationAction,
    MemoryMutationResult,
    RoleMemory,
)


def save_governed(
    connection: sqlite3.Connection,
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
        today_local=today_local or today_local_date(),
    )
    timestamp = now or now_utc_iso()

    resolved_replaces: list[str] = []
    seen_replaces: set[str] = set()
    for raw_rid in replaces_ids:
        rid = normalize_id(raw_rid)
        if not rid:
            raise ValueError("被替代的记忆标识不能为空。")
        if rid not in seen_replaces:
            seen_replaces.add(rid)
            resolved_replaces.append(rid)

    with connection:
        active_rows = connection.execute(
            f"""SELECT {MEMORY_SELECT_COLUMNS}
                FROM role_memories
                WHERE role_id = ? AND status = 'active'
                ORDER BY pinned DESC, updated_at DESC, position ASC""",
            (role_id,),
        ).fetchall()
        active_memories = [row_to_memory(row) for row in active_rows]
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
            merged_kw = normalize_keywords((*duplicate_target.keywords, *normalized_kw))
            merged_pinned = duplicate_target.pinned or inherited_pinned
            merged_expires = (
                resolved_expires
                if duplicate_target.category == "note" and resolved_expires is not None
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
            connection.execute(
                """UPDATE role_memories
                   SET keywords = ?, pinned = ?, expires_at = ?, updated_at = ?, search_text = ?
                   WHERE id = ? AND role_id = ?""",
                (
                    json.dumps(list(refreshed.keywords), ensure_ascii=False),
                    int(refreshed.pinned),
                    refreshed.expires_at,
                    refreshed.updated_at,
                    build_search_text(refreshed.text, refreshed.keywords),
                    refreshed.id,
                    role_id,
                ),
            )
            for rid in resolved_replaces:
                connection.execute(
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
            id=generate_memory_id(connection),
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
        connection.execute(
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
                build_search_text(new_memory.text, new_memory.keywords),
            ),
        )
        for rid in resolved_replaces:
            connection.execute(
                """UPDATE role_memories
                   SET status = 'archived', superseded_by = ?, updated_at = ?
                   WHERE id = ? AND role_id = ?""",
                (new_memory.id, timestamp, rid, role_id),
            )
        bump_memory_writes(connection, role_id, 1)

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


def apply_consolidation_plan(
    connection: sqlite3.Connection,
    role_id: str,
    plan: ConsolidationPlan,
    *,
    today_local: str | None = None,
    now: str | None = None,
) -> MemoryConsolidationResult:
    """在单个 SQLite 事务内校验 4 条硬护栏并原子执行增量合并与归档安全网更新。"""
    resolved_today = today_local or today_local_date()
    timestamp = now or now_utc_iso()

    with connection:
        active_rows = connection.execute(
            f"""SELECT {MEMORY_SELECT_COLUMNS}
                FROM role_memories
                WHERE role_id = ? AND status = 'active'
                ORDER BY pinned DESC, updated_at DESC, position ASC""",
            (role_id,),
        ).fetchall()
        active_memories = [row_to_memory(row) for row in active_rows]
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
            replaces = tuple(normalize_id(rid) for rid in merge_op.replaces_ids)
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
            shared_source_id = next(iter(source_ids)) if len(source_ids) == 1 else None

            new_memory = RoleMemory(
                id=generate_memory_id(connection),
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
            connection.execute(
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
                    build_search_text(new_memory.text, new_memory.keywords),
                ),
            )
            created_ids.append(new_memory.id)
            for rid in replaces:
                connection.execute(
                    """UPDATE role_memories
                       SET status = 'archived', superseded_by = ?, updated_at = ?
                       WHERE id = ? AND role_id = ?""",
                    (new_memory.id, timestamp, rid, role_id),
                )
                archived_ids.append(rid)

        for archive_op in plan.archives:
            mid = normalize_id(archive_op.memory_id)
            connection.execute(
                """UPDATE role_memories
                   SET status = 'archived', updated_at = ?
                   WHERE id = ? AND role_id = ?""",
                (timestamp, mid, role_id),
            )
            archived_ids.append(mid)

        connection.execute(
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
