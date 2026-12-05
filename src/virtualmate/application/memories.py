"""编排角色记忆生命周期操作，复用运行守卫防止角色活动期间发生并发写冲突。"""

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from time import perf_counter
from typing import Annotated, Final, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from virtualmate.agent import (
    ConsolidationMemoryItem,
    ConsolidationMemoryStore,
    ConsolidationPlanPayload,
    ConsolidationStepOutcome,
    ErrorType,
    MemoryConsolidationRecorded,
    Model,
    run_memory_consolidation,
)
from virtualmate.conversations import Conversations, MemoryUpdateAction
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
_UTC_TIMESTAMP_FORMAT: Final[str] = "%Y-%m-%dT%H:%M:%S.%fZ"


def _utc_now_iso() -> str:
    """返回当前 UTC 时间的固定宽度 ISO-8601 字符串。"""
    return datetime.now(UTC).strftime(_UTC_TIMESTAMP_FORMAT)


def _advance_utc_iso(started_at: str, elapsed_ms: float) -> str:
    """按起点时间与非负耗时推算结束时间戳，保证结束时间不早于起点。"""
    start_dt = datetime.strptime(started_at, _UTC_TIMESTAMP_FORMAT).replace(tzinfo=UTC)
    return (start_dt + timedelta(milliseconds=max(0.0, elapsed_ms))).strftime(
        _UTC_TIMESTAMP_FORMAT
    )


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

    def __init__(
        self,
        memories: RoleMemories,
        role_id: str,
        *,
        now_iso: Callable[[], str] | None = None,
    ) -> None:
        """绑定目标角色的记忆仓储、角色标识与可选参考 UTC 时钟回调。"""
        self._memories = memories
        self._role_id = role_id
        self._now_iso = now_iso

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

        if self._now_iso is not None:
            result = self._memories.apply_consolidation_plan(
                self._role_id,
                domain_plan,
                today_local=today_local,
                now=self._now_iso(),
            )
        else:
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
        conversations: Conversations | None = None,
        model: Model | None = None,
        model_resolver: Callable[[], Model | None] | None = None,
        on_run_started: Callable[[str, str], None] | None = None,
        on_run_finished: Callable[[str, str], None] | None = None,
        on_consolidation: Callable[[MemoryConsolidationOutcome, bool], None]
        | None = None,
        on_consolidation_trace: Callable[[str, MemoryConsolidationRecorded], object]
        | None = None,
        on_invalidate_memory_snapshot: Callable[[str], None] | None = None,
        wall_clock: Callable[[], datetime] | None = None,
    ) -> None:
        """接收仓储、运行守卫以及可选会话仓储、模型、运行登记、轨迹、整理通知、热窗失效与参考时钟回调。"""
        self.roles = roles
        self.memories = memories
        self.runs = runs
        self.conversations = conversations
        self.model = model
        self._model_resolver = model_resolver
        self._on_run_started = on_run_started
        self._on_run_finished = on_run_finished
        self._on_consolidation = on_consolidation
        self._on_consolidation_trace = on_consolidation_trace
        self._on_invalidate_memory_snapshot = on_invalidate_memory_snapshot
        self._wall_clock = wall_clock
        self._active_by_role: dict[str, _ActiveConsolidation] = {}
        self._active_by_run_id: dict[str, _ActiveConsolidation] = {}

    def _wall_now(self) -> datetime:
        """返回带时区的当前参考时间，未注入 wall_clock 时使用本机系统时间。"""
        if self._wall_clock is None:
            return datetime.now().astimezone()
        current = self._wall_clock()
        return current if current.tzinfo is not None else current.replace(tzinfo=UTC)

    def _wall_now_iso(self) -> str:
        """返回当前参考时间对应的 UTC ISO-8601 字符串。"""
        return self._wall_now().astimezone(UTC).isoformat()

    def _today_local(self) -> str:
        """返回当前参考时间对应的本地 YYYY-MM-DD 日期字符串。"""
        return self._wall_now().date().isoformat()

    def _record_memory_update(
        self,
        role_id: str,
        *,
        action: MemoryUpdateAction,
        memory: RoleMemory,
    ) -> None:
        """若已注入会话仓储且角色已有对话消息，则记录非删除类带外记忆变更事件。"""
        if self.conversations is None:
            return
        self.conversations.append_memory_updated_if_has_history(
            role_id,
            action=action,
            memory_id=memory.id,
            category=memory.category,
            text=memory.text,
            pinned=memory.pinned,
            expires_at=memory.expires_at,
        )

    def _invalidate_snapshot(self, role_id: str) -> None:
        """通知聊天协调器立即失效指定角色的内存热窗记忆快照。"""
        if self._on_invalidate_memory_snapshot is not None:
            self._on_invalidate_memory_snapshot(role_id)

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
            if self._wall_clock is not None:
                self.memories.expire_stale_notes(role_id, now=self._wall_now_iso())
            else:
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
        """在角色空闲时校验并新增一条记忆，并在已有历史对话时记录带外新增提醒。"""
        self._require_idle(role_id)
        if self._wall_clock is not None:
            created = self.memories.add(
                role_id,
                text,
                category=category,
                keywords=keywords,
                pinned=pinned,
                expires_at=expires_at,
                ttl_days=ttl_days,
                today_local=self._today_local(),
                now=self._wall_now_iso(),
            )
        else:
            created = self.memories.add(
                role_id,
                text,
                category=category,
                keywords=keywords,
                pinned=pinned,
                expires_at=expires_at,
                ttl_days=ttl_days,
            )
        self._record_memory_update(role_id, action="added", memory=created)
        return created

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
        """在角色空闲时更新指定记忆的文本、分类、关键词、置顶与过期日期；活跃记忆提示词可见字段变化时记录带外 memory_updated。"""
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

        before = self.memories.get_for_role(role_id, memory_id)
        ref_today = self._today_local() if self._wall_clock is not None else None
        ref_now = self._wall_now_iso() if self._wall_clock is not None else None
        if expires_at is _UNSET and ttl_days is _UNSET:
            updated = self.memories.update(
                role_id,
                memory_id,
                text,
                category=category,
                keywords=keywords,
                pinned=pinned,
                today_local=ref_today,
                now=ref_now,
            )
        elif expires_at is not _UNSET and ttl_days is not _UNSET:
            updated = self.memories.update(
                role_id,
                memory_id,
                text,
                category=category,
                keywords=keywords,
                pinned=pinned,
                expires_at=expires_at,
                ttl_days=ttl_days,
                today_local=ref_today,
                now=ref_now,
            )
        elif expires_at is not _UNSET:
            updated = self.memories.update(
                role_id,
                memory_id,
                text,
                category=category,
                keywords=keywords,
                pinned=pinned,
                expires_at=expires_at,
                today_local=ref_today,
                now=ref_now,
            )
        else:
            updated = self.memories.update(
                role_id,
                memory_id,
                text,
                category=category,
                keywords=keywords,
                pinned=pinned,
                ttl_days=ttl_days,
                today_local=ref_today,
                now=ref_now,
            )
        if (
            before is not None
            and before.status == "active"
            and (
                before.category,
                before.text,
                before.pinned,
                before.expires_at,
            )
            != (
                updated.category,
                updated.text,
                updated.pinned,
                updated.expires_at,
            )
        ):
            self._record_memory_update(role_id, action="updated", memory=updated)
        return updated

    def set_pinned(self, role_id: str, memory_id: str, pinned: bool) -> RoleMemory:
        """在角色空闲时切换指定记忆的置顶标记，活跃记忆状态变化时记录带外置顶提醒。"""
        self._require_idle(role_id)
        before = self.memories.get_for_role(role_id, memory_id)
        updated = (
            self.memories.set_pinned(
                role_id, memory_id, pinned, now=self._wall_now_iso()
            )
            if self._wall_clock is not None
            else self.memories.set_pinned(role_id, memory_id, pinned)
        )
        if (
            before is not None
            and before.status == "active"
            and before.pinned != updated.pinned
        ):
            self._record_memory_update(
                role_id,
                action="pinned" if updated.pinned else "unpinned",
                memory=updated,
            )
        return updated

    def archive(self, role_id: str, memory_id: str) -> RoleMemory:
        """在角色空闲时将指定活跃记忆温和转入已归档并记录带外归档提醒。"""
        self._require_idle(role_id)
        archived = (
            self.memories.archive(role_id, memory_id, now=self._wall_now_iso())
            if self._wall_clock is not None
            else self.memories.archive(role_id, memory_id)
        )
        self._record_memory_update(role_id, action="archived", memory=archived)
        return archived

    def restore(self, role_id: str, memory_id: str) -> RoleMemory:
        """在角色空闲时恢复已归档记忆并清理过期截止日期，必要时记录带外恢复提醒。"""
        self._require_idle(role_id)
        before = self.memories.get_for_role(role_id, memory_id)
        if self._wall_clock is not None:
            now_dt = self._wall_now()
            restored = self.memories.restore(
                role_id,
                memory_id,
                today_utc=now_dt.astimezone(UTC).date().isoformat(),
                now=now_dt.astimezone(UTC).isoformat(),
            )
        else:
            restored = self.memories.restore(role_id, memory_id)
        if before is None or before.status != "active":
            self._record_memory_update(role_id, action="restored", memory=restored)
        return restored

    def delete(self, role_id: str, memory_id: str) -> None:
        """在角色空闲时物理删除指定记忆、擦除历史提醒原文并立即失效热窗记忆快照。"""
        self._require_idle(role_id)
        existing = self.memories.get_for_role(role_id, memory_id)
        was_active = existing.status == "active" if existing is not None else True
        canonical_id = existing.id if existing is not None else memory_id
        self.memories.delete(role_id, memory_id)
        try:
            if self.conversations is not None:
                self.conversations.record_memory_deleted_if_has_history(
                    role_id,
                    memory_id=canonical_id,
                    was_active=was_active,
                )
        finally:
            self._invalidate_snapshot(role_id)

    def start_consolidation(self, role_id: str) -> str:
        """校验模型与空闲状态后非阻塞启动异步记忆整理任务，立即返回 run_id。"""
        active_model = (
            self._model_resolver() if self._model_resolver is not None else self.model
        )
        if active_model is None:
            raise ValueError("当前未配置可用模型，无法整理记忆。")
        self._require_idle(role_id)
        run_id = uuid4().hex
        stop = asyncio.Event()
        if self._on_run_started is not None:
            self._on_run_started(role_id, run_id)
        task = asyncio.create_task(
            self._drive_consolidation(role_id, run_id, stop, active_model)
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
        """执行单角色异步整理，释放运行锁后记录零正文轨迹并推送终态与刷新标记。"""
        store = _RoleConsolidationStore(
            self.memories,
            role_id,
            now_iso=self._wall_now_iso if self._wall_clock is not None else None,
        )
        started_at = _utc_now_iso()
        started_perf = perf_counter()
        outcome: MemoryConsolidationOutcome
        trace_fact: MemoryConsolidationRecorded
        memories_changed = False
        try:
            step = await run_memory_consolidation(
                model,
                stop,
                store=store,
                today_local=self._today_local(),
            )
            elapsed_ms = max(0.0, (perf_counter() - started_perf) * 1000.0)
            ended_at = _advance_utc_iso(started_at, elapsed_ms)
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
            written_ids = tuple(dict.fromkeys((*step.created_ids, *step.archived_ids)))
            trace_error: ErrorType | None = step.error_type
            trace_fact = MemoryConsolidationRecorded(
                run_id=run_id,
                trigger="manual",
                outcome=step.status,
                started_at=started_at,
                ended_at=ended_at,
                elapsed_ms=elapsed_ms,
                merged_source_count=step.merged_source_count,
                created_count=step.created_count,
                archived_count=step.archived_count,
                circuit_breaker_tripped=step.circuit_breaker_tripped,
                written_memory_ids=written_ids,
                error_type=trace_error,
                model=step.model,
                input_tokens=step.input_tokens,
                output_tokens=step.output_tokens,
                cached_tokens=step.cached_tokens,
            )
        except asyncio.CancelledError:
            elapsed_ms = max(0.0, (perf_counter() - started_perf) * 1000.0)
            ended_at = _advance_utc_iso(started_at, elapsed_ms)
            outcome = MemoryConsolidationOutcome(
                run_id=run_id,
                role_id=role_id,
                status="cancelled",
                message="记忆整理已取消，未写入任何变更。",
            )
            trace_fact = MemoryConsolidationRecorded(
                run_id=run_id,
                trigger="manual",
                outcome="cancelled",
                started_at=started_at,
                ended_at=ended_at,
                elapsed_ms=elapsed_ms,
                error_type="interrupted",
            )
        except Exception:
            elapsed_ms = max(0.0, (perf_counter() - started_perf) * 1000.0)
            ended_at = _advance_utc_iso(started_at, elapsed_ms)
            outcome = MemoryConsolidationOutcome(
                run_id=run_id,
                role_id=role_id,
                status="error",
                message="记忆整理执行失败，未写入任何变更。",
            )
            trace_fact = MemoryConsolidationRecorded(
                run_id=run_id,
                trigger="manual",
                outcome="error",
                started_at=started_at,
                ended_at=ended_at,
                elapsed_ms=elapsed_ms,
                error_type="unexpected_error",
            )
        finally:
            self._active_by_role.pop(role_id, None)
            self._active_by_run_id.pop(run_id, None)
            if self._on_run_finished is not None:
                try:
                    self._on_run_finished(role_id, run_id)
                except Exception:
                    pass

        if memories_changed:
            self._invalidate_snapshot(role_id)

        if self._on_consolidation_trace is not None:
            try:
                self._on_consolidation_trace(role_id, trace_fact)
            except Exception:
                pass

        if self._on_consolidation is not None:
            try:
                self._on_consolidation(outcome, memories_changed)
            except Exception:
                pass
