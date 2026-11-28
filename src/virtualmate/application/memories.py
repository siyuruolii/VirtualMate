"""编排角色记忆生命周期操作，复用运行守卫防止角色活动期间发生并发写冲突。"""

from collections.abc import Sequence
from typing import Final, Literal

from virtualmate.role_memory import (
    MemoryCategory,
    MemoryMaintenanceState,
    MemoryStatus,
    RoleMemories,
    RoleMemory,
)
from virtualmate.roles import Roles

from .roles import RoleRunGuard

_UNSET: Final[object] = object()


class RoleMemoryLifecycle:
    """协调角色记忆的只读查询、惰性过期与受运行锁保护的增删改、置顶、归档和恢复。"""

    def __init__(
        self,
        roles: Roles,
        memories: RoleMemories,
        runs: RoleRunGuard,
    ) -> None:
        """接收角色仓储、记忆仓储与共享角色运行状态守卫。"""
        self.roles = roles
        self.memories = memories
        self.runs = runs

    def _require_idle(self, role_id: str) -> None:
        """确认角色存在且当前未执行回复或整理任务，否则拒绝修改记忆。"""
        self.roles.get(role_id)
        if self.runs.has_active_run(role_id):
            raise ValueError("当前角色正在处理任务，暂时无法修改记忆。")

    def list(
        self,
        role_id: str,
        *,
        status: MemoryStatus | Literal["all"] = "active",
        category: MemoryCategory | None = None,
        query: str | None = None,
    ) -> list[RoleMemory]:
        """校验角色并返回记忆列表；仅在角色空闲且查询包含活跃记忆时执行惰性过期写。"""
        self.roles.get(role_id)
        if not self.runs.has_active_run(role_id) and status in ("active", "all"):
            self.memories.expire_stale_notes(role_id)
        return self.memories.list_for_role(
            role_id, status=status, category=category, query=query
        )

    def maintenance_state(self, role_id: str) -> MemoryMaintenanceState:
        """校验角色并返回维护状态统计，运行期间允许只读查询。"""
        self.roles.get(role_id)
        return self.memories.maintenance_state(role_id)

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
    ) -> RoleMemory:
        """在角色空闲时校验并新增一条记忆。"""
        self._require_idle(role_id)
        return self.memories.add(
            role_id,
            text,
            category=category,
            keywords=keywords,
            pinned=pinned,
            expires_at=expires_at,
            ttl_days=ttl_days,
        )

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
    ) -> RoleMemory:
        """在角色空闲时更新指定记忆的文本、分类、关键词、置顶与过期日期。"""
        self._require_idle(role_id)
        if (
            expires_at is not _UNSET
            and expires_at is not None
            and not isinstance(expires_at, str)
        ):
            raise ValueError("expires_at 必须为字符串或 None。")
        if (
            ttl_days is not _UNSET
            and ttl_days is not None
            and (isinstance(ttl_days, bool) or not isinstance(ttl_days, int))
        ):
            raise ValueError("ttl_days 必须为整数或 None。")

        if expires_at is _UNSET and ttl_days is _UNSET:
            return self.memories.update(
                role_id,
                memory_id,
                text,
                category=category,
                keywords=keywords,
                pinned=pinned,
            )
        if expires_at is not _UNSET and ttl_days is not _UNSET:
            return self.memories.update(
                role_id,
                memory_id,
                text,
                category=category,
                keywords=keywords,
                pinned=pinned,
                expires_at=expires_at,
                ttl_days=ttl_days,
            )
        if expires_at is not _UNSET:
            return self.memories.update(
                role_id,
                memory_id,
                text,
                category=category,
                keywords=keywords,
                pinned=pinned,
                expires_at=expires_at,
            )
        return self.memories.update(
            role_id,
            memory_id,
            text,
            category=category,
            keywords=keywords,
            pinned=pinned,
            ttl_days=ttl_days,
        )

    def set_pinned(self, role_id: str, memory_id: str, pinned: bool) -> RoleMemory:
        """在角色空闲时切换指定记忆的置顶标记。"""
        self._require_idle(role_id)
        return self.memories.set_pinned(role_id, memory_id, pinned)

    def archive(self, role_id: str, memory_id: str) -> RoleMemory:
        """在角色空闲时将指定活跃记忆温和转入已归档。"""
        self._require_idle(role_id)
        return self.memories.archive(role_id, memory_id)

    def restore(self, role_id: str, memory_id: str) -> RoleMemory:
        """在角色空闲时恢复已归档记忆并清理过期截止日期。"""
        self._require_idle(role_id)
        return self.memories.restore(role_id, memory_id)

    def delete(self, role_id: str, memory_id: str) -> None:
        """在角色空闲时物理删除指定记忆。"""
        self._require_idle(role_id)
        self.memories.delete(role_id, memory_id)
