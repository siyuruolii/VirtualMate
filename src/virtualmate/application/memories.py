"""编排角色记忆生命周期操作，复用运行守卫防止角色活动期间发生并发写冲突。"""

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Final, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from virtualmate.agent import (
    ConsolidationMemoryItem,
    ConsolidationMemoryStore,
    ConsolidationPlanPayload,
    ConsolidationStepOutcome,
    Model,
    run_memory_consolidation,
)
from virtualmate.role_memory import (
    ConsolidationArchiveOp,
    ConsolidationMergeOp,
    ConsolidationPlan,
    MemoryCategory,
    MemoryMaintenanceState,
    MemoryStatus,
    RoleMemories,
    RoleMemory,
)
from virtualmate.roles import Roles

from .roles import RoleRunGuard

_UNSET: Final[object] = object()


class MemoryConsolidationOutcome(BaseModel):
    """描述异步记忆整理运行的终态、统计结果、熔断标记与展示消息。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    run_id: str
    role_id: str
    status: Literal["ok", "cancelled", "error"]
    merged_source_count: Annotated[int, Field(ge=0)] = 0
    created_count: Annotated[int, Field(ge=0)] = 0
    archived_count: Annotated[int, Field(ge=0)] = 0
    circuit_breaker_tripped: bool = False
    message: str | None = None


@dataclass
class _ActiveConsolidation:
    """跟踪单个进行中记忆整理任务的运行标识、停止事件与异步任务句柄。"""

    run_id: str
    role_id: str
    stop: asyncio.Event
    task: asyncio.Task[None]


class _RoleConsolidationStore(ConsolidationMemoryStore):
    """为单个角色适配 RoleMemories，向整理编排器暴露窄读取与单事务提交接口。"""

    def __init__(self, memories: RoleMemories, role_id: str) -> None:
        """绑定目标角色的记忆仓储与角色标识。"""
        self._memories = memories
        self._role_id = role_id

    def list_active(self) -> Sequence[ConsolidationMemoryItem]:
        """读取指定角色的当前全部活跃记忆并投影为只读整理快照。"""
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
            for item in self._memories.list_for_role(self._role_id, status="active")
        )

    def apply_consolidation(
        self, plan: ConsolidationPlanPayload, *, today_local: str
    ) -> ConsolidationStepOutcome:
        """将增量整理计划转换为领域模型并在单 SQLite 事务内校验提交。"""
        try:
            domain_plan = ConsolidationPlan(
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
                    for op in plan.merges
                ),
                archives=tuple(
                    ConsolidationArchiveOp(memory_id=op.memory_id)
                    for op in plan.archives
                ),
            )
        except ValidationError as exc:
            raise ValueError(
                "记忆整理生成的条目字段格式无效或超出限制，未写入任何变更。"
            ) from exc

        result = self._memories.apply_consolidation_plan(
            self._role_id,
            domain_plan,
            today_local=today_local,
        )
        return ConsolidationStepOutcome(
            status="error" if result.circuit_breaker_tripped else "ok",
            merged_source_count=result.merged_source_count,
            created_count=result.created_count,
            archived_count=result.archived_count,
            created_ids=result.created_ids,
            archived_ids=result.archived_ids,
            circuit_breaker_tripped=result.circuit_breaker_tripped,
            message=result.warning,
        )


class RoleMemoryLifecycle:
    """协调角色记忆的只读查询、惰性过期、受控增删改与异步可取消记忆整理。"""

    def __init__(
        self,
        roles: Roles,
        memories: RoleMemories,
        runs: RoleRunGuard,
        *,
        model: Model | None = None,
        on_run_started: Callable[[str, str], None] | None = None,
        on_run_finished: Callable[[str, str], None] | None = None,
        on_consolidation: Callable[[MemoryConsolidationOutcome, bool], None]
        | None = None,
    ) -> None:
        """接收仓储、运行守卫以及可选模型、外部运行登记与整理完成通知回调。"""
        self.roles = roles
        self.memories = memories
        self.runs = runs
        self.model = model
        self._on_run_started = on_run_started
        self._on_run_finished = on_run_finished
        self._on_consolidation = on_consolidation
        self._active_by_role: dict[str, _ActiveConsolidation] = {}
        self._active_by_run_id: dict[str, _ActiveConsolidation] = {}

    def has_active_consolidation(self, role_id: str) -> bool:
        """判断指定角色当前是否存在尚未结束的记忆整理任务。"""
        return role_id in self._active_by_role

    def has_active_run(self, role_id: str) -> bool:
        """判断指定角色是否正在执行对话运行或记忆整理任务。"""
        return self.runs.has_active_run(role_id) or self.has_active_consolidation(
            role_id
        )

    def _require_idle(self, role_id: str) -> None:
        """确认角色存在且当前未执行回复或整理任务，否则拒绝修改记忆。"""
        self.roles.get(role_id)
        if self.has_active_run(role_id):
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
        if not self.has_active_run(role_id) and status in ("active", "all"):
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

    def start_consolidation(self, role_id: str) -> str:
        """校验模型与空闲状态后非阻塞启动异步记忆整理任务，立即返回 run_id。"""
        if self.model is None:
            raise ValueError("当前未配置可用模型，无法整理记忆。")
        self._require_idle(role_id)
        run_id = uuid4().hex
        stop = asyncio.Event()
        if self._on_run_started is not None:
            self._on_run_started(role_id, run_id)
        task = asyncio.create_task(
            self._drive_consolidation(role_id, run_id, stop, self.model)
        )
        active = _ActiveConsolidation(
            run_id=run_id, role_id=role_id, stop=stop, task=task
        )
        self._active_by_role[role_id] = active
        self._active_by_run_id[run_id] = active
        return run_id

    def cancel_consolidation(self, run_id: str) -> None:
        """向进行中的记忆整理任务发送停止信号，取消后保证零数据库写入。"""
        active = self._active_by_run_id.get(run_id)
        if active is not None:
            active.stop.set()

    async def close(self) -> None:
        """在关闭阶段停止并等待全部进行中记忆整理任务安全收敛，避免残留连接。"""
        runs = tuple(self._active_by_role.values())
        for run in runs:
            run.stop.set()
        if runs:
            await asyncio.gather(*(run.task for run in runs), return_exceptions=True)

    async def _drive_consolidation(
        self, role_id: str, run_id: str, stop: asyncio.Event, model: Model
    ) -> None:
        """执行单角色异步整理并在释放运行锁后向外推送整理终态与刷新标记。"""
        store = _RoleConsolidationStore(self.memories, role_id)
        outcome: MemoryConsolidationOutcome
        memories_changed = False
        try:
            step = await run_memory_consolidation(
                model,
                stop,
                store=store,
                today_local=datetime.now().date().isoformat(),
            )
            memories_changed = (
                step.status == "ok"
                and not step.circuit_breaker_tripped
                and (step.created_count > 0 or step.archived_count > 0)
            )
            outcome = MemoryConsolidationOutcome(
                run_id=run_id,
                role_id=role_id,
                status=step.status,
                merged_source_count=step.merged_source_count,
                created_count=step.created_count,
                archived_count=step.archived_count,
                circuit_breaker_tripped=step.circuit_breaker_tripped,
                message=step.message,
            )
        except asyncio.CancelledError:
            outcome = MemoryConsolidationOutcome(
                run_id=run_id,
                role_id=role_id,
                status="cancelled",
                message="记忆整理已取消，未写入任何变更。",
            )
        except Exception:
            outcome = MemoryConsolidationOutcome(
                run_id=run_id,
                role_id=role_id,
                status="error",
                message="记忆整理执行失败，未写入任何变更。",
            )
        finally:
            self._active_by_role.pop(role_id, None)
            self._active_by_run_id.pop(run_id, None)
            if self._on_run_finished is not None:
                try:
                    self._on_run_finished(role_id, run_id)
                except Exception:
                    pass

        if self._on_consolidation is not None:
            try:
                self._on_consolidation(outcome, memories_changed)
            except Exception:
                pass
