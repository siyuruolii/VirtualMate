"""协调持续角色聊天，负责活动运行、消息持久化、恢复状态与桌面通知。"""

import asyncio
import sqlite3
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from time import perf_counter
from uuid import uuid4

from pydantic import BaseModel, ConfigDict

from virtualmate.agent import (
    AgentEvent,
    CompactionPolicy,
    CoreMemoryPolicy,
    ErrorType,
    InlineUserNotice,
    Memory,
    MemoryConsolidationRecorded,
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
    format_persona_update_section,
    memory_tools,
    select_core_memories,
)
from virtualmate.conversations import Conversations, MessageEntry
from virtualmate.messages import TextContent, UserMessage
from virtualmate.role_memory import RoleMemories
from virtualmate.roles import Roles

from ._memory_adapters import (
    _latest_user_text,
    _merge_turn_tools,
    _RoleHistoryReaderAdapter,
    _RoleMemoryStoreAdapter,
    _to_agent_memory,
)
from ._observers import _advance_utc_iso, _RunObserverHub, _utc_now_iso
from ._timeline import Recovery, _project_runtime_timeline, recovery_for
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


class ChatHistory(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    entries: list[MessageEntry]
    recovery: Recovery | None


@dataclass
class ActiveRun:
    run_id: str
    stop: asyncio.Event
    task: asyncio.Task[None]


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

        persona_update: InlineUserNotice | None = None
        if projection.persona_update is not None:
            target_id = projection.persona_update.target_message_id
            if target_id is None:
                if user_entry is not None:
                    target_id = user_entry.message.message_id
                else:
                    for message in reversed(history):
                        if isinstance(message, UserMessage):
                            target_id = message.message_id
                            break
            if target_id is not None:
                notice_text = format_persona_update_section(
                    changed_fields=projection.persona_update.changed_fields,
                    name=projection.persona_update.name,
                    relationship=projection.persona_update.relationship,
                )
                if notice_text is not None:
                    persona_update = InlineUserNotice(
                        target_message_id=target_id, content=notice_text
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

        prepared = _PreparedTurn(
            role_id=role_id,
            profile=RoleProfile(
                name=role.name,
                soul=role.soul,
                relationship=role.relationship,
                example_dialogue=role.example_dialogue,
            ),
            history=history,
            already_pruned_ids=projection.already_pruned_ids,
            allow_usage_anchor=projection.allow_usage_anchor,
            initial_compaction=projection.initial_compaction,
            memories=core_memories,
            overflow_memories=overflow_memories,
            recalled_memories=recalled_memories,
            persona_update=persona_update,
            active_memory_total=len(all_agent_memories),
            expired_note_count=len(expired_ids),
            memory_store=memory_store,
            today_local=today_local,
            entry_ids_by_message_id=entry_ids_by_message_id,
            turn_tools=turn_tools,
            conversation_id=conversation.id,
            user_entry=user_entry,
            hub=hub,
            run_id=run_id,
            stop=asyncio.Event(),
        )
        task = asyncio.create_task(self.drive(prepared))
        self.active[role_id] = ActiveRun(run_id, prepared.stop, task)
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

    async def drive(self, prepared: _PreparedTurn) -> None:
        """驱动单次运行执行器，清理活动运行态并推送最终 ChatOutcome。"""
        try:
            outcome = await _ChatTurnRunner(self, prepared).run()
            self.recovery[prepared.role_id] = outcome.recovery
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
