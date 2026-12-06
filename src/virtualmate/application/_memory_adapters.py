"""提供角色记忆与历史检索的 Agent 侧窄协议适配器及记忆投影辅助函数。"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager

from virtualmate.agent import (
    ConsolidationApplyResult,
    ConsolidationArchiveRequest,
    ConsolidationMemoryItem,
    ConsolidationMemoryStore,
    ConsolidationMergeRequest,
    ConsolidationPlanPayload,
    ConsolidationStepOutcome,
    HistoryReader,
    HistorySearchItem,
    Memory,
    MemoryCategory,
    MemorySaveResult,
    MemorySearchItem,
    MemoryStore,
    Tool,
    ToolError,
    TransientToolError,
)
from virtualmate.conversations import Conversations
from virtualmate.messages import ContextMessage, UserMessage, message_text
from virtualmate.role_memory import (
    ConsolidationArchiveOp,
    ConsolidationMergeOp,
    ConsolidationPlan,
    RoleMemories,
    RoleMemory,
)


def _to_agent_memory(memory: RoleMemory) -> Memory:
    """将角色记忆领域模型投影为与持久化无关的 Agent 只读记忆结构。"""
    return Memory(
        id=memory.id,
        text=memory.text,
        category=memory.category,
        keywords=memory.keywords,
        pinned=memory.pinned,
        created_at=memory.created_at,
        updated_at=memory.updated_at,
        expires_at=memory.expires_at,
    )


def _latest_user_text(messages: Sequence[ContextMessage]) -> str | None:
    """提取历史末尾最近一条用户消息的纯文本，不存在时返回 None。"""
    for message in reversed(messages):
        if isinstance(message, UserMessage):
            return message_text(message)
    return None


def _merge_turn_tools(
    base_tools: tuple[Tool, ...],
    builtin_memory_tools: tuple[Tool, ...],
) -> tuple[Tool, ...]:
    """合并调用方工具与内置记忆工具，按工具名保留调用方优先且避免重复声明。"""
    existing_names = {tool.definition.name for tool in base_tools}
    extras = tuple(
        tool
        for tool in builtin_memory_tools
        if tool.definition.name not in existing_names
    )
    return (*base_tools, *extras)


@contextmanager
def _translate_sqlite_errors() -> Iterator[None]:
    """将 SQLite 锁/忙异常转为可重试瞬时错误，其余数据库异常转为非瞬时 ToolError。"""
    try:
        yield
    except sqlite3.OperationalError as exc:
        message = str(exc).lower()
        if "locked" in message or "busy" in message:
            raise TransientToolError(
                "本机数据库暂时繁忙，请稍后重试。",
                side_effect_state="not_committed",
            ) from exc
        raise ToolError("本机记忆或历史数据读写失败，请稍后重试。") from exc
    except sqlite3.Error as exc:
        raise ToolError("本机记忆或历史数据读写失败，请稍后重试。") from exc


class _RoleMemoryStoreAdapter(MemoryStore):
    """按当前角色、触发消息来源与本地日期闭包的 Agent 记忆存储适配器。"""

    def __init__(
        self,
        memories: RoleMemories,
        role_id: str,
        *,
        default_source_entry_id: str | None,
        today_local: str,
        now_iso: Callable[[], str] | None = None,
        on_mutated: Callable[[], None] | None = None,
    ) -> None:
        """绑定角色仓储、角色标识、来源消息标识、本地日期、可选时钟与变更广播回调。"""
        self._memories = memories
        self._role_id = role_id
        self._default_source_entry_id = default_source_entry_id
        self._today_local = today_local
        self._now_iso = now_iso
        self._on_mutated = on_mutated

    def set_default_source_entry_id(self, entry_id: str) -> None:
        """在运行中转向注入新用户消息后更新记忆保存的默认来源消息标识。"""
        self._default_source_entry_id = entry_id

    def list_active(self) -> tuple[Memory, ...]:
        """返回当前角色全部活跃记忆的 Agent 只读投影。"""
        with _translate_sqlite_errors():
            items = self._memories.list_for_role(self._role_id, status="active")
        return tuple(_to_agent_memory(item) for item in items)

    def active_count(self) -> int:
        """返回当前角色的活跃记忆条数。"""
        with _translate_sqlite_errors():
            return self._memories.maintenance_state(self._role_id).active_count

    def save(
        self,
        *,
        text: str,
        category: MemoryCategory,
        keywords: Sequence[str] = (),
        replaces_ids: Sequence[str] = (),
        pinned: bool = False,
        expires_at: str | None = None,
        ttl_days: int | None = None,
        source_entry_id: str | None = None,
    ) -> MemorySaveResult:
        """以当前角色和来源消息标识提交受控保存，并在落盘后触发记忆变更通知。"""
        effective_source = (
            source_entry_id
            if source_entry_id is not None
            else self._default_source_entry_id
        )
        with _translate_sqlite_errors():
            if self._now_iso is not None:
                result = self._memories.save_governed(
                    self._role_id,
                    text=text,
                    category=category,
                    keywords=keywords,
                    replaces_ids=replaces_ids,
                    pinned=pinned,
                    expires_at=expires_at,
                    ttl_days=ttl_days,
                    source_entry_id=effective_source,
                    today_local=self._today_local,
                    now=self._now_iso(),
                )
            else:
                result = self._memories.save_governed(
                    self._role_id,
                    text=text,
                    category=category,
                    keywords=keywords,
                    replaces_ids=replaces_ids,
                    pinned=pinned,
                    expires_at=expires_at,
                    ttl_days=ttl_days,
                    source_entry_id=effective_source,
                    today_local=self._today_local,
                )
        if self._on_mutated is not None:
            self._on_mutated()
        return MemorySaveResult(
            action=result.action,
            memory_id=result.memory.id,
            category=result.memory.category,
            archived_ids=result.archived_ids,
        )

    def archive(self, memory_id: str) -> str:
        """将当前角色的指定活跃记忆移入已归档安全网并推送变更通知。"""
        with _translate_sqlite_errors():
            if self._now_iso is not None:
                archived = self._memories.archive(
                    self._role_id, memory_id, now=self._now_iso()
                )
            else:
                archived = self._memories.archive(self._role_id, memory_id)
        if self._on_mutated is not None:
            self._on_mutated()
        return archived.id

    def search(
        self,
        query: str | None = None,
        *,
        category: MemoryCategory | None = None,
        include_archived: bool = False,
        limit: int = 5,
    ) -> tuple[MemorySearchItem, ...]:
        """检索或按分类浏览当前角色的记忆条目。"""
        with _translate_sqlite_errors():
            if self._now_iso is not None:
                rows = self._memories.search_for_role(
                    self._role_id,
                    query,
                    category=category,
                    include_archived=include_archived,
                    limit=limit,
                    now=self._now_iso(),
                )
            else:
                rows = self._memories.search_for_role(
                    self._role_id,
                    query,
                    category=category,
                    include_archived=include_archived,
                    limit=limit,
                )
        return tuple(
            MemorySearchItem(
                id=row.id,
                category=row.category,
                text=row.text,
                keywords=row.keywords,
                status=row.status,
                pinned=row.pinned,
                created_at=row.created_at,
                expires_at=row.expires_at,
            )
            for row in rows
        )

    def apply_consolidation(
        self,
        *,
        merges: Sequence[ConsolidationMergeRequest],
        archives: Sequence[ConsolidationArchiveRequest],
    ) -> ConsolidationApplyResult:
        """将 Agent 整理计划转换为领域计划并在单事务中校验提交。"""
        plan = ConsolidationPlan(
            merges=tuple(
                ConsolidationMergeOp(
                    replaces_ids=op.replaces_ids,
                    text=op.text,
                    category=op.category,
                    keywords=op.keywords,
                    pinned=op.pinned,
                    expires_at=op.expires_at,
                    ttl_days=op.ttl_days,
                )
                for op in merges
            ),
            archives=tuple(
                ConsolidationArchiveOp(memory_id=op.memory_id) for op in archives
            ),
        )
        with _translate_sqlite_errors():
            if self._now_iso is not None:
                result = self._memories.apply_consolidation_plan(
                    self._role_id,
                    plan,
                    today_local=self._today_local,
                    now=self._now_iso(),
                )
            else:
                result = self._memories.apply_consolidation_plan(
                    self._role_id,
                    plan,
                    today_local=self._today_local,
                )
        if (
            not result.circuit_breaker_tripped
            and (result.created_count > 0 or result.archived_count > 0)
            and self._on_mutated is not None
        ):
            self._on_mutated()
        return ConsolidationApplyResult(
            merged_source_count=result.merged_source_count,
            created_count=result.created_count,
            archived_count=result.archived_count,
            created_ids=result.created_ids,
            archived_ids=result.archived_ids,
            circuit_breaker_tripped=result.circuit_breaker_tripped,
            warning=result.warning,
        )


class _OverflowConsolidationAdapter(ConsolidationMemoryStore):
    """将 MemoryStore 适配为主动压缩超阈值低频联动整理使用的 ConsolidationMemoryStore。"""

    def __init__(self, store: MemoryStore) -> None:
        """绑定当前角色封闭的 MemoryStore。"""
        self._store = store

    def list_active(self) -> Sequence[ConsolidationMemoryItem]:
        """读取全部活跃记忆并转换为整理快照。"""
        return tuple(
            ConsolidationMemoryItem(
                id=item.id,
                category=item.category,
                text=item.text,
                keywords=item.keywords,
                pinned=item.pinned,
                created_at=item.created_at,
                updated_at=item.updated_at,
                expires_at=item.expires_at,
            )
            for item in self._store.list_active()
        )

    def apply_consolidation(
        self, plan: ConsolidationPlanPayload, *, today_local: str
    ) -> ConsolidationStepOutcome:
        """委托底层 MemoryStore 在单事务内校验 4 条硬护栏并提交增量整理计划。"""
        del today_local
        applied = self._store.apply_consolidation(
            merges=tuple(
                ConsolidationMergeRequest(
                    replaces_ids=op.replaces_ids,
                    text=op.text,
                    category=op.category,
                    keywords=op.keywords,
                    pinned=op.pinned,
                    expires_at=op.expires_at,
                    ttl_days=op.ttl_days,
                )
                for op in plan.merges
            ),
            archives=tuple(
                ConsolidationArchiveRequest(memory_id=op.memory_id)
                for op in plan.archives
            ),
        )
        return ConsolidationStepOutcome(
            status="error" if applied.circuit_breaker_tripped else "ok",
            merged_source_count=applied.merged_source_count,
            created_count=applied.created_count,
            archived_count=applied.archived_count,
            created_ids=applied.created_ids,
            archived_ids=applied.archived_ids,
            circuit_breaker_tripped=applied.circuit_breaker_tripped,
            message=applied.warning,
            error_type="validation_error" if applied.circuit_breaker_tripped else None,
        )


class _RoleHistoryReaderAdapter(HistoryReader):
    """按当前角色隔离的历史对话 FTS5 只读检索适配器。"""

    def __init__(
        self,
        conversations: Conversations,
        role_id: str,
        *,
        before_position: int | None = None,
    ) -> None:
        """绑定会话仓储、目标角色标识与可选的当前轮次位置上界。"""
        self._conversations = conversations
        self._role_id = role_id
        self._before_position = before_position

    def search_history(
        self,
        query: str,
        *,
        limit: int = 5,
        context_window: int = 1,
    ) -> tuple[HistorySearchItem, ...]:
        """检索当前角色完整历史消息及邻近上下文片段，排除当前轮次自身消息。"""
        with _translate_sqlite_errors():
            hits = self._conversations.search_history_for_role(
                self._role_id,
                query,
                limit=limit,
                context_window=context_window,
                before_position=self._before_position,
            )
        return tuple(
            HistorySearchItem(
                entry_id=hit.entry_id,
                position=hit.position,
                created_at=hit.created_at,
                role=hit.role,
                excerpt=hit.excerpt,
                matched=hit.matched,
            )
            for hit in hits
        )
