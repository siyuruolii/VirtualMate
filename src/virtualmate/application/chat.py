"""协调持续角色聊天，负责活动运行、消息持久化、恢复状态与桌面通知。"""

import asyncio
import sqlite3
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import aclosing
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from time import perf_counter
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict

from virtualmate.agent import (
    AgentEndEvent,
    AgentEvent,
    AgentStartEvent,
    CompactionAttempt,
    CompactionEndEvent,
    CompactionPolicy,
    CompactionRecorded,
    CompactionState,
    ConsolidationApplyResult,
    ConsolidationArchiveRequest,
    ConsolidationMemoryItem,
    ConsolidationMemoryStore,
    ConsolidationMergeRequest,
    ConsolidationPlanPayload,
    ConsolidationStepOutcome,
    ContextPrepared,
    CoreMemoryPolicy,
    ErrorType,
    HistoryReader,
    HistorySearchItem,
    Memory,
    MemoryCategory,
    MemoryConsolidationRecorded,
    MemoryFlushRecorded,
    MemorySaveResult,
    MemorySearchItem,
    MemoryStore,
    MessageEndEvent,
    MessageStartEvent,
    Model,
    PersistenceRecorded,
    RoleProfile,
    RunObserver,
    RunStatus,
    RunTrace,
    RunTrigger,
    StopReason,
    Tool,
    ToolResultPruningPolicy,
    TraceCaptureConfig,
    TraceObserver,
    TraceSink,
    TurnEndEvent,
    TurnStartEvent,
    memory_tools,
    run_memory_consolidation,
    run_turn,
    select_core_memories,
)
from virtualmate.conversations import (
    CompactionEntry,
    ConversationEntry,
    Conversations,
    MessageEntry,
    ToolResultPrunedEntry,
)
from virtualmate.messages import (
    AssistantMessage,
    Message,
    TextContent,
    ToolCallContent,
    ToolResultMessage,
    UserMessage,
    message_text,
)
from virtualmate.role_memory import (
    ConsolidationArchiveOp,
    ConsolidationMergeOp,
    ConsolidationPlan,
    RoleMemories,
    RoleMemory,
)
from virtualmate.roles import Roles

from .memories import MemoryConsolidationOutcome

type Recovery = Literal["continue", "retry"]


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


class ChatHistory(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    entries: list[MessageEntry]
    recovery: Recovery | None


@dataclass
class ActiveRun:
    run_id: str
    stop: asyncio.Event
    task: asyncio.Task[None]


_UTC_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"
_TRACE_WRITE_WARNING = "运行轨迹写入失败，请检查数据目录权限。"
_PRUNE_WRITE_WARNING = "上下文裁剪记录保存失败，本次回复仍已继续。"
_COMPACTION_WRITE_WARNING = "对话压缩记录保存失败，本次回复仍已继续。"

type ObserverFactory = Callable[[str, str, RunTrigger], RunObserver]


@dataclass(frozen=True)
class _RuntimeTimelineProjection:
    """从完整会话时间线投影出的运行时活跃历史、裁剪集合、摘要状态与用量锚点可用性。"""

    full_history: tuple[Message, ...]
    active_history: tuple[Message, ...]
    already_pruned_ids: frozenset[str]
    allow_usage_anchor: bool
    initial_compaction: CompactionState | None = None


def _project_runtime_timeline(
    timeline: Sequence[ConversationEntry],
) -> _RuntimeTimelineProjection:
    """将统一会话记录时间线投影为无损恢复全集与从最新压缩点起步的活跃模型窗口。"""
    message_entries = tuple(
        entry for entry in timeline if isinstance(entry, MessageEntry)
    )
    full_history = tuple(entry.message for entry in message_entries)

    compaction_entries = [
        entry for entry in timeline if isinstance(entry, CompactionEntry)
    ]
    latest_compaction = (
        max(compaction_entries, key=lambda entry: entry.position)
        if compaction_entries
        else None
    )

    if latest_compaction is not None:
        cut_index = next(
            (
                index
                for index, entry in enumerate(message_entries)
                if entry.message.message_id == latest_compaction.first_kept_message_id
            ),
            None,
        )
        if cut_index is not None:
            active_entries = message_entries[cut_index:]
            compacted_count = cut_index
        else:
            active_entries = tuple(
                entry
                for entry in message_entries
                if entry.position > latest_compaction.position
            )
            compacted_count = len(message_entries) - len(active_entries)
        active_history = tuple(entry.message for entry in active_entries)
        initial_compaction: CompactionState | None = CompactionState(
            summary=latest_compaction.summary,
            entry_id=latest_compaction.entry_id,
            compacted_message_count=compacted_count,
            read_files=latest_compaction.read_files,
            modified_files=latest_compaction.modified_files,
        )
    else:
        active_history = full_history
        initial_compaction = None

    active_ids = {msg.message_id for msg in active_history}
    already_pruned_ids = frozenset(
        message_id
        for entry in timeline
        if isinstance(entry, ToolResultPrunedEntry)
        for message_id in entry.target_message_ids
        if message_id in active_ids
    )

    latest_transform_pos = max(
        (
            entry.position
            for entry in timeline
            if isinstance(entry, (ToolResultPrunedEntry, CompactionEntry))
        ),
        default=0,
    )
    allow_usage_anchor = latest_transform_pos == 0 or any(
        entry.position > latest_transform_pos
        and isinstance(entry.message, AssistantMessage)
        and entry.message.usage is not None
        and entry.message.usage.input_tokens > 0
        for entry in message_entries
    )

    return _RuntimeTimelineProjection(
        full_history=full_history,
        active_history=active_history,
        already_pruned_ids=already_pruned_ids,
        allow_usage_anchor=allow_usage_anchor,
        initial_compaction=initial_compaction,
    )


def _merge_warnings(*warnings: str | None) -> str | None:
    """按顺序合并多个非空非致命警告，去重保序并在全为空时返回 None。"""
    parts: list[str] = []
    for warning in warnings:
        if warning and warning not in parts:
            parts.append(warning)
    return "".join(parts) if parts else None


def _utc_now_iso() -> str:
    """返回当前 UTC 时间的固定宽度 ISO-8601 字符串。"""
    return datetime.now(UTC).strftime(_UTC_TIMESTAMP_FORMAT)


def _advance_utc_iso(started_at: str, elapsed_ms: float) -> str:
    """按起点时间与非负耗时推算结束时间戳，保证结束时间不早于起点。"""
    start_dt = datetime.strptime(started_at, _UTC_TIMESTAMP_FORMAT).replace(tzinfo=UTC)
    return (start_dt + timedelta(milliseconds=max(0.0, elapsed_ms))).strftime(
        _UTC_TIMESTAMP_FORMAT
    )


def _fan_out_context(
    primary: TraceObserver,
    extras: tuple[RunObserver, ...],
    fact: ContextPrepared,
) -> None:
    """将上下文边界事实先交付主轨迹观察者，再隔离转发给额外订阅者。"""
    primary.on_context(fact)
    for observer in extras:
        try:
            observer.on_context(fact)
        except Exception:
            pass


def _fan_out_compaction(
    primary: TraceObserver,
    extras: tuple[RunObserver, ...],
    fact: CompactionRecorded,
) -> None:
    """将摘要压缩边界事实先交付主轨迹观察者，再隔离转发给额外订阅者。"""
    primary.on_compaction(fact)
    for observer in extras:
        try:
            observer.on_compaction(fact)
        except Exception:
            pass


def _fan_out_event(
    primary: TraceObserver,
    extras: tuple[RunObserver, ...],
    event: AgentEvent,
) -> None:
    """将 AgentEvent 先交付主轨迹观察者，再隔离转发给额外订阅者。"""
    primary.on_event(event)
    for observer in extras:
        try:
            observer.on_event(event)
        except Exception:
            pass


def _fan_out_persistence(
    primary: TraceObserver,
    extras: tuple[RunObserver, ...],
    fact: PersistenceRecorded,
) -> None:
    """将持久化边界事实先交付主轨迹观察者，再隔离转发给额外订阅者。"""
    primary.on_persistence(fact)
    for observer in extras:
        try:
            observer.on_persistence(fact)
        except Exception:
            pass


def _fan_out_memory_flush(
    primary: TraceObserver,
    extras: tuple[RunObserver, ...],
    fact: MemoryFlushRecorded,
) -> None:
    """将记忆冲刷边界事实先交付主轨迹观察者，再隔离转发给额外订阅者。"""
    primary.on_memory_flush(fact)
    for observer in extras:
        try:
            observer.on_memory_flush(fact)
        except Exception:
            pass


def _fan_out_memory_consolidation(
    primary: TraceObserver,
    extras: tuple[RunObserver, ...],
    fact: MemoryConsolidationRecorded,
) -> None:
    """将记忆整理边界事实先交付主轨迹观察者，再隔离转发给额外订阅者。"""
    primary.on_memory_consolidation(fact)
    for observer in extras:
        try:
            observer.on_memory_consolidation(fact)
        except Exception:
            pass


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


def _latest_user_text(messages: Sequence[Message]) -> str | None:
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


class _RoleMemoryStoreAdapter(MemoryStore):
    """按当前角色、触发消息来源与本地日期闭包的 Agent 记忆存储适配器。"""

    def __init__(
        self,
        memories: RoleMemories,
        role_id: str,
        *,
        default_source_entry_id: str | None,
        today_local: str,
        on_mutated: Callable[[], None] | None = None,
    ) -> None:
        """绑定角色仓储、角色标识、来源消息标识、本地日期与变更广播回调。"""
        self._memories = memories
        self._role_id = role_id
        self._default_source_entry_id = default_source_entry_id
        self._today_local = today_local
        self._on_mutated = on_mutated

    def list_active(self) -> tuple[Memory, ...]:
        """返回当前角色全部活跃记忆的 Agent 只读投影。"""
        return tuple(
            _to_agent_memory(item)
            for item in self._memories.list_for_role(self._role_id, status="active")
        )

    def active_count(self) -> int:
        """返回当前角色的活跃记忆条数。"""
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

    def __init__(self, conversations: Conversations, role_id: str) -> None:
        """绑定会话仓储与目标角色标识。"""
        self._conversations = conversations
        self._role_id = role_id

    def search_history(
        self,
        query: str,
        *,
        limit: int = 5,
        context_window: int = 1,
    ) -> tuple[HistorySearchItem, ...]:
        """检索当前角色完整历史消息及邻近上下文片段。"""
        hits = self._conversations.search_history_for_role(
            self._role_id,
            query,
            limit=limit,
            context_window=context_window,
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


def recovery_for(message: Message | None) -> Recovery | None:
    """从历史末尾判断重试原输入，还是使用已有助手内容或工具结果继续。"""
    if isinstance(message, UserMessage):
        return "retry"
    if isinstance(message, ToolResultMessage):
        return "continue"
    if isinstance(message, AssistantMessage) and message.finish_reason in (
        "interrupted",
        "error",
        "length",
        "content_filter",
        "tool_calls",
    ):
        return "continue"
    return None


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
        tools: tuple[Tool, ...] = (),
        capture: TraceCaptureConfig = TraceCaptureConfig(),
        observer_factories: Sequence[ObserverFactory] = (),
        pruning_policy: ToolResultPruningPolicy = ToolResultPruningPolicy(),
        compaction_policy: CompactionPolicy = CompactionPolicy(),
    ) -> None:
        """接收仓储、模型、轨迹写入器、双层治理策略与通知出口，初始化本进程运行状态。"""
        self.roles = roles
        self.conversations = conversations
        self.memories = memories
        self.model = model
        self.tools = tools
        self.trace_sink = trace_sink
        self.capture = capture
        self.observer_factories = tuple(observer_factories)
        self.pruning_policy = pruning_policy
        self.compaction_policy = compaction_policy
        self.emit = emit
        self.active: dict[str, ActiveRun] = {}
        self.external_runs: dict[str, str] = {}
        self._close_hooks: list[Callable[[], Awaitable[None]]] = []
        self.recovery: dict[str, Recovery | None] = {}
        self.sequence = 0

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
        observer = TraceObserver(
            fact.run_id,
            role_id=role_id,
            trigger="consolidate",
            capture=self.capture,
        )
        extra_observers = self._build_extra_observers(
            fact.run_id, role_id, "consolidate"
        )
        _fan_out_memory_consolidation(observer, extra_observers, fact)
        trace = observer.finalize(fact.outcome, error_type=fact.error_type)
        return self.record(trace)

    def clear_role_state(self, role_id: str) -> None:
        """清理已删除角色在当前进程内缓存的恢复状态与外部运行标记。"""
        self.recovery.pop(role_id, None)
        self.external_runs.pop(role_id, None)

    def history(self, role_id: str) -> ChatHistory:
        """校验角色并读取有序历史，优先使用当前进程记下的恢复状态。"""
        self.roles.get(role_id)
        entries = self.conversations.entries_for_role(role_id)
        latest = entries[-1].message if entries else None
        return ChatHistory(
            entries=entries, recovery=self.recovery.get(role_id, recovery_for(latest))
        )

    def start(
        self, role_id: str, *, text: str | None = None, recovery: Recovery | None = None
    ) -> str:
        """为角色启动一次运行：惰性过期便签、投影双层记忆、入库输入并注入四枚记忆工具。"""
        if role_id in self.active:
            raise ValueError("当前角色仍在回复，请等待结束。")
        if role_id in self.external_runs:
            raise ValueError("当前角色正在整理记忆，请等待结束。")
        role = self.roles.get(role_id)
        expired_ids = self.memories.expire_stale_notes(role_id)
        if expired_ids:
            self.emit_memory_update(role_id, memories_changed=True)
        timeline = self.conversations.timeline_for_role(role_id)
        projection = _project_runtime_timeline(timeline)
        history = projection.active_history
        all_active_role_memories = self.memories.list_for_role(role_id, status="active")
        all_agent_memories = tuple(
            _to_agent_memory(memory) for memory in all_active_role_memories
        )
        core_memories, overflow_memories = select_core_memories(
            all_agent_memories, CoreMemoryPolicy()
        )
        available = self.recovery.get(
            role_id,
            recovery_for(
                projection.full_history[-1] if projection.full_history else None
            ),
        )
        if text is not None:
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
        try:
            conversation = self.conversations.for_role(role_id)
            conversation_id = conversation.id
            if text is not None:
                user = UserMessage(
                    message_id=uuid4().hex, content=(TextContent(text=text),)
                )
                user_entry = self.conversations.append(conversation.id, user)
                history = (*history, user)
        except (sqlite3.Error, ValueError) as exc:
            elapsed_ms = max(0.0, (perf_counter() - started_perf) * 1000.0)
            error_type: ErrorType = (
                "validation_error" if isinstance(exc, ValueError) else "storage_error"
            )
            failed_observer = TraceObserver(
                run_id,
                role_id=role_id,
                conversation_id=conversation_id,
                trigger=trigger,
                capture=self.capture,
            )
            failed_extras = self._build_extra_observers(run_id, role_id, trigger)
            _fan_out_persistence(
                failed_observer,
                failed_extras,
                PersistenceRecorded(
                    operation="user_persistence",
                    status="error",
                    started_at=started_at,
                    ended_at=_advance_utc_iso(started_at, elapsed_ms),
                    elapsed_ms=elapsed_ms,
                    saved_message_ids=(),
                    error_type=error_type,
                    persistence_kind="user_message",
                ),
            )
            self.record(
                failed_observer.finalize(
                    "error",
                    stop_reason="persistence_error",
                    error_type=error_type,
                )
            )
            raise

        observer = TraceObserver(
            run_id,
            role_id=role_id,
            conversation_id=conversation.id,
            trigger=trigger,
            capture=self.capture,
        )
        extra_observers = self._build_extra_observers(run_id, role_id, trigger)
        if user_entry is not None:
            elapsed_ms = max(0.0, (perf_counter() - started_perf) * 1000.0)
            _fan_out_persistence(
                observer,
                extra_observers,
                PersistenceRecorded(
                    operation="user_persistence",
                    status="ok",
                    started_at=started_at,
                    ended_at=_advance_utc_iso(started_at, elapsed_ms),
                    elapsed_ms=elapsed_ms,
                    saved_message_ids=(user_entry.message.message_id,),
                    persistence_kind="user_message",
                ),
            )

        recalled_memories: tuple[Memory, ...] = ()
        if overflow_memories:
            latest_user = text if text is not None else _latest_user_text(history)
            if latest_user and latest_user.strip():
                recalled_rows = self.memories.recall_overflow(
                    role_id,
                    latest_user,
                    exclude_ids=tuple(memory.id for memory in core_memories),
                    limit=5,
                )
                recalled_memories = tuple(
                    _to_agent_memory(row) for row in recalled_rows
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

        today_local = datetime.now().date().isoformat()
        memory_store = _RoleMemoryStoreAdapter(
            self.memories,
            role_id,
            default_source_entry_id=default_source_entry_id,
            today_local=today_local,
            on_mutated=lambda: self.emit_memory_update(role_id, memories_changed=True),
        )
        history_reader = _RoleHistoryReaderAdapter(self.conversations, role_id)
        turn_tools = _merge_turn_tools(
            self.tools, memory_tools(memory_store, history_reader)
        )

        profile = RoleProfile(
            name=role.name,
            soul=role.soul,
            relationship=role.relationship,
            example_dialogue=role.example_dialogue,
        )
        stop = asyncio.Event()
        task = asyncio.create_task(
            self.drive(
                role_id,
                profile,
                history,
                projection.already_pruned_ids,
                projection.allow_usage_anchor,
                projection.initial_compaction,
                core_memories,
                overflow_memories,
                recalled_memories,
                len(all_agent_memories),
                len(expired_ids),
                memory_store,
                today_local,
                entry_ids_by_message_id,
                turn_tools,
                conversation.id,
                user_entry,
                observer,
                extra_observers,
                run_id,
                stop,
            )
        )
        self.active[role_id] = ActiveRun(run_id, stop, task)
        return run_id

    def stop(self, run_id: str) -> None:
        """向匹配运行标识的活动任务发出停止信号，终态由运行任务发布。"""
        for run in self.active.values():
            if run.run_id == run_id:
                run.stop.set()
                return

    async def close(self) -> None:
        """通知所有活动聊天运行与已注册外部任务停止，并等待任务处理完已接收内容。"""
        runs = tuple(self.active.values())
        for run in runs:
            run.stop.set()
        await asyncio.gather(*(run.task for run in runs))
        hooks = tuple(self._close_hooks)
        if hooks:
            await asyncio.gather(*(hook() for hook in hooks), return_exceptions=True)

    async def drive(
        self,
        role_id: str,
        profile: RoleProfile,
        history: tuple[Message, ...],
        already_pruned_ids: frozenset[str],
        allow_usage_anchor: bool,
        initial_compaction: CompactionState | None,
        memories: tuple[Memory, ...],
        overflow_memories: tuple[Memory, ...],
        recalled_memories: tuple[Memory, ...],
        active_memory_total: int,
        expired_note_count: int,
        memory_store: MemoryStore,
        today_local: str,
        entry_ids_by_message_id: Mapping[str, str],
        turn_tools: tuple[Tool, ...],
        conversation_id: str,
        user_entry: MessageEntry | None,
        observer: TraceObserver,
        extra_observers: tuple[RunObserver, ...],
        run_id: str,
        stop: asyncio.Event,
    ) -> None:
        """转发事件并向订阅者扇出上下文、压缩、持久化与运行事件，最后落盘轨迹并通知终态。"""
        save_failed = False
        save_error: str | None = None
        save_error_type: ErrorType | None = None
        pruning_warning: str | None = None
        compaction_persist_warning: str | None = None
        compaction_warnings: list[str] = []
        pending_compaction_persistence: PersistenceRecorded | None = None
        unexpected_error: str | None = None
        unexpected_error_type: ErrorType | None = None
        saved_message: Message | None = None
        ending: AgentEndEvent | None = None
        batch: list[MessageEndEvent] = []
        tool_message_starts: dict[str, MessageStartEvent] = {}
        results_left = 0
        current_round: int | None = None

        def persist_pruned(
            target_ids: tuple[str, ...], *, round_number: int | None = None
        ) -> None:
            """落盘历史工具结果裁剪记录并扇出持久化边界事实，失败时仅记非致命警告。"""
            nonlocal pruning_warning
            if not target_ids:
                return
            prune_started_at = _utc_now_iso()
            prune_started_perf = perf_counter()
            try:
                self.conversations.append_tool_result_pruned(
                    conversation_id,
                    target_ids,
                )
            except (sqlite3.Error, ValueError) as exc:
                prune_elapsed_ms = max(
                    0.0, (perf_counter() - prune_started_perf) * 1000.0
                )
                prune_error_type: ErrorType = (
                    "validation_error"
                    if isinstance(exc, ValueError)
                    else "storage_error"
                )
                _fan_out_persistence(
                    observer,
                    extra_observers,
                    PersistenceRecorded(
                        operation="persistence",
                        status="error",
                        started_at=prune_started_at,
                        ended_at=_advance_utc_iso(prune_started_at, prune_elapsed_ms),
                        elapsed_ms=prune_elapsed_ms,
                        round_number=round_number,
                        saved_message_ids=(),
                        error_type=prune_error_type,
                        persistence_kind="tool_result_pruned",
                    ),
                )
                pruning_warning = _PRUNE_WRITE_WARNING
                return
            prune_elapsed_ms = max(0.0, (perf_counter() - prune_started_perf) * 1000.0)
            _fan_out_persistence(
                observer,
                extra_observers,
                PersistenceRecorded(
                    operation="persistence",
                    status="ok",
                    started_at=prune_started_at,
                    ended_at=_advance_utc_iso(prune_started_at, prune_elapsed_ms),
                    elapsed_ms=prune_elapsed_ms,
                    round_number=round_number,
                    saved_message_ids=target_ids,
                    persistence_kind="tool_result_pruned",
                ),
            )

        def handle_context(fact: ContextPrepared) -> None:
            """将上下文准备事实扇出给观察者，并在发起模型流前落盘新增裁剪事实。"""
            _fan_out_context(observer, extra_observers, fact)
            persist_pruned(fact.newly_pruned_tool_result_ids)

        def handle_inter_round_pruned(
            target_ids: tuple[str, ...], round_number: int
        ) -> None:
            """在轮间或超限急救裁剪发生后同步落盘增量裁剪记录。"""
            persist_pruned(target_ids, round_number=round_number)

        def persist_compaction(attempt: CompactionAttempt) -> str | None:
            """持久化有效摘要压缩记录并暂存持久化边界事实，失败时记非致命警告。"""
            nonlocal compaction_persist_warning, pending_compaction_persistence
            assert attempt.summary is not None
            assert attempt.first_kept_message_id is not None
            comp_started_at = _utc_now_iso()
            comp_started_perf = perf_counter()
            try:
                entry = self.conversations.append_compaction(
                    conversation_id,
                    summary=attempt.summary,
                    first_kept_message_id=attempt.first_kept_message_id,
                    compacted_message_count=attempt.newly_compacted_message_count,
                    previous_compaction_entry_id=attempt.previous_compaction_entry_id,
                    trigger=attempt.trigger,
                    tokens_before=attempt.before_estimated_tokens,
                    tokens_after=attempt.after_estimated_tokens,
                    read_files=attempt.read_files,
                    modified_files=attempt.modified_files,
                )
            except (sqlite3.Error, ValueError) as exc:
                comp_elapsed_ms = max(
                    0.0, (perf_counter() - comp_started_perf) * 1000.0
                )
                comp_error_type: ErrorType = (
                    "validation_error"
                    if isinstance(exc, ValueError)
                    else "storage_error"
                )
                pending_compaction_persistence = PersistenceRecorded(
                    operation="persistence",
                    status="error",
                    started_at=comp_started_at,
                    ended_at=_advance_utc_iso(comp_started_at, comp_elapsed_ms),
                    elapsed_ms=comp_elapsed_ms,
                    round_number=attempt.round_number,
                    saved_message_ids=(),
                    error_type=comp_error_type,
                    persistence_kind="compaction",
                )
                compaction_persist_warning = _COMPACTION_WRITE_WARNING
                return None
            comp_elapsed_ms = max(0.0, (perf_counter() - comp_started_perf) * 1000.0)
            pending_compaction_persistence = PersistenceRecorded(
                operation="persistence",
                status="ok",
                started_at=comp_started_at,
                ended_at=_advance_utc_iso(comp_started_at, comp_elapsed_ms),
                elapsed_ms=comp_elapsed_ms,
                round_number=attempt.round_number,
                saved_message_ids=(),
                persistence_kind="compaction",
            )
            return entry.entry_id

        def handle_compaction(fact: CompactionRecorded) -> None:
            """先向观察者扇出压缩跨度事实，再紧接交付对应的持久化边界事实。"""
            nonlocal pending_compaction_persistence
            _fan_out_compaction(observer, extra_observers, fact)
            if pending_compaction_persistence is not None:
                _fan_out_persistence(
                    observer, extra_observers, pending_compaction_persistence
                )
                pending_compaction_persistence = None

        def handle_memory_flush(fact: MemoryFlushRecorded) -> None:
            """向主观察者与额外订阅者扇出零正文记忆冲刷边界事实。"""
            _fan_out_memory_flush(observer, extra_observers, fact)

        async def handle_overflow_consolidation(
            mem_store: MemoryStore,
            consolidation_model: Model,
            turn_stop: asyncio.Event,
            resolved_today: str,
        ) -> None:
            """在主动压缩冲刷后活跃记忆严重超标时执行低频增量整理并记录零正文轨迹。"""
            cons_started_at = _utc_now_iso()
            cons_started_perf = perf_counter()
            try:
                step = await run_memory_consolidation(
                    consolidation_model,
                    turn_stop,
                    store=_OverflowConsolidationAdapter(mem_store),
                    today_local=resolved_today,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                cons_elapsed_ms = max(
                    0.0, (perf_counter() - cons_started_perf) * 1000.0
                )
                _fan_out_memory_consolidation(
                    observer,
                    extra_observers,
                    MemoryConsolidationRecorded(
                        run_id=run_id,
                        trigger="compaction",
                        outcome="error",
                        started_at=cons_started_at,
                        ended_at=_advance_utc_iso(cons_started_at, cons_elapsed_ms),
                        elapsed_ms=cons_elapsed_ms,
                        round_number=current_round,
                        error_type="unexpected_error",
                    ),
                )
                return
            cons_elapsed_ms = max(0.0, (perf_counter() - cons_started_perf) * 1000.0)
            written_ids = tuple(dict.fromkeys((*step.created_ids, *step.archived_ids)))
            _fan_out_memory_consolidation(
                observer,
                extra_observers,
                MemoryConsolidationRecorded(
                    run_id=run_id,
                    trigger="compaction",
                    outcome=step.status,
                    started_at=cons_started_at,
                    ended_at=_advance_utc_iso(cons_started_at, cons_elapsed_ms),
                    elapsed_ms=cons_elapsed_ms,
                    round_number=current_round,
                    merged_source_count=step.merged_source_count,
                    created_count=step.created_count,
                    archived_count=step.archived_count,
                    circuit_breaker_tripped=step.circuit_breaker_tripped,
                    written_memory_ids=written_ids,
                    error_type=step.error_type,
                    model=step.model,
                    input_tokens=step.input_tokens,
                    output_tokens=step.output_tokens,
                ),
            )

        try:
            try:
                async with aclosing(
                    run_turn(
                        profile,
                        history,
                        model=self.model,
                        memories=memories,
                        overflow_memories=overflow_memories,
                        recalled_memories=recalled_memories,
                        active_memory_total=active_memory_total,
                        expired_note_count=expired_note_count,
                        memory_store=memory_store,
                        today_local=today_local,
                        entry_ids_by_message_id=entry_ids_by_message_id,
                        run_id=run_id,
                        stop=stop,
                        tools=turn_tools,
                        already_pruned_ids=already_pruned_ids,
                        pruning_policy=self.pruning_policy,
                        compaction_policy=self.compaction_policy,
                        allow_usage_anchor=allow_usage_anchor,
                        initial_compaction=initial_compaction,
                        on_context=handle_context,
                        on_pruned=handle_inter_round_pruned,
                        on_persist_compaction=persist_compaction,
                        on_compaction=handle_compaction,
                        on_memory_flush=handle_memory_flush,
                        on_overflow_consolidation=handle_overflow_consolidation,
                        on_context_budget_updated=observer.rebase_context_budget,
                    )
                ) as stream:
                    async for event in stream:
                        _fan_out_event(observer, extra_observers, event)
                        if isinstance(event, CompactionEndEvent) and event.warning:
                            compaction_warnings.append(event.warning)
                        if isinstance(event, TurnStartEvent):
                            current_round = event.round_number
                        entry = (
                            user_entry if isinstance(event, AgentStartEvent) else None
                        )
                        if isinstance(event, AgentEndEvent):
                            if ending is None:
                                ending = event
                            continue
                        if isinstance(event, MessageStartEvent) and isinstance(
                            event.message, ToolResultMessage
                        ):
                            tool_message_starts[event.message_id] = event
                            continue
                        if isinstance(event, MessageEndEvent):
                            batch.append(event)
                            if isinstance(event.message, AssistantMessage):
                                results_left = sum(
                                    isinstance(block, ToolCallContent)
                                    for block in event.message.content
                                )
                            else:
                                results_left -= 1
                            if results_left:
                                continue
                            persist_started_at = _utc_now_iso()
                            persist_started_perf = perf_counter()
                            try:
                                entries = self.conversations.append_batch(
                                    conversation_id,
                                    tuple(item.message for item in batch),
                                )
                            except (sqlite3.Error, ValueError) as exc:
                                persist_elapsed_ms = max(
                                    0.0,
                                    (perf_counter() - persist_started_perf) * 1000.0,
                                )
                                error_type: ErrorType = (
                                    "validation_error"
                                    if isinstance(exc, ValueError)
                                    else "storage_error"
                                )
                                _fan_out_persistence(
                                    observer,
                                    extra_observers,
                                    PersistenceRecorded(
                                        operation="persistence",
                                        status="error",
                                        started_at=persist_started_at,
                                        ended_at=_advance_utc_iso(
                                            persist_started_at, persist_elapsed_ms
                                        ),
                                        elapsed_ms=persist_elapsed_ms,
                                        round_number=current_round,
                                        saved_message_ids=(),
                                        error_type=error_type,
                                        persistence_kind="messages",
                                    ),
                                )
                                save_failed = True
                                save_error = "助手回复保存失败，未写入聊天记录。"
                                save_error_type = error_type
                                batch.clear()
                                tool_message_starts.clear()
                                continue
                            persist_elapsed_ms = max(
                                0.0, (perf_counter() - persist_started_perf) * 1000.0
                            )
                            _fan_out_persistence(
                                observer,
                                extra_observers,
                                PersistenceRecorded(
                                    operation="persistence",
                                    status="ok",
                                    started_at=persist_started_at,
                                    ended_at=_advance_utc_iso(
                                        persist_started_at, persist_elapsed_ms
                                    ),
                                    elapsed_ms=persist_elapsed_ms,
                                    round_number=current_round,
                                    saved_message_ids=tuple(
                                        saved_entry.message.message_id
                                        for saved_entry in entries
                                    ),
                                    persistence_kind="messages",
                                ),
                            )
                            saved_message = event.message
                            for item, saved_entry in zip(batch, entries, strict=True):
                                start = tool_message_starts.pop(item.message_id, None)
                                if start is not None:
                                    self.notify(role_id, start)
                                self.notify(role_id, item, entry=saved_entry)
                            batch.clear()
                            continue
                        if save_failed and isinstance(event, TurnEndEvent):
                            stop.set()
                        self.notify(role_id, event, entry=entry)
            except Exception as exc:
                unexpected_error = "本次运行失败，请重新查看聊天记录。"
                if isinstance(exc, sqlite3.Error):
                    unexpected_error_type = "storage_error"
                elif isinstance(exc, ValueError):
                    unexpected_error_type = "validation_error"
                else:
                    unexpected_error_type = "unexpected_error"

            status: RunStatus
            error: str | None
            stop_reason: StopReason | None = None
            root_error_type: ErrorType | None = None
            if unexpected_error is not None:
                status, error = "error", unexpected_error
                stop_reason = "internal_error"
                root_error_type = unexpected_error_type
            elif save_error is not None:
                status, error = "error", save_error
                stop_reason = "persistence_error"
                root_error_type = save_error_type
            else:
                assert ending is not None
                status, error = ending.status, ending.error

            trace = observer.finalize(
                status,
                stop_reason=stop_reason,
                error_type=root_error_type,
            )
            warning = _merge_warnings(
                *compaction_warnings,
                compaction_persist_warning,
                pruning_warning,
                self.record(trace),
            )
            recovery = recovery_for(saved_message)
            if saved_message is None:
                latest = history[-1]
                recovery = (
                    "retry"
                    if status == "error" and not isinstance(latest, ToolResultMessage)
                    else recovery_for(latest)
                )
            self.recovery[role_id] = recovery
        finally:
            self.active.pop(role_id, None)

        self.notify(
            role_id,
            ending,
            outcome=ChatOutcome(
                run_id=run_id,
                status=status,
                error=error,
                warning=warning,
                recovery=recovery,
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
