"""协调持续角色聊天，负责活动运行、消息持久化、恢复状态与桌面通知。"""

import asyncio
import math
import sqlite3
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic, perf_counter
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict

from virtualmate.agent import (
    AgentEvent,
    ApprovalDetails,
    CompactionPolicy,
    CoreMemoryPolicy,
    ErrorType,
    ImageDescriber,
    InlineUserNotice,
    Memory,
    MemoryConsolidationRecorded,
    MemoryUpdateItem,
    Model,
    PersistenceRecorded,
    RoleProfile,
    RunObserver,
    RunStatus,
    RunTrace,
    RunTrigger,
    Tool,
    ToolResultPruningPolicy,
    TraceCaptureConfig,
    TraceObserver,
    TraceSink,
    default_permission_policy,
    detect_dominant_language,
    estimate_image_tokens,
    estimate_message_token_units,
    estimate_text_tokens,
    extract_user_urls,
    format_language_hint_section,
    format_memory_update_section,
    format_persona_update_section,
    memory_tools,
    resolve_model_context_window,
    select_core_memories,
    tokens_from_units,
)
from virtualmate.conversations import (
    AttachmentStore,
    CompactionEntry,
    ConversationEntry,
    Conversations,
    MessageEntry,
)
from virtualmate.messages import (
    MAX_USER_IMAGES,
    ImageContent,
    TextContent,
    UserContent,
    UserMessage,
)
from virtualmate.role_memory import RoleMemories
from virtualmate.roles import Roles, WorkspaceStore
from virtualmate.settings import AppSettings

from ._approval import _RunApprovalCoordinator
from ._memory_adapters import (
    _latest_user_text,
    _merge_turn_tools,
    _RoleHistoryReaderAdapter,
    _RoleMemoryStoreAdapter,
    _to_agent_memory,
)
from ._observers import _advance_utc_iso, _RunObserverHub, _utc_now_iso
from ._timeline import (
    Recovery,
    _project_runtime_timeline,
    _RuntimeTimelineProjection,
    recovery_for,
)
from ._tool_assembly import (
    analyze_history_security_since_last_user,
    assemble_turn_tools,
)
from ._turn_runner import _ChatTurnRunner, _PreparedTurn
from .memories import MemoryConsolidationOutcome


class ChatOutcome(BaseModel):
    """应用层汇总的运行终态，包含持久化失败、轨迹警告和恢复动作。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    run_id: str
    status: RunStatus
    error: str | None = None
    warning: str | None = None
    recovery: Recovery | None = None


class ChatUpdate(BaseModel):
    """封装单次增量推送给桌面端或订阅方的事件、消息、终态或记忆与整理变更通知。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    role_id: str
    sequence: int
    event: AgentEvent | None = None
    entry: MessageEntry | None = None
    outcome: ChatOutcome | None = None
    memories_changed: bool = False
    consolidation: MemoryConsolidationOutcome | None = None


class ContextStats(BaseModel):
    """汇总角色当前会话上下文窗口、压缩阈值、压缩次数与活跃窗口估算用量。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    model_name: str | None = None
    context_window_tokens: int
    compaction_trigger_tokens: int
    compaction_count: int = 0
    last_compaction_position: int | None = None
    active_estimated_tokens: int = 0


class ChatHistory(BaseModel):
    """封装角色有序历史记录、恢复动作及活动运行与挂起审批详情。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    entries: list[MessageEntry]
    recovery: Recovery | None
    pending_approval: ApprovalDetails | None = None
    active_run_id: str | None = None
    context_stats: ContextStats | None = None


@dataclass
class ActiveRun:
    """记录单个角色正在执行的运行标识、停止信号、异步任务与审批协调器。"""

    run_id: str
    stop: asyncio.Event
    task: asyncio.Task[None]
    approval: _RunApprovalCoordinator


@dataclass(frozen=True)
class ResolvedModelRuntime:
    """封装单次解析得到的模型实例、名称、上下文窗口、裁剪与压缩策略及视觉能力状态。"""

    model: Model
    model_name: str | None
    context_window_tokens: int
    compaction_policy: CompactionPolicy
    vision_enabled: bool = False
    pruning_policy: ToolResultPruningPolicy | None = None
    image_describer: ImageDescriber | None = None


@dataclass(frozen=True)
class _FrozenMemorySnapshot:
    """缓存单角色热窗内冻结的 Tier 1 核心记忆、静态溢出目录与最近完成时间戳。"""

    core_memories: tuple[Memory, ...]
    overflow_memories: tuple[Memory, ...]
    last_used_monotonic: float


_TRACE_WRITE_WARNING = "运行轨迹写入失败，请检查数据目录权限。"

type ObserverFactory = Callable[[str, str, RunTrigger], RunObserver]


class Chat:
    """协调单角色持续聊天：管理活动运行、原子消息持久化、轨迹采集与桌面通知。"""

    def __init__(
        self,
        roles: Roles,
        conversations: Conversations,
        memories: RoleMemories,
        model: Model,
        trace_sink: TraceSink,
        emit: Callable[[ChatUpdate], None],
        *,
        subagent_model: Model | None = None,
        model_name: str | None = None,
        context_window_tokens: int | None = None,
        tools: tuple[Tool, ...] = (),
        settings: AppSettings | None = None,
        project_root: Path | None = None,
        workspaces: WorkspaceStore | None = None,
        capture: TraceCaptureConfig = TraceCaptureConfig(),
        observer_factories: Sequence[ObserverFactory] = (),
        pruning_policy: ToolResultPruningPolicy = ToolResultPruningPolicy(),
        compaction_policy: CompactionPolicy = CompactionPolicy(),
        memory_snapshot_ttl_seconds: float = 300.0,
        clock: Callable[[], float] = monotonic,
        wall_clock: Callable[[], datetime] | None = None,
        vision_enabled: bool = False,
        image_describer: ImageDescriber | None = None,
        runtime_resolver: Callable[[], ResolvedModelRuntime] | None = None,
        attachments: AttachmentStore | None = None,
    ) -> None:
        """接收仓储、模型、可选子代理模型与全局设置、项目根路径、轨迹写入器与通知出口，初始化运行状态。"""
        if (
            isinstance(memory_snapshot_ttl_seconds, bool)
            or not isinstance(memory_snapshot_ttl_seconds, (int, float))
            or math.isnan(memory_snapshot_ttl_seconds)
            or memory_snapshot_ttl_seconds < 0
        ):
            raise ValueError("memory_snapshot_ttl_seconds 必须为非负数值。")
        if context_window_tokens is not None and (
            isinstance(context_window_tokens, bool) or context_window_tokens <= 0
        ):
            raise ValueError("context_window_tokens 必须为正整数。")
        self.roles = roles
        self.conversations = conversations
        self.memories = memories
        self.model = model
        self._subagent_model = subagent_model
        self._model_name = model_name
        self._context_window_tokens = (
            context_window_tokens
            if context_window_tokens is not None
            else resolve_model_context_window(model_name)
        )
        self.tools = tools
        self.settings = settings
        self.project_root = project_root
        self.workspaces = workspaces
        self.trace_sink = trace_sink
        self.capture = capture
        self.observer_factories = tuple(observer_factories)
        self.pruning_policy = pruning_policy
        self.compaction_policy = compaction_policy
        self._memory_snapshot_ttl_seconds = float(memory_snapshot_ttl_seconds)
        self._clock = clock
        self._wall_clock = wall_clock
        self._vision_enabled = vision_enabled
        self._image_describer = image_describer
        self._runtime_resolver = runtime_resolver
        self.attachments = attachments
        self.emit = emit
        self.active: dict[str, ActiveRun] = {}
        self.external_runs: dict[str, str] = {}
        self._frozen_memories: dict[str, _FrozenMemorySnapshot] = {}
        self._close_hooks: list[Callable[[], Awaitable[None]]] = []
        self.recovery: dict[str, Recovery | None] = {}
        self.sequence = 0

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

    @property
    def subagent_model(self) -> Model:
        """返回只读子代理使用的模型实例，未单独指定时默认复用当前解析主模型。"""
        if self._subagent_model is not None:
            return self._subagent_model
        return self._resolve_runtime().model

    @subagent_model.setter
    def subagent_model(self, value: Model | None) -> None:
        """设置或清除独立只读子代理模型覆盖，传 None 时恢复复用主模型。"""
        self._subagent_model = value

    def _resolve_runtime(self) -> ResolvedModelRuntime:
        """解析当前生效的模型运行时配置，未注入动态解析器时包装构造期静态配置。"""
        if self._runtime_resolver is not None:
            return self._runtime_resolver()
        return ResolvedModelRuntime(
            model=self.model,
            model_name=self._model_name,
            context_window_tokens=self._context_window_tokens,
            compaction_policy=self.compaction_policy,
            vision_enabled=self._vision_enabled,
            pruning_policy=self.pruning_policy,
            image_describer=self._image_describer,
        )

    def _build_extra_observers(
        self, run_id: str, role_id: str, trigger: RunTrigger
    ) -> tuple[RunObserver, ...]:
        """按工厂列表创建额外运行订阅者，隔离订阅者初始化异常。"""
        built: list[RunObserver] = []
        for factory in self.observer_factories:
            try:
                built.append(factory(run_id, role_id, trigger))
            except Exception:
                pass
        return tuple(built)

    def has_active_run(self, role_id: str) -> bool:
        """判断指定角色当前是否存在尚未释放的聊天或外部整理运行。"""
        return role_id in self.active or role_id in self.external_runs

    def register_external_run(self, role_id: str, run_id: str) -> None:
        """为外部受控任务（如记忆整理）登记角色级互斥运行锁。"""
        if self.has_active_run(role_id):
            raise ValueError("当前角色正在处理任务，请等待结束。")
        self.external_runs[role_id] = run_id

    def unregister_external_run(self, role_id: str, run_id: str | None = None) -> None:
        """释放外部受控任务持有的角色级互斥运行锁。"""
        if run_id is None or self.external_runs.get(role_id) == run_id:
            self.external_runs.pop(role_id, None)

    def emit_memory_update(
        self,
        role_id: str,
        *,
        memories_changed: bool = True,
        consolidation: MemoryConsolidationOutcome | None = None,
    ) -> None:
        """向订阅方广播指定角色的记忆变更或整理结果增量通知。"""
        self.notify(
            role_id,
            None,
            memories_changed=memories_changed,
            consolidation=consolidation,
        )

    def register_close_hook(self, hook: Callable[[], Awaitable[None]]) -> None:
        """注册在 Chat.close() 退出阶段需一并停止并等待收敛的外部异步清理回调。"""
        self._close_hooks.append(hook)

    def record_consolidation_trace(
        self, role_id: str, fact: MemoryConsolidationRecorded
    ) -> str | None:
        """将独立记忆整理运行组装为 trigger='consolidate' 的零正文 RunTrace 并写入 TraceSink。"""
        hub = _RunObserverHub(
            TraceObserver(
                fact.run_id,
                role_id=role_id,
                trigger="consolidate",
                capture=self.capture,
            ),
            self._build_extra_observers(fact.run_id, role_id, "consolidate"),
        )
        hub.on_memory_consolidation(fact)
        trace = hub.finalize(fact.outcome, error_type=fact.error_type)
        return self.record(trace)

    def invalidate_memory_snapshot(self, role_id: str) -> None:
        """立即失效指定角色的热窗记忆快照，确保下次运行或刷新重读数据库最新记忆。"""
        self._frozen_memories.pop(role_id, None)

    def _load_sliced_memories(
        self, role_id: str
    ) -> tuple[tuple[Memory, ...], tuple[Memory, ...], int]:
        """从数据库读取角色全部活跃记忆并按 Tier 1 预算切出核心区与静态溢出区。"""
        all_active_role_memories = self.memories.list_for_role(role_id, status="active")
        all_agent_memories = tuple(
            _to_agent_memory(memory) for memory in all_active_role_memories
        )
        core_memories, overflow_memories = select_core_memories(
            all_agent_memories, CoreMemoryPolicy()
        )
        return core_memories, overflow_memories, len(all_agent_memories)

    def refresh_memory_snapshot(
        self, role_id: str
    ) -> tuple[tuple[Memory, ...], tuple[Memory, ...]]:
        """重建并更新指定角色的纯内存 Tier 1 热窗记忆快照，供压缩后当轮立即合拢使用。"""
        core_memories, overflow_memories, _ = self._load_sliced_memories(role_id)
        self._frozen_memories[role_id] = _FrozenMemorySnapshot(
            core_memories=core_memories,
            overflow_memories=overflow_memories,
            last_used_monotonic=self._clock(),
        )
        return core_memories, overflow_memories

    def clear_role_state(self, role_id: str) -> None:
        """清理已删除角色在当前进程内缓存的恢复状态、热窗记忆快照与外部运行标记。"""
        self.recovery.pop(role_id, None)
        self.external_runs.pop(role_id, None)
        self._frozen_memories.pop(role_id, None)

    def _build_context_stats(
        self,
        timeline: Sequence[ConversationEntry],
        projection: _RuntimeTimelineProjection,
    ) -> ContextStats:
        """基于完整时间线投影与当前生效运行时模型配置计算上下文统计。"""
        runtime = self._resolve_runtime()
        compactions = [
            entry for entry in timeline if isinstance(entry, CompactionEntry)
        ]
        last_compaction_position = max(
            (entry.position for entry in compactions), default=None
        )
        active_units = sum(
            estimate_message_token_units(message)
            for message in projection.active_history
        )
        summary_tokens = (
            estimate_text_tokens(projection.initial_compaction.summary)
            if projection.initial_compaction is not None
            else 0
        )
        latest_user_image_tokens = 0
        if runtime.vision_enabled:
            latest_user = next(
                (
                    msg
                    for msg in reversed(projection.active_history)
                    if isinstance(msg, UserMessage)
                ),
                None,
            )
            if latest_user is not None:
                latest_user_image_tokens = sum(
                    estimate_image_tokens(block.width, block.height)
                    for block in latest_user.content
                    if isinstance(block, ImageContent)
                )
        active_estimated_tokens = (
            tokens_from_units(active_units) + summary_tokens + latest_user_image_tokens
        )
        return ContextStats(
            model_name=runtime.model_name,
            context_window_tokens=runtime.context_window_tokens,
            compaction_trigger_tokens=runtime.compaction_policy.trigger_tokens,
            compaction_count=len(compactions),
            last_compaction_position=last_compaction_position,
            active_estimated_tokens=active_estimated_tokens,
        )

    def context_stats(self, role_id: str) -> ContextStats:
        """读取指定角色当前会话的上下文窗口用量、压缩阈值与生效模型名称。"""
        self.roles.get(role_id)
        timeline = self.conversations.timeline_for_role(role_id)
        projection = _project_runtime_timeline(timeline)
        return self._build_context_stats(timeline, projection)

    def history(self, role_id: str) -> ChatHistory:
        """校验角色并读取有序历史、恢复状态、活动运行、挂起审批详情及上下文用量统计。"""
        self.roles.get(role_id)
        timeline = self.conversations.timeline_for_role(role_id)
        entries = [entry for entry in timeline if isinstance(entry, MessageEntry)]
        latest = entries[-1].message if entries else None
        run = self.active.get(role_id)
        projection = _project_runtime_timeline(timeline)
        return ChatHistory(
            entries=entries,
            recovery=self.recovery.get(role_id, recovery_for(latest)),
            pending_approval=run.approval.pending_details()
            if run is not None
            else None,
            active_run_id=run.run_id if run is not None else None,
            context_stats=self._build_context_stats(timeline, projection),
        )

    def pending_approvals(self) -> dict[str, ApprovalDetails]:
        """返回当前所有处于挂起审批状态的角色详情映射（以 role_id 为键）。"""
        pending: dict[str, ApprovalDetails] = {}
        for role_id, run in self.active.items():
            details = run.approval.pending_details()
            if details is not None:
                pending[role_id] = details
        return pending

    def send(
        self,
        role_id: str,
        text: str = "",
        *,
        images: Sequence[tuple[str, str]] = (),
    ) -> str:
        """向指定角色发送文本或图片消息并启动异步运行（images 为 (data_base64, label) 序列）。"""
        return self.start(role_id, text=text, images=images)

    def start(
        self,
        role_id: str,
        *,
        text: str | None = None,
        images: Sequence[tuple[str, str]] = (),
        recovery: Recovery | None = None,
    ) -> str:
        """为角色启动一次运行：预检视觉与附件能力、惰性过期便签、入库输入并注入四枚记忆工具。"""
        if role_id in self.active:
            raise ValueError("当前角色仍在回复，请等待结束。")
        if role_id in self.external_runs:
            raise ValueError("当前角色正在整理记忆，请等待结束。")
        role = self.roles.get(role_id)
        runtime = self._resolve_runtime()
        has_images = len(images) > 0
        if has_images:
            if recovery is not None:
                raise ValueError("恢复历史回复时不能同时发送新图片。")
            if len(images) > MAX_USER_IMAGES:
                raise ValueError(f"单条消息最多只能发送 {MAX_USER_IMAGES} 张图片。")
            if not runtime.vision_enabled and runtime.image_describer is None:
                raise ValueError(
                    "当前聊天模型未开启视觉能力，且未选择独立识图模型；请先在「全局设置 → 模型」开启视觉支持，或在聊天底栏选择识图模型。"
                )
            if self.attachments is None:
                raise ValueError("未配置图片附件存储。")
        resolved_pruning_policy = (
            runtime.pruning_policy
            if runtime.pruning_policy is not None
            else ToolResultPruningPolicy.for_context_window(
                runtime.context_window_tokens
            )
        )
        resolved_subagent_model = (
            self._subagent_model if self._subagent_model is not None else runtime.model
        )
        expired_ids = (
            self.memories.expire_stale_notes(role_id, now=self._wall_now_iso())
            if self._wall_clock is not None
            else self.memories.expire_stale_notes(role_id)
        )
        if expired_ids:
            self.emit_memory_update(role_id, memories_changed=True)
        timeline = self.conversations.timeline_for_role(role_id)
        projection = _project_runtime_timeline(timeline)
        history = projection.active_history
        has_pending_persona_edit = (
            projection.persona_update is not None
            and projection.persona_update.target_message_id is None
        )
        snapshot = self._frozen_memories.get(role_id)
        hit_frozen_snapshot = (
            bool(projection.full_history)
            and snapshot is not None
            and not has_pending_persona_edit
            and (self._clock() - snapshot.last_used_monotonic)
            <= self._memory_snapshot_ttl_seconds
        )
        if hit_frozen_snapshot:
            assert snapshot is not None
            core_memories = snapshot.core_memories
            overflow_memories = snapshot.overflow_memories
            active_memory_total = len(
                self.memories.list_for_role(role_id, status="active")
            )
        else:
            core_memories, overflow_memories, active_memory_total = (
                self._load_sliced_memories(role_id)
            )
        available = self.recovery.get(
            role_id,
            recovery_for(
                projection.full_history[-1] if projection.full_history else None
            ),
        )
        if text is not None or has_images:
            trigger: RunTrigger = "send"
        elif recovery is not None and recovery == available:
            trigger = recovery
        else:
            raise ValueError("当前聊天没有可继续或重试的回复。")

        run_id = uuid4().hex
        started_at = _utc_now_iso()
        started_perf = perf_counter()
        user_entry = None
        conversation_id: str | None = None
        saved_images: list[ImageContent] = []
        if has_images:
            assert self.attachments is not None
            try:
                for encoded, label in images:
                    saved_images.append(
                        self.attachments.save_base64(encoded, label=label)
                    )
            except BaseException:
                for saved_img in saved_images:
                    self.attachments.delete_best_effort(saved_img.filename)
                raise
        try:
            conversation = self.conversations.for_role(role_id)
            conversation_id = conversation.id
            if text is not None or saved_images:
                user_blocks: list[UserContent] = []
                if text is not None and (text.strip() or not saved_images):
                    user_blocks.append(TextContent(text=text))
                user_blocks.extend(saved_images)
                user = UserMessage(message_id=uuid4().hex, content=tuple(user_blocks))
                user_entry = self.conversations.append(conversation.id, user)
                history = (*history, user)
        except (sqlite3.Error, ValueError) as exc:
            if saved_images and self.attachments is not None:
                for saved_img in saved_images:
                    self.attachments.delete_best_effort(saved_img.filename)
            elapsed_ms = max(0.0, (perf_counter() - started_perf) * 1000.0)
            error_type: ErrorType = (
                "validation_error" if isinstance(exc, ValueError) else "storage_error"
            )
            failed_hub = _RunObserverHub(
                TraceObserver(
                    run_id,
                    role_id=role_id,
                    conversation_id=conversation_id,
                    trigger=trigger,
                    capture=self.capture,
                ),
                self._build_extra_observers(run_id, role_id, trigger),
            )
            failed_hub.on_persistence(
                PersistenceRecorded(
                    operation="user_persistence",
                    status="error",
                    started_at=started_at,
                    ended_at=_advance_utc_iso(started_at, elapsed_ms),
                    elapsed_ms=elapsed_ms,
                    saved_message_ids=(),
                    error_type=error_type,
                    persistence_kind="user_message",
                )
            )
            self.record(
                failed_hub.finalize(
                    "error",
                    stop_reason="persistence_error",
                    error_type=error_type,
                )
            )
            raise

        if not hit_frozen_snapshot:
            self._frozen_memories[role_id] = _FrozenMemorySnapshot(
                core_memories=core_memories,
                overflow_memories=overflow_memories,
                last_used_monotonic=self._clock(),
            )

        hub = _RunObserverHub(
            TraceObserver(
                run_id,
                role_id=role_id,
                conversation_id=conversation.id,
                trigger=trigger,
                capture=self.capture,
            ),
            self._build_extra_observers(run_id, role_id, trigger),
        )
        if user_entry is not None:
            elapsed_ms = max(0.0, (perf_counter() - started_perf) * 1000.0)
            hub.on_persistence(
                PersistenceRecorded(
                    operation="user_persistence",
                    status="ok",
                    started_at=started_at,
                    ended_at=_advance_utc_iso(started_at, elapsed_ms),
                    elapsed_ms=elapsed_ms,
                    saved_message_ids=(user_entry.message.message_id,),
                    persistence_kind="user_message",
                )
            )

        recalled_memories: tuple[Memory, ...] = ()
        if overflow_memories or active_memory_total > len(core_memories):
            latest_user = text if text is not None else _latest_user_text(history)
            if latest_user and latest_user.strip():
                excluded_ids = tuple(
                    dict.fromkeys(
                        [
                            *(memory.id for memory in core_memories),
                            *(
                                mem_entry.memory_id
                                for group in projection.memory_updates
                                for mem_entry in group.entries
                            ),
                        ]
                    )
                )
                recalled_rows = (
                    self.memories.recall_overflow(
                        role_id,
                        latest_user,
                        exclude_ids=excluded_ids,
                        limit=5,
                        now=self._wall_now_iso(),
                    )
                    if self._wall_clock is not None
                    else self.memories.recall_overflow(
                        role_id,
                        latest_user,
                        exclude_ids=excluded_ids,
                        limit=5,
                    )
                )
                recalled_memories = tuple(
                    _to_agent_memory(row) for row in recalled_rows
                )

        fallback_target_id: str | None = (
            user_entry.message.message_id if user_entry is not None else None
        )
        if fallback_target_id is None:
            for message in reversed(history):
                if isinstance(message, UserMessage):
                    fallback_target_id = message.message_id
                    break

        inline_notices_list: list[InlineUserNotice] = []
        if projection.persona_update is not None:
            target_id = (
                projection.persona_update.target_message_id or fallback_target_id
            )
            if target_id is not None:
                notice_text = format_persona_update_section(
                    changed_fields=projection.persona_update.changed_fields,
                    name=projection.persona_update.name,
                    relationship=projection.persona_update.relationship,
                )
                if notice_text is not None:
                    inline_notices_list.append(
                        InlineUserNotice(
                            target_message_id=target_id, content=notice_text
                        )
                    )

        for group in projection.memory_updates:
            target_id = group.target_message_id or fallback_target_id
            if target_id is None:
                continue
            items = tuple(
                MemoryUpdateItem(
                    memory_id=mem_entry.memory_id,
                    action=mem_entry.action,
                    category=mem_entry.category,
                    text=mem_entry.text,
                    pinned=bool(mem_entry.pinned),
                    expires_at=mem_entry.expires_at,
                )
                for mem_entry in group.entries
            )
            notice_text = format_memory_update_section(items)
            if notice_text is not None:
                inline_notices_list.append(
                    InlineUserNotice(target_message_id=target_id, content=notice_text)
                )

        latest_user_for_lang = text if text is not None else _latest_user_text(history)
        if fallback_target_id is not None and latest_user_for_lang:
            lang_hint = format_language_hint_section(
                detect_dominant_language(latest_user_for_lang)
            )
            if lang_hint is not None:
                inline_notices_list.append(
                    InlineUserNotice(
                        target_message_id=fallback_target_id, content=lang_hint
                    )
                )

        entry_ids_by_message_id: dict[str, str] = {
            entry.message.message_id: entry.entry_id
            for entry in timeline
            if isinstance(entry, MessageEntry)
        }
        if user_entry is not None:
            entry_ids_by_message_id[user_entry.message.message_id] = user_entry.entry_id

        default_source_entry_id: str | None = (
            user_entry.entry_id if user_entry is not None else None
        )
        if default_source_entry_id is None:
            for entry in reversed(timeline):
                if isinstance(entry, MessageEntry) and isinstance(
                    entry.message, UserMessage
                ):
                    default_source_entry_id = entry.entry_id
                    break

        current_turn_position: int | None = (
            user_entry.position if user_entry is not None else None
        )
        if current_turn_position is None:
            for entry in reversed(timeline):
                if isinstance(entry, MessageEntry) and isinstance(
                    entry.message, UserMessage
                ):
                    current_turn_position = entry.position
                    break

        today_local = self._today_local()
        memory_store = _RoleMemoryStoreAdapter(
            self.memories,
            role_id,
            default_source_entry_id=default_source_entry_id,
            today_local=today_local,
            now_iso=self._wall_now_iso if self._wall_clock is not None else None,
            on_mutated=lambda: self.emit_memory_update(role_id, memories_changed=True),
        )
        history_reader = _RoleHistoryReaderAdapter(
            self.conversations,
            role_id,
            before_position=current_turn_position,
        )
        latest_user_prompt = text if text is not None else _latest_user_text(history)
        if self.settings is not None:
            assembled = assemble_turn_tools(
                global_settings=self.settings.get(),
                project_root=self.project_root,
                role_id=role_id,
                role_workspace_dir=role.workspace_dir,
                workspaces=self.workspaces,
                memory_store=memory_store,
                history_reader=history_reader,
                history=history,
                latest_user_text=latest_user_prompt,
                extra_tools=self.tools,
                subagent_model=resolved_subagent_model,
                on_subagent=hub.on_subagent,
                trace_capture=self.capture,
                wall_clock=self._wall_now if self._wall_clock is not None else None,
                vision_enabled=runtime.vision_enabled,
                image_describer=runtime.image_describer,
            )
            turn_tools = assembled.tools
            policy = assembled.policy
            initial_tainted = assembled.initial_tainted
            initial_local_tainted = assembled.initial_local_tainted
            initial_search_result_urls = assembled.initial_search_result_urls
        else:
            turn_tools = _merge_turn_tools(
                self.tools, memory_tools(memory_store, history_reader)
            )
            user_urls = (
                extract_user_urls(latest_user_prompt)
                if latest_user_prompt
                else frozenset()
            )
            policy = default_permission_policy(turn_tools, user_provided_urls=user_urls)
            initial_tainted, initial_local_tainted, initial_search_result_urls = (
                analyze_history_security_since_last_user(history)
            )
        approval = _RunApprovalCoordinator()

        prepared = _PreparedTurn(
            role_id=role_id,
            profile=RoleProfile(
                name=role.name,
                soul=role.soul,
                relationship=role.relationship,
                example_dialogue=role.example_dialogue,
            ),
            model=runtime.model,
            pruning_policy=resolved_pruning_policy,
            compaction_policy=runtime.compaction_policy,
            history=history,
            already_pruned_ids=projection.already_pruned_ids,
            allow_usage_anchor=projection.allow_usage_anchor,
            initial_compaction=projection.initial_compaction,
            memories=core_memories,
            overflow_memories=overflow_memories,
            recalled_memories=recalled_memories,
            inline_notices=tuple(inline_notices_list),
            active_memory_total=active_memory_total,
            expired_note_count=len(expired_ids),
            memory_store=memory_store,
            today_local=today_local,
            entry_ids_by_message_id=entry_ids_by_message_id,
            turn_tools=turn_tools,
            policy=policy,
            approval_gate=approval,
            initial_tainted=initial_tainted,
            initial_local_tainted=initial_local_tainted,
            initial_search_result_urls=initial_search_result_urls,
            conversation_id=conversation.id,
            user_entry=user_entry,
            hub=hub,
            run_id=run_id,
            stop=asyncio.Event(),
            vision_enabled=runtime.vision_enabled,
            image_describer=runtime.image_describer,
            attachments=self.attachments,
        )
        task = asyncio.create_task(self.drive(prepared))
        self.active[role_id] = ActiveRun(run_id, prepared.stop, task, approval)
        return run_id

    def resolve_approval(
        self,
        role_id: str,
        run_id: str,
        approval_id: str,
        decision: Literal["approved", "rejected"],
        reason: str | None = None,
    ) -> None:
        """校验活动运行与挂起审批标识并提交人工审批裁决。"""
        if decision not in ("approved", "rejected"):
            raise ValueError("审批决策仅支持 approved 或 rejected。")
        run = self.active.get(role_id)
        if run is None or run.run_id != run_id:
            raise ValueError("目标运行已结束或不存在，无法提交审批裁决。")
        run.approval.resolve(approval_id, decision, reason)

    def stop(self, run_id: str) -> None:
        """向匹配运行标识的活动任务发出停止信号并唤醒挂起审批，终态由运行任务发布。"""
        for run in self.active.values():
            if run.run_id == run_id:
                run.stop.set()
                run.approval.interrupt()
                return

    async def close(self) -> None:
        """通知所有活动聊天运行与已注册外部任务停止，并等待任务处理完已接收内容。"""
        runs = tuple(self.active.values())
        for run in runs:
            run.stop.set()
            run.approval.interrupt()
        await asyncio.gather(*(run.task for run in runs))
        hooks = tuple(self._close_hooks)
        if hooks:
            await asyncio.gather(*(hook() for hook in hooks), return_exceptions=True)

    async def drive(self, prepared: _PreparedTurn) -> None:
        """驱动单次运行执行器，刷新成功轮次热窗时钟、清理活动运行态并推送最终 ChatOutcome。"""
        try:
            outcome = await _ChatTurnRunner(self, prepared).run()
            self.recovery[prepared.role_id] = outcome.recovery
            if outcome.status == "ok" and prepared.role_id in self._frozen_memories:
                snapshot = self._frozen_memories[prepared.role_id]
                self._frozen_memories[prepared.role_id] = _FrozenMemorySnapshot(
                    core_memories=snapshot.core_memories,
                    overflow_memories=snapshot.overflow_memories,
                    last_used_monotonic=self._clock(),
                )
        finally:
            self.active.pop(prepared.role_id, None)

        self.notify(
            prepared.role_id,
            outcome.ending,
            outcome=ChatOutcome(
                run_id=prepared.run_id,
                status=outcome.status,
                error=outcome.error,
                warning=outcome.warning,
                recovery=outcome.recovery,
            ),
        )

    def notify(
        self,
        role_id: str,
        event: AgentEvent | None,
        *,
        entry: MessageEntry | None = None,
        outcome: ChatOutcome | None = None,
        memories_changed: bool = False,
        consolidation: MemoryConsolidationOutcome | None = None,
    ) -> None:
        """为事件分配全局递增序号，隔离通知消费方的异常。"""
        self.sequence += 1
        try:
            self.emit(
                ChatUpdate(
                    role_id=role_id,
                    sequence=self.sequence,
                    event=event,
                    entry=entry,
                    outcome=outcome,
                    memories_changed=memories_changed,
                    consolidation=consolidation,
                )
            )
        except Exception:
            # A detached consumer must not interrupt the model or the database commit.
            pass

    def record(self, trace: RunTrace) -> str | None:
        """将完整运行轨迹写入 TraceSink，写入失败时返回可展示的非致命警告。"""
        try:
            self.trace_sink.record(trace)
        except (sqlite3.Error, OSError, ValueError):
            return _TRACE_WRITE_WARNING
        return None
