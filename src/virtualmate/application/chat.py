"""协调持续角色聊天，负责活动运行、消息持久化、恢复状态与桌面通知。"""

import asyncio
import json
import sqlite3
from collections.abc import Callable
from contextlib import aclosing
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from time import perf_counter
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict

from virtualmate.agent import (
    AgentEndEvent,
    AgentEvent,
    AgentStartEvent,
    Memory,
    MessageEndEvent,
    MessageStartEvent,
    Model,
    RoleProfile,
    RunStatus,
    RunTrace,
    Stage,
    Tool,
    TurnEndEvent,
    run_turn,
)
from virtualmate.conversations import Conversations, MessageEntry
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
    def __init__(
        self,
        roles: Roles,
        conversations: Conversations,
        memories: RoleMemories,
        model: Model,
        trace_dir: Path,
        emit: Callable[[ChatUpdate], None],
        *,
        tools: tuple[Tool, ...] = (),
    ) -> None:
        """接收仓储、模型和通知出口，初始化本进程的运行状态与事件序号。"""
        self.roles = roles
        self.conversations = conversations
        self.memories = memories
        self.model = model
        self.tools = tools
        self.trace_dir = trace_dir
        self.emit = emit
        self.active: dict[str, ActiveRun] = {}
        self.recovery: dict[str, Recovery | None] = {}
        self.sequence = 0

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
        """为角色启动一次运行，新输入先入库，继续或重试复用已保存历史。"""
        if role_id in self.active:
            raise ValueError("当前角色仍在回复，请等待结束。")
        role = self.roles.get(role_id)
        history = tuple(
            entry.message for entry in self.conversations.entries_for_role(role_id)
        )
        memories = tuple(
            Memory(memory.id, memory.text)
            for memory in self.memories.list_for_role(role_id)
        )
        available = self.recovery.get(
            role_id, recovery_for(history[-1] if history else None)
        )
        if text is None and (recovery is None or recovery != available):
            raise ValueError("当前聊天没有可继续或重试的回复。")

        run_id = uuid4().hex
        started = perf_counter()
        user_entry = None
        try:
            conversation = self.conversations.for_role(role_id)
            if text is not None:
                user = UserMessage(
                    message_id=uuid4().hex, content=(TextContent(text=text),)
                )
                user_entry = self.conversations.append(conversation.id, user)
                history = (*history, user)
        except (sqlite3.Error, ValueError):
            failed = Stage(
                "user_persistence", "error", (perf_counter() - started) * 1000
            )
            self.record(RunTrace(run_id, (), (failed,), None, None, None))
            raise

        stages = (
            (Stage("user_persistence", "ok", (perf_counter() - started) * 1000),)
            if user_entry
            else ()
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
                memories,
                conversation.id,
                user_entry,
                stages,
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
        memories: tuple[Memory, ...],
        conversation_id: str,
        user_entry: MessageEntry | None,
        stages: tuple[Stage, ...],
        run_id: str,
        stop: asyncio.Event,
    ) -> None:
        """转发事件，原子保存同轮调用和结果，先定稿恢复状态并释放运行占位再通知终态。"""
        traces: list[RunTrace] = []
        persistence: list[Stage] = []
        save_failed = False
        save_error: str | None = None
        unexpected_error: str | None = None
        saved_message: Message | None = None
        ending: AgentEndEvent | None = None
        batch: list[MessageEndEvent] = []
        tool_message_starts: dict[str, MessageStartEvent] = {}
        results_left = 0
        try:
            try:
                async with aclosing(
                    run_turn(
                        profile,
                        history,
                        model=self.model,
                        memories=memories,
                        record_trace=traces.append,
                        run_id=run_id,
                        stop=stop,
                        tools=self.tools,
                    )
                ) as stream:
                    async for event in stream:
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
                            started = perf_counter()
                            try:
                                entries = self.conversations.append_batch(
                                    conversation_id,
                                    tuple(item.message for item in batch),
                                )
                            except (sqlite3.Error, ValueError):
                                persistence.append(
                                    Stage(
                                        "persistence",
                                        "error",
                                        (perf_counter() - started) * 1000,
                                    )
                                )
                                save_failed = True
                                save_error = "助手回复保存失败，未写入聊天记录。"
                                batch.clear()
                                tool_message_starts.clear()
                                continue
                            persistence.append(
                                Stage(
                                    "persistence",
                                    "ok",
                                    (perf_counter() - started) * 1000,
                                )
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
            except Exception:
                unexpected_error = "本次运行失败，请重新查看聊天记录。"

            status: RunStatus
            error: str | None
            if unexpected_error is not None:
                status, error = "error", unexpected_error
            elif save_error is not None:
                status, error = "error", save_error
            else:
                assert ending is not None
                status, error = ending.status, ending.error

            trace = (
                traces[0]
                if traces
                else RunTrace(run_id, (), (Stage("run", "error", 0),), None, None, None)
            )
            warning = self.record(
                replace(trace, stages=(*stages, *trace.stages, *persistence))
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
        """按运行标识写入 JSON 轨迹，文件写入失败时返回可展示的警告。"""
        try:
            self.trace_dir.mkdir(parents=True, exist_ok=True)
            (self.trace_dir / f"{trace.run_id}.json").write_text(
                json.dumps(asdict(trace), indent=2) + "\n", encoding="utf-8"
            )
        except OSError:
            return "运行轨迹写入失败，请检查数据目录权限。"
        return None
