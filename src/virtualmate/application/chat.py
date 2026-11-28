"""协调持续角色聊天，负责活动运行、消息持久化、恢复状态与桌面通知。"""

import asyncio
import sqlite3
from collections.abc import Callable, Sequence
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
    ContextPrepared,
    ErrorType,
    Memory,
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
    run_turn,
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
)
from virtualmate.role_memory import RoleMemories
from virtualmate.roles import Roles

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
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    role_id: str
    sequence: int
    event: AgentEvent | None = None
    entry: MessageEntry | None = None
    outcome: ChatOutcome | None = None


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
        """判断指定角色当前是否存在尚未释放的活动运行。"""
        return role_id in self.active

    def clear_role_state(self, role_id: str) -> None:
        """清理已删除角色在当前进程内缓存的恢复状态。"""
        self.recovery.pop(role_id, None)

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
        """为角色启动一次运行，新输入先入库并向订阅者报告持久化事实。"""
        if role_id in self.active:
            raise ValueError("当前角色仍在回复，请等待结束。")
        role = self.roles.get(role_id)
        timeline = self.conversations.timeline_for_role(role_id)
        projection = _project_runtime_timeline(timeline)
        history = projection.active_history
        memories = tuple(
            Memory(memory.id, memory.text)
            for memory in self.memories.list_for_role(role_id)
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
                memories,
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
        """通知所有活动运行停止，并等待任务处理完已接收内容。"""
        runs = tuple(self.active.values())
        for run in runs:
            run.stop.set()
        await asyncio.gather(*(run.task for run in runs))

    async def drive(
        self,
        role_id: str,
        profile: RoleProfile,
        history: tuple[Message, ...],
        already_pruned_ids: frozenset[str],
        allow_usage_anchor: bool,
        initial_compaction: CompactionState | None,
        memories: tuple[Memory, ...],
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

        try:
            try:
                async with aclosing(
                    run_turn(
                        profile,
                        history,
                        model=self.model,
                        memories=memories,
                        run_id=run_id,
                        stop=stop,
                        tools=self.tools,
                        already_pruned_ids=already_pruned_ids,
                        pruning_policy=self.pruning_policy,
                        compaction_policy=self.compaction_policy,
                        allow_usage_anchor=allow_usage_anchor,
                        initial_compaction=initial_compaction,
                        on_context=handle_context,
                        on_pruned=handle_inter_round_pruned,
                        on_persist_compaction=persist_compaction,
                        on_compaction=handle_compaction,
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
