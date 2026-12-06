"""协调持续角色聊天，负责活动运行、消息持久化、恢复状态与桌面通知。"""

import asyncio
import json
import math
import sqlite3
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic, perf_counter
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, JsonValue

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
    check_url_ssrf_precheck,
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
    SystemEventEntry,
    SystemEventItem,
    SystemEventTrust,
)
from virtualmate.inbox import EventInbox, InboxEvent
from virtualmate.messages import (
    MAX_USER_IMAGES,
    ContextMessage,
    ImageContent,
    SystemEventMessage,
    TextContent,
    UserContent,
    UserMessage,
)
from virtualmate.role_memory import RoleMemories
from virtualmate.roles import Role, Roles, WorkspaceStore
from virtualmate.settings import AppSettings
from virtualmate.tasks import BackgroundTaskView

from ._approval import _RunApprovalCoordinator
from ._memory_adapters import (
    _latest_user_text,
    _merge_turn_tools,
    _RoleHistoryReaderAdapter,
    _RoleMemoryStoreAdapter,
    _to_agent_memory,
)
from ._observers import _advance_utc_iso, _RunObserverHub, _utc_now_iso
from ._tasks import BackgroundTaskCoordinator
from ._timeline import (
    Recovery,
    _project_runtime_timeline,
    _project_system_event_message,
    _RuntimeTimelineProjection,
    recovery_for_timeline,
)
from ._tool_assembly import (
    analyze_history_security_since_last_user,
    assemble_turn_tools,
)
from ._turn_runner import _ChatTurnRunner, _PreparedTurn
from .memories import MemoryConsolidationOutcome

MAX_PENDING_INPUTS_PER_ROLE = 10
DEFAULT_WAKEUP_MAX_MODEL_REQUESTS = 24

type PendingInputMode = Literal["steer", "queue"]


class PendingInputView(BaseModel):
    """表示尚未送入模型轮次的内存待发用户输入条目视图。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    id: str
    text: str
    mode: PendingInputMode
    created_at: str


class PendingInputsState(BaseModel):
    """表示单个角色当前内存中待发输入列表及其因停止或失败而暂停的状态。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    items: list[PendingInputView] = Field(default_factory=list)
    paused: bool = False


class EnqueueInputResult(BaseModel):
    """封装待发输入入队或恢复操作结果：立即启动新运行或留在内存待发队列。"""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    kind: Literal["started", "enqueued"]
    run_id: str | None = None
    item: PendingInputView | None = None
    pending_inputs: PendingInputsState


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
    task: BackgroundTaskView | None = None
    pending_inputs: PendingInputsState | None = None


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
    background_tasks: list[BackgroundTaskView] = Field(default_factory=list)
    pending_inputs: PendingInputsState = Field(default_factory=PendingInputsState)


@dataclass
class _PendingInputRecord:
    """记录仅存于当前进程内存的单条待发用户输入及其模式与创建时间。"""

    id: str
    text: str
    mode: PendingInputMode
    created_at: str

    def to_view(self) -> PendingInputView:
        """投影为冻结的 PendingInputView 视图模型。"""
        return PendingInputView(
            id=self.id,
            text=self.text,
            mode=self.mode,
            created_at=self.created_at,
        )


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


def _extract_inbox_event_summary(event: InboxEvent) -> str:
    """从收件箱事件载荷中提取非空白摘要文本，缺失时回退为事件种类标识。"""
    try:
        parsed = json.loads(event.payload_json)
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, dict):
        summary = parsed.get("summary")
        if isinstance(summary, str) and summary.strip():
            return summary.strip()
    return event.kind


def _effective_system_event_trust(claimed: Sequence[InboxEvent]) -> SystemEventTrust:
    """按 external > workspace > trusted 单调优先级聚合整批事件的等效信任等级。"""
    if any(event.trust == "external" for event in claimed):
        return "external"
    if any(event.trust == "workspace" for event in claimed):
        return "workspace"
    return "trusted"


def _to_system_event_items(
    claimed: Sequence[InboxEvent],
) -> tuple[tuple[SystemEventItem, ...], SystemEventTrust]:
    """将已认领的收件箱事件序列投影为 SystemEventItem 元组及聚合信任等级。"""
    items = tuple(
        SystemEventItem(
            event_id=event.id,
            source=event.source,
            kind=event.kind,
            trust=event.trust,
            summary=_extract_inbox_event_summary(event),
            task_id=event.task_id,
            payload_json=event.payload_json,
            created_at=event.created_at,
        )
        for event in claimed
    )
    return items, _effective_system_event_trust(claimed)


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
        task_coordinator: BackgroundTaskCoordinator | None = None,
        inbox: EventInbox | None = None,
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
        self.task_coordinator = task_coordinator
        self.inbox = (
            inbox
            if inbox is not None
            else (
                EventInbox(conversations.connection)
                if task_coordinator is not None
                else None
            )
        )
        self.emit = emit
        self.active: dict[str, ActiveRun] = {}
        self.external_runs: dict[str, str] = {}
        self._frozen_memories: dict[str, _FrozenMemorySnapshot] = {}
        self._close_hooks: list[Callable[[], Awaitable[None]]] = []
        self._closing = False
        self._wakeup_scheduled: set[str] = set()
        self._wakeup_handles: dict[str, asyncio.Handle] = {}
        self._pending_inputs: dict[str, list[_PendingInputRecord]] = {}
        self._pending_paused: set[str] = set()
        self.recovery: dict[str, Recovery | None] = {}
        self.sequence = 0
        if (
            self.task_coordinator is not None
            and not self.task_coordinator.has_wakeup_callback
        ):
            self.task_coordinator.set_wakeup_callback(self.schedule_wakeup)
        if (
            self.task_coordinator is not None
            and not self.task_coordinator.has_task_callback
        ):
            self.task_coordinator.set_task_callback(self.emit_task)
        if (
            self.task_coordinator is not None
            and not self.task_coordinator.has_trace_callback
        ):
            self.task_coordinator.set_trace_callback(self._record_background_trace)

    def _record_background_trace(self, trace: RunTrace) -> None:
        """尽力将后台异步子代理产出的独立 RunTrace 写入轨迹存储，不抛出异常。"""
        self.record(trace)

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
        """释放外部受控任务持有的角色级互斥运行锁，并在存在待处理收件箱事件时调度唤醒。"""
        if run_id is None or self.external_runs.get(role_id) == run_id:
            self.external_runs.pop(role_id, None)
            self.schedule_wakeup(role_id)

    def pending_inputs_state(self, role_id: str) -> PendingInputsState:
        """返回指定角色当前内存待发队列与暂停状态快照。"""
        records = self._pending_inputs.get(role_id, ())
        return PendingInputsState(
            items=[record.to_view() for record in records],
            paused=role_id in self._pending_paused and bool(records),
        )

    def emit_pending_inputs(self, role_id: str) -> None:
        """向订阅方广播指定角色最新的内存待发队列状态快照。"""
        self.notify(role_id, None, pending_inputs=self.pending_inputs_state(role_id))

    def has_steering_inputs(self, role_id: str) -> bool:
        """判断指定角色当前是否存在未暂停的 steer 待发输入。"""
        if role_id in self._pending_paused:
            return False
        records = self._pending_inputs.get(role_id)
        if not records:
            return False
        return any(record.mode == "steer" for record in records)

    def pop_steering_inputs(self, role_id: str) -> tuple[str, ...]:
        """原子取出指定角色全部未暂停的 steer 待发输入文本序列，保留 queue 条目。"""
        if role_id in self._pending_paused:
            return ()
        records = self._pending_inputs.get(role_id)
        if not records:
            return ()
        steer_texts = tuple(record.text for record in records if record.mode == "steer")
        if not steer_texts:
            return ()
        remaining = [record for record in records if record.mode != "steer"]
        if remaining:
            self._pending_inputs[role_id] = remaining
        else:
            self._pending_inputs.pop(role_id, None)
            self._pending_paused.discard(role_id)
        return steer_texts

    def _resolve_max_model_requests(self, trigger: RunTrigger) -> int | None:
        """解析单次运行模型请求轮次上限：交互对话遵循全局设置，唤醒运行上限封顶 24 轮。"""
        configured = (
            self.settings.get().max_model_requests
            if self.settings is not None
            else None
        )
        if trigger == "wakeup":
            if configured is not None:
                return min(configured, DEFAULT_WAKEUP_MAX_MODEL_REQUESTS)
            return DEFAULT_WAKEUP_MAX_MODEL_REQUESTS
        return configured

    def schedule_wakeup(self, role_id: str) -> None:
        """兼容入口：委托统一串行调度器检查待发用户输入或待消费收件箱事件。"""
        self._schedule_drain(role_id)

    def _schedule_drain(self, role_id: str) -> None:
        """在角色空闲且存在未暂停的待发用户输入或收件箱事件时排程单次串行检查。"""
        if (
            self._closing
            or self.has_active_run(role_id)
            or role_id in self._wakeup_scheduled
        ):
            return
        is_paused = role_id in self._pending_paused
        has_pending_user = not is_paused and bool(self._pending_inputs.get(role_id))
        has_pending_inbox = False
        if not is_paused and self.inbox is not None:
            try:
                has_pending_inbox = self.inbox.has_pending(role_id)
            except sqlite3.Error:
                has_pending_inbox = False
        if not has_pending_user and not has_pending_inbox:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        self._wakeup_scheduled.add(role_id)

        def _run_scheduled_drain() -> None:
            """执行一次合并后的待发队列与收件箱串行调度检查。"""
            self._wakeup_handles.pop(role_id, None)
            self._wakeup_scheduled.discard(role_id)
            if self._closing:
                return
            with suppress(Exception):
                self._drain_next_user_or_inbox(role_id)

        self._wakeup_handles[role_id] = loop.call_soon(_run_scheduled_drain)

    def _drain_next_user_or_inbox(self, role_id: str) -> str | None:
        """在无 await 临界区内按 steer 整批 > queue 单条 > inbox 唤醒优先级启动下一轮。"""
        if self._closing or self.has_active_run(role_id):
            return None
        if role_id not in self._pending_paused:
            records = self._pending_inputs.get(role_id)
            if records:
                steer_records = [item for item in records if item.mode == "steer"]
                if steer_records:
                    remaining = [item for item in records if item.mode != "steer"]
                    if remaining:
                        self._pending_inputs[role_id] = remaining
                    else:
                        self._pending_inputs.pop(role_id, None)
                    self.emit_pending_inputs(role_id)
                    return self._start_user_texts(
                        role_id, tuple(item.text for item in steer_records)
                    )
                next_item = records.pop(0)
                if not records:
                    self._pending_inputs.pop(role_id, None)
                self.emit_pending_inputs(role_id)
                return self._start_user_texts(role_id, (next_item.text,))
        if (
            role_id not in self._pending_paused
            and self.inbox is not None
            and self.inbox.has_pending(role_id)
        ):
            return self._start_wakeup_run(role_id)
        return None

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
        """清理已删除角色在当前进程内缓存的恢复状态、热窗记忆快照、待发队列与调度句柄。"""
        self.recovery.pop(role_id, None)
        self.external_runs.pop(role_id, None)
        self._frozen_memories.pop(role_id, None)
        self._pending_inputs.pop(role_id, None)
        self._pending_paused.discard(role_id)
        handle = self._wakeup_handles.pop(role_id, None)
        if handle is not None:
            handle.cancel()
        self._wakeup_scheduled.discard(role_id)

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
        run = self.active.get(role_id)
        projection = _project_runtime_timeline(timeline)
        return ChatHistory(
            entries=entries,
            recovery=self.recovery.get(role_id, recovery_for_timeline(timeline)),
            pending_approval=run.approval.pending_details()
            if run is not None
            else None,
            active_run_id=run.run_id if run is not None else None,
            context_stats=self._build_context_stats(timeline, projection),
            background_tasks=(
                list(self.task_coordinator.list_views_for_role(role_id))
                if self.task_coordinator is not None
                else []
            ),
            pending_inputs=self.pending_inputs_state(role_id),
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

    def _auto_reject_pending_approval_for_steer(self, role_id: str) -> None:
        """在向活动运行发送转向消息时自动拒绝当前挂起审批以解除阻塞。"""
        run = self.active.get(role_id)
        if run is None:
            return
        details = run.approval.pending_details()
        if details is not None:
            with suppress(ValueError):
                run.approval.resolve(
                    details.approval_id,
                    "rejected",
                    reason="用户已发送转向消息",
                )

    def enqueue_input(
        self,
        role_id: str,
        text: str,
        *,
        mode: PendingInputMode = "queue",
    ) -> EnqueueInputResult:
        """向指定角色提交消息：空闲时立即启动运行，运行中或整理记忆时按模式入内存待发队列。"""
        self.roles.get(role_id)
        if not text.strip():
            raise ValueError("请输入消息。")
        if mode not in ("steer", "queue"):
            raise ValueError("待发输入模式仅支持 steer 或 queue。")

        if not self.has_active_run(role_id) and role_id not in self._pending_paused:
            run_id = self.start(role_id, text=text)
            return EnqueueInputResult(
                kind="started",
                run_id=run_id,
                pending_inputs=self.pending_inputs_state(role_id),
            )

        if role_id in self.external_runs and role_id not in self.active:
            if mode == "steer":
                raise ValueError("当前角色正在整理记忆，无法转向；请改为排队发送。")

        records = self._pending_inputs.setdefault(role_id, [])
        if len(records) >= MAX_PENDING_INPUTS_PER_ROLE:
            raise ValueError(
                f"当前最多可排队 {MAX_PENDING_INPUTS_PER_ROLE} 条待发消息。"
            )
        record = _PendingInputRecord(
            id=uuid4().hex,
            text=text,
            mode=mode,
            created_at=self._wall_now_iso(),
        )
        records.append(record)
        if mode == "steer" and role_id in self.active:
            self._pending_paused.discard(role_id)
        self.emit_pending_inputs(role_id)
        if mode == "steer" and role_id in self.active:
            self._auto_reject_pending_approval_for_steer(role_id)
        return EnqueueInputResult(
            kind="enqueued",
            item=record.to_view(),
            pending_inputs=self.pending_inputs_state(role_id),
        )

    def update_pending_input(
        self,
        role_id: str,
        input_id: str,
        *,
        text: str | None = None,
        mode: PendingInputMode | None = None,
    ) -> PendingInputsState:
        """就地更新指定角色内存待发消息的文本或模式，切换到 steer 时必要时自动拒绝挂起审批。"""
        self.roles.get(role_id)
        records = self._pending_inputs.get(role_id, [])
        target = next((item for item in records if item.id == input_id), None)
        if target is None:
            raise ValueError("未找到对应的待发消息。")
        if text is not None and not text.strip():
            raise ValueError("请输入消息。")
        if mode is not None and mode not in ("steer", "queue"):
            raise ValueError("待发输入模式仅支持 steer 或 queue。")
        if (
            mode == "steer"
            and role_id in self.external_runs
            and role_id not in self.active
        ):
            raise ValueError("当前角色正在整理记忆，无法转向；请改为排队发送。")
        if text is not None:
            target.text = text
        if mode is not None:
            target.mode = mode
        if mode == "steer" and role_id in self.active:
            self._pending_paused.discard(role_id)
        self.emit_pending_inputs(role_id)
        if mode == "steer" and role_id in self.active:
            self._auto_reject_pending_approval_for_steer(role_id)
        return self.pending_inputs_state(role_id)

    def remove_pending_input(
        self, role_id: str, input_id: str | None = None
    ) -> PendingInputsState:
        """从指定角色内存待发队列移除单条或全部条目；队列清空时同步解除暂停状态。"""
        self.roles.get(role_id)
        if input_id is None:
            self._pending_inputs.pop(role_id, None)
            self._pending_paused.discard(role_id)
            self.emit_pending_inputs(role_id)
            return self.pending_inputs_state(role_id)
        records = self._pending_inputs.get(role_id, [])
        index = next(
            (idx for idx, item in enumerate(records) if item.id == input_id), None
        )
        if index is None:
            raise ValueError("未找到对应的待发消息。")
        records.pop(index)
        if not records:
            self._pending_inputs.pop(role_id, None)
            self._pending_paused.discard(role_id)
        self.emit_pending_inputs(role_id)
        return self.pending_inputs_state(role_id)

    def resume_pending_inputs(self, role_id: str) -> EnqueueInputResult:
        """清除指定角色的待发队列暂停标记，并在角色空闲时立即按统一优先级恢复调度。"""
        self.roles.get(role_id)
        self._pending_paused.discard(role_id)
        self.emit_pending_inputs(role_id)
        run_id: str | None = None
        if not self._closing and not self.has_active_run(role_id):
            run_id = self._drain_next_user_or_inbox(role_id)
        return EnqueueInputResult(
            kind="started" if run_id is not None else "enqueued",
            run_id=run_id,
            pending_inputs=self.pending_inputs_state(role_id),
        )

    def _load_turn_memory_state(
        self,
        role_id: str,
        projection: _RuntimeTimelineProjection,
    ) -> tuple[tuple[Memory, ...], tuple[Memory, ...], int, bool]:
        """读取或复用热窗内冻结的 Tier 1 核心记忆与静态溢出目录快照。"""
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
            active_memory_total = len(
                self.memories.list_for_role(role_id, status="active")
            )
            return (
                snapshot.core_memories,
                snapshot.overflow_memories,
                active_memory_total,
                True,
            )
        core_memories, overflow_memories, active_memory_total = (
            self._load_sliced_memories(role_id)
        )
        return core_memories, overflow_memories, active_memory_total, False

    def _assemble_and_launch_turn(
        self,
        *,
        role_id: str,
        role: Role,
        runtime: ResolvedModelRuntime,
        resolved_pruning_policy: ToolResultPruningPolicy,
        resolved_subagent_model: Model,
        trigger: RunTrigger,
        run_id: str,
        conversation_id: str,
        timeline: Sequence[ConversationEntry],
        projection: _RuntimeTimelineProjection,
        history: tuple[ContextMessage, ...],
        core_memories: tuple[Memory, ...],
        overflow_memories: tuple[Memory, ...],
        active_memory_total: int,
        expired_ids: Sequence[str],
        hit_frozen_snapshot: bool,
        user_entry: MessageEntry | None,
        sys_entry: SystemEventEntry | None,
        latest_text: str | None,
        started_at: str,
        started_perf: float,
        user_entries: tuple[MessageEntry, ...] = (),
        wakeup_event_count: int = 0,
        wakeup_max_trust: SystemEventTrust | None = None,
    ) -> str:
        """装配运行观察者、记忆适配器、内联提醒、权限策略与工具链并启动异步运行任务。"""
        if not hit_frozen_snapshot:
            self._frozen_memories[role_id] = _FrozenMemorySnapshot(
                core_memories=core_memories,
                overflow_memories=overflow_memories,
                last_used_monotonic=self._clock(),
            )

        run_attributes: dict[str, JsonValue] = {}
        if wakeup_event_count > 0:
            run_attributes["wakeup_event_count"] = wakeup_event_count
            if wakeup_max_trust is not None:
                run_attributes["wakeup_max_trust"] = wakeup_max_trust

        hub = _RunObserverHub(
            TraceObserver(
                run_id,
                role_id=role_id,
                conversation_id=conversation_id,
                trigger=trigger,
                capture=self.capture,
                attributes=run_attributes,
            ),
            self._build_extra_observers(run_id, role_id, trigger),
        )
        persisted_user_entries = (
            user_entries
            if user_entries
            else ((user_entry,) if user_entry is not None else ())
        )
        if persisted_user_entries:
            elapsed_ms = max(0.0, (perf_counter() - started_perf) * 1000.0)
            hub.on_persistence(
                PersistenceRecorded(
                    operation="user_persistence",
                    status="ok",
                    started_at=started_at,
                    ended_at=_advance_utc_iso(started_at, elapsed_ms),
                    elapsed_ms=elapsed_ms,
                    saved_message_ids=tuple(
                        item.message.message_id for item in persisted_user_entries
                    ),
                    persistence_kind="user_message",
                )
            )

        recalled_memories: tuple[Memory, ...] = ()
        if overflow_memories or active_memory_total > len(core_memories):
            latest_user = (
                latest_text if latest_text is not None else _latest_user_text(history)
            )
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
            persisted_user_entries[-1].message.message_id
            if persisted_user_entries
            else (sys_entry.entry_id if sys_entry is not None else None)
        )
        if fallback_target_id is None:
            for message in reversed(history):
                if isinstance(message, (UserMessage, SystemEventMessage)):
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

        latest_user_for_lang = (
            latest_text if latest_text is not None else _latest_user_text(history)
        )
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

        entry_ids_by_message_id: dict[str, str] = {}
        for entry in timeline:
            if isinstance(entry, MessageEntry):
                entry_ids_by_message_id[entry.message.message_id] = entry.entry_id
            elif isinstance(entry, SystemEventEntry):
                entry_ids_by_message_id[entry.entry_id] = entry.entry_id
        if sys_entry is not None:
            entry_ids_by_message_id[sys_entry.entry_id] = sys_entry.entry_id
        for item_entry in persisted_user_entries:
            entry_ids_by_message_id[item_entry.message.message_id] = item_entry.entry_id

        default_source_entry_id: str | None = (
            persisted_user_entries[-1].entry_id
            if persisted_user_entries
            else (sys_entry.entry_id if sys_entry is not None else None)
        )
        if default_source_entry_id is None:
            for entry in reversed(timeline):
                if isinstance(entry, MessageEntry) and isinstance(
                    entry.message, UserMessage
                ):
                    default_source_entry_id = entry.entry_id
                    break
                if isinstance(entry, SystemEventEntry):
                    default_source_entry_id = entry.entry_id
                    break

        current_turn_position: int | None = (
            persisted_user_entries[-1].position
            if persisted_user_entries
            else (sys_entry.position if sys_entry is not None else None)
        )
        if current_turn_position is None:
            for entry in reversed(timeline):
                if isinstance(entry, MessageEntry) and isinstance(
                    entry.message, UserMessage
                ):
                    current_turn_position = entry.position
                    break
                if isinstance(entry, SystemEventEntry):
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
        latest_user_prompt = (
            latest_text if latest_text is not None else _latest_user_text(history)
        )
        background_port = (
            self.task_coordinator.for_role(role_id, origin_run_id=run_id)
            if self.task_coordinator is not None
            else None
        )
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
                background_port=background_port,
                allow_background_spawn=(trigger != "wakeup"),
                conversation_id=conversation_id,
                origin_run_id=run_id,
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

        if sys_entry is not None:
            extra_urls: list[str] = []
            for item in sys_entry.events:
                if item.trust == "workspace":
                    initial_tainted = True
                    initial_local_tainted = True
                elif item.trust == "external":
                    initial_tainted = True
                try:
                    parsed_payload = json.loads(item.payload_json)
                except (json.JSONDecodeError, TypeError):
                    parsed_payload = None
                if isinstance(parsed_payload, dict):
                    if parsed_payload.get("local_tainted") is True:
                        initial_tainted = True
                        initial_local_tainted = True
                    raw_urls = parsed_payload.get("result_urls")
                    if isinstance(raw_urls, list):
                        for raw_url in raw_urls:
                            if isinstance(raw_url, str):
                                normalized_url, ssrf_error = check_url_ssrf_precheck(
                                    raw_url
                                )
                                if ssrf_error is None and normalized_url is not None:
                                    extra_urls.append(normalized_url)
            if sys_entry.effective_trust == "workspace":
                initial_tainted = True
                initial_local_tainted = True
            elif sys_entry.effective_trust == "external":
                initial_tainted = True
            if extra_urls:
                initial_search_result_urls = initial_search_result_urls | frozenset(
                    extra_urls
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
            conversation_id=conversation_id,
            user_entry=(
                persisted_user_entries[-1] if persisted_user_entries else user_entry
            ),
            user_entries=persisted_user_entries,
            hub=hub,
            run_id=run_id,
            stop=asyncio.Event(),
            max_model_requests=self._resolve_max_model_requests(trigger),
            vision_enabled=runtime.vision_enabled,
            image_describer=runtime.image_describer,
            attachments=self.attachments,
            wakeup_event_count=wakeup_event_count,
            wakeup_max_trust=wakeup_max_trust,
        )
        task = asyncio.create_task(self.drive(prepared))
        self.active[role_id] = ActiveRun(run_id, prepared.stop, task, approval)
        return run_id

    def _start_wakeup_run(self, role_id: str) -> str | None:
        """在无 await 临界区内原子认领待消费收件箱事件并启动 trigger='wakeup' 异步运行。"""
        if self._closing or self.inbox is None or self.has_active_run(role_id):
            return None
        if not self.inbox.has_pending(role_id):
            return None
        try:
            role = self.roles.get(role_id)
        except ValueError:
            return None
        runtime = self._resolve_runtime()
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
        core_memories, overflow_memories, active_memory_total, hit_frozen_snapshot = (
            self._load_turn_memory_state(role_id, projection)
        )

        run_id = uuid4().hex
        sys_entry_id = uuid4().hex
        started_at = _utc_now_iso()
        started_perf = perf_counter()
        claimed: list[InboxEvent] = []
        sys_entry: SystemEventEntry | None = None
        conversation_id: str | None = None
        with self.conversations.connection:
            conversation = self.conversations.for_role_in_tx(role_id)
            conversation_id = conversation.id
            claimed = self.inbox.claim_pending_in_tx(
                role_id,
                consumed_run_id=run_id,
                consumed_entry_id=sys_entry_id,
            )
            if claimed:
                event_items, effective_trust = _to_system_event_items(claimed)
                sys_entry = self.conversations.append_system_event_in_tx(
                    conversation.id,
                    event_items,
                    effective_trust,
                    entry_id=sys_entry_id,
                )
        if not claimed or sys_entry is None or conversation_id is None:
            return None

        history: tuple[ContextMessage, ...] = (
            *projection.active_history,
            _project_system_event_message(sys_entry),
        )
        return self._assemble_and_launch_turn(
            role_id=role_id,
            role=role,
            runtime=runtime,
            resolved_pruning_policy=resolved_pruning_policy,
            resolved_subagent_model=resolved_subagent_model,
            trigger="wakeup",
            run_id=run_id,
            conversation_id=conversation_id,
            timeline=timeline,
            projection=projection,
            history=history,
            core_memories=core_memories,
            overflow_memories=overflow_memories,
            active_memory_total=active_memory_total,
            expired_ids=expired_ids,
            hit_frozen_snapshot=hit_frozen_snapshot,
            user_entry=None,
            sys_entry=sys_entry,
            latest_text=None,
            started_at=started_at,
            started_perf=started_perf,
            wakeup_event_count=len(claimed),
            wakeup_max_trust=sys_entry.effective_trust,
        )

    def _start_user_texts(self, role_id: str, texts: Sequence[str]) -> str:
        """原子吸收待消费收件箱并批量落盘纯文本用户消息后启动单次 send 运行。"""
        return self._start_run(role_id, texts=tuple(texts))

    def start(
        self,
        role_id: str,
        *,
        text: str | None = None,
        images: Sequence[tuple[str, str]] = (),
        recovery: Recovery | None = None,
    ) -> str:
        """为角色启动一次运行：预检视觉与附件能力、吸收待消费系统事件、入库输入并启动运行。"""
        texts: tuple[str, ...] = (text,) if text is not None else ()
        return self._start_run(
            role_id,
            texts=texts,
            images=images,
            recovery=recovery,
        )

    def _start_run(
        self,
        role_id: str,
        *,
        texts: tuple[str, ...] = (),
        images: Sequence[tuple[str, str]] = (),
        recovery: Recovery | None = None,
    ) -> str:
        """为角色启动一次运行（支持单条/批量文本、图片或恢复动作），单事务吸收收件箱并入库。"""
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
        history: tuple[ContextMessage, ...] = projection.active_history
        core_memories, overflow_memories, active_memory_total, hit_frozen_snapshot = (
            self._load_turn_memory_state(role_id, projection)
        )
        available = self.recovery.get(role_id, recovery_for_timeline(timeline))
        if texts or has_images:
            trigger: RunTrigger = "send"
        elif recovery is not None and recovery == available:
            trigger = recovery
        else:
            raise ValueError("当前聊天没有可继续或重试的回复。")

        run_id = uuid4().hex
        sys_entry_id = uuid4().hex
        started_at = _utc_now_iso()
        started_perf = perf_counter()
        user_entries: list[MessageEntry] = []
        sys_entry: SystemEventEntry | None = None
        claimed: list[InboxEvent] = []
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
            with self.conversations.connection:
                conversation = self.conversations.for_role_in_tx(role_id)
                conversation_id = conversation.id
                if self.inbox is not None:
                    claimed = self.inbox.claim_pending_in_tx(
                        role_id,
                        consumed_run_id=run_id,
                        consumed_entry_id=sys_entry_id,
                    )
                    if claimed:
                        event_items, effective_trust = _to_system_event_items(claimed)
                        sys_entry = self.conversations.append_system_event_in_tx(
                            conversation.id,
                            event_items,
                            effective_trust,
                            entry_id=sys_entry_id,
                        )
                if saved_images:
                    first_text = texts[0] if texts else None
                    user_blocks: list[UserContent] = []
                    if first_text is not None and (
                        first_text.strip() or not saved_images
                    ):
                        user_blocks.append(TextContent(text=first_text))
                    user_blocks.extend(saved_images)
                    user = UserMessage(
                        message_id=uuid4().hex, content=tuple(user_blocks)
                    )
                    user_entries.append(
                        self.conversations.append_in_tx(conversation.id, user)
                    )
                else:
                    for text_item in texts:
                        user = UserMessage(
                            message_id=uuid4().hex,
                            content=(TextContent(text=text_item),),
                        )
                        user_entries.append(
                            self.conversations.append_in_tx(conversation.id, user)
                        )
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

        assert conversation_id is not None
        if sys_entry is not None:
            history = (*history, _project_system_event_message(sys_entry))
        for entry in user_entries:
            history = (*history, entry.message)

        latest_text = "\n".join(texts) if texts else None
        persisted_entries = tuple(user_entries)
        return self._assemble_and_launch_turn(
            role_id=role_id,
            role=role,
            runtime=runtime,
            resolved_pruning_policy=resolved_pruning_policy,
            resolved_subagent_model=resolved_subagent_model,
            trigger=trigger,
            run_id=run_id,
            conversation_id=conversation_id,
            timeline=timeline,
            projection=projection,
            history=history,
            core_memories=core_memories,
            overflow_memories=overflow_memories,
            active_memory_total=active_memory_total,
            expired_ids=expired_ids,
            hit_frozen_snapshot=hit_frozen_snapshot,
            user_entry=persisted_entries[-1] if persisted_entries else None,
            user_entries=persisted_entries,
            sys_entry=sys_entry,
            latest_text=latest_text,
            started_at=started_at,
            started_perf=started_perf,
            wakeup_event_count=len(claimed),
            wakeup_max_trust=(
                sys_entry.effective_trust if sys_entry is not None else None
            ),
        )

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
        """取消挂起唤醒、停止所有活动运行，并在关闭外部钩子前收尾后台任务协调器。"""
        self._closing = True
        for handle in self._wakeup_handles.values():
            handle.cancel()
        self._wakeup_handles.clear()
        self._wakeup_scheduled.clear()
        runs = tuple(self.active.values())
        for run in runs:
            run.stop.set()
            run.approval.interrupt()
        await asyncio.gather(*(run.task for run in runs))
        self._pending_inputs.clear()
        self._pending_paused.clear()
        if self.task_coordinator is not None:
            await self.task_coordinator.close()
        hooks = tuple(self._close_hooks)
        if hooks:
            await asyncio.gather(*(hook() for hook in hooks), return_exceptions=True)

    async def drive(self, prepared: _PreparedTurn) -> None:
        """驱动单次运行执行器，刷新成功轮次热窗时钟、清理活动运行态、推送终态并调度待处理唤醒。"""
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
        if outcome.status in ("cancelled", "error") and self._pending_inputs.get(
            prepared.role_id
        ):
            self._pending_paused.add(prepared.role_id)
            self.emit_pending_inputs(prepared.role_id)
        self._schedule_drain(prepared.role_id)

    def emit_task(self, role_id: str, task: BackgroundTaskView) -> None:
        """向订阅方广播指定角色的后台任务创建或状态变更增量通知。"""
        self.notify(role_id, None, task=task)

    def notify(
        self,
        role_id: str,
        event: AgentEvent | None,
        *,
        entry: MessageEntry | None = None,
        outcome: ChatOutcome | None = None,
        memories_changed: bool = False,
        consolidation: MemoryConsolidationOutcome | None = None,
        task: BackgroundTaskView | None = None,
        pending_inputs: PendingInputsState | None = None,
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
                    task=task,
                    pending_inputs=pending_inputs,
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
