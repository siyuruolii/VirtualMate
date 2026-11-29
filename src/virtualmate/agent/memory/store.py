"""定义 Agent 侧记忆/历史窄协议与交互数据结构。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal, Protocol

from .context import Memory, MemoryCategory

type MemoryMutationKind = Literal["created", "evolved", "merged", "deduplicated"]


@dataclass(frozen=True)
class MemorySaveResult:
    """受控写入记忆后返回给运行时工具与冲刷器的最小不含正文结果。"""

    action: MemoryMutationKind
    memory_id: str
    category: MemoryCategory
    archived_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class MemorySearchItem:
    """记忆检索或分类浏览返回给工具的只读视图条目。"""

    id: str
    category: MemoryCategory
    text: str
    keywords: tuple[str, ...] = ()
    status: Literal["active", "archived"] = "active"
    pinned: bool = False
    created_at: str = ""
    expires_at: str | None = None


@dataclass(frozen=True)
class HistorySearchItem:
    """历史对话检索返回给工具的只读片段条目。"""

    entry_id: str
    position: int
    created_at: str
    role: Literal["user", "assistant"]
    excerpt: str
    matched: bool = True


@dataclass(frozen=True)
class ConsolidationMergeRequest:
    """向底层记忆仓储提交的增量合并或演进指令。"""

    replaces_ids: tuple[str, ...]
    text: str
    category: MemoryCategory
    keywords: tuple[str, ...] = ()
    pinned: bool = False
    expires_at: str | None = None
    ttl_days: int | None = None


@dataclass(frozen=True)
class ConsolidationArchiveRequest:
    """向底层记忆仓储提交的单条软归档指令。"""

    memory_id: str


@dataclass(frozen=True)
class ConsolidationApplyResult:
    """单事务记忆整理落盘后返回的统计与熔断状态。"""

    merged_source_count: int = 0
    created_count: int = 0
    archived_count: int = 0
    created_ids: tuple[str, ...] = ()
    archived_ids: tuple[str, ...] = ()
    circuit_breaker_tripped: bool = False
    warning: str | None = None


class MemoryStore(Protocol):
    """Agent 运行时操作当前角色记忆的窄协议，由应用层按角色与来源闭包注入。"""

    def list_active(self) -> tuple[Memory, ...]:
        """返回当前角色的全部活跃记忆。"""
        ...

    def active_count(self) -> int:
        """返回当前角色的活跃记忆总数。"""
        ...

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
        """校验准入红线、时效与去重后保存或合并记忆，返回无正文摘要。"""
        ...

    def archive(self, memory_id: str) -> str:
        """将指定活跃记忆移入已归档安全网，返回规范化记忆标识。"""
        ...

    def search(
        self,
        query: str | None = None,
        *,
        category: MemoryCategory | None = None,
        include_archived: bool = False,
        limit: int = 5,
    ) -> tuple[MemorySearchItem, ...]:
        """按关键词或空查询分类浏览当前角色的记忆列表。"""
        ...

    def apply_consolidation(
        self,
        *,
        merges: Sequence[ConsolidationMergeRequest],
        archives: Sequence[ConsolidationArchiveRequest],
    ) -> ConsolidationApplyResult:
        """在单事务内执行 4 条硬护栏校验并原子应用整理计划。"""
        ...


class HistoryReader(Protocol):
    """Agent 运行时只读检索历史对话记录的窄协议。"""

    def search_history(
        self,
        query: str,
        *,
        limit: int = 5,
        context_window: int = 1,
    ) -> tuple[HistorySearchItem, ...]:
        """基于本地 FTS5 检索当前角色完整历史消息及邻近上下文片段。"""
        ...
