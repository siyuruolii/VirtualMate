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
    AgentEvent,
    Memory,
    MessageEnded,
    Model,
    RunEnded,
    RunStarted,
    RunTrace,
    Stage,
    run_turn,
)
from virtualmate.conversations import Conversations, MessageEntry
from virtualmate.messages import AssistantMessage, Message, TextContent, UserMessage
from virtualmate.role_memory import RoleMemories
from virtualmate.roles import Roles

type Recovery = Literal["continue", "retry"]


class ChatUpdate(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    role_id: str
    sequence: int
    event: AgentEvent
    entry: MessageEntry | None = None
    recovery: Recovery | None = None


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
    if isinstance(message, UserMessage):
        return "retry"
    if isinstance(message, AssistantMessage) and message.finish_reason in (
        "interrupted",
        "error",
        "length",
        "content_filter",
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
    ) -> None:
        self.roles = roles
        self.conversations = conversations
        self.memories = memories
        self.model = model
        self.trace_dir = trace_dir
        self.emit = emit
        self.active: dict[str, ActiveRun] = {}
        self.recovery: dict[str, Recovery | None] = {}
        self.sequence = 0

    def history(self, role_id: str) -> ChatHistory:
        self.roles.get(role_id)
        entries = self.conversations.entries_for_role(role_id)
        latest = entries[-1].message if entries else None
        return ChatHistory(
            entries=entries, recovery=self.recovery.get(role_id, recovery_for(latest))
        )

    def start(
        self, role_id: str, *, text: str | None = None, recovery: Recovery | None = None
    ) -> str:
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
        stop = asyncio.Event()
        task = asyncio.create_task(
            self.drive(
                role_id,
                role.soul,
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
        for run in self.active.values():
            if run.run_id == run_id:
                run.stop.set()
                return

    async def close(self) -> None:
        runs = tuple(self.active.values())
        for run in runs:
            run.stop.set()
        await asyncio.gather(*(run.task for run in runs))

    async def drive(
        self,
        role_id: str,
        soul: str,
        history: tuple[Message, ...],
        memories: tuple[Memory, ...],
        conversation_id: str,
        user_entry: MessageEntry | None,
        stages: tuple[Stage, ...],
        run_id: str,
        stop: asyncio.Event,
    ) -> None:
        traces: list[RunTrace] = []
        persistence: Stage | None = None
        saved_message: AssistantMessage | None = None
        ending: RunEnded | None = None
        try:
            async with aclosing(
                run_turn(
                    soul,
                    history,
                    model=self.model,
                    memories=memories,
                    record_trace=traces.append,
                    run_id=run_id,
                    stop=stop,
                )
            ) as stream:
                async for event in stream:
                    entry = user_entry if isinstance(event, RunStarted) else None
                    if isinstance(event, RunEnded):
                        ending = event
                        continue
                    if isinstance(event, MessageEnded):
                        started = perf_counter()
                        try:
                            entry = self.conversations.append(
                                conversation_id, event.message
                            )
                        except (sqlite3.Error, ValueError):
                            persistence = Stage(
                                "persistence",
                                "error",
                                (perf_counter() - started) * 1000,
                            )
                            continue
                        persistence = Stage(
                            "persistence", "ok", (perf_counter() - started) * 1000
                        )
                        saved_message = event.message
                    self.notify(role_id, event, entry=entry)
        except Exception:
            ending = RunEnded(
                run_id=run_id,
                status="error",
                error="本次运行失败，请重新查看聊天记录。",
            )
        finally:
            self.active.pop(role_id)

        assert ending is not None
        if persistence is not None and persistence.status == "error":
            ending = RunEnded(
                run_id=run_id,
                status="error",
                error="助手回复保存失败，未写入聊天记录。",
            )
        trace = (
            traces[0]
            if traces
            else RunTrace(run_id, (), (Stage("run", "error", 0),), None, None, None)
        )
        persisted = () if persistence is None else (persistence,)
        warning = self.record(
            replace(trace, stages=(*stages, *trace.stages, *persisted))
        )
        if warning:
            ending = ending.model_copy(update={"warning": warning})
        recovery = recovery_for(saved_message)
        if saved_message is None:
            recovery = (
                "retry" if ending.status == "error" else recovery_for(history[-1])
            )
        self.recovery[role_id] = recovery
        self.notify(role_id, ending, recovery=recovery)

    def notify(
        self,
        role_id: str,
        event: AgentEvent,
        *,
        entry: MessageEntry | None = None,
        recovery: Recovery | None = None,
    ) -> None:
        self.sequence += 1
        try:
            self.emit(
                ChatUpdate(
                    role_id=role_id,
                    sequence=self.sequence,
                    event=event,
                    entry=entry,
                    recovery=recovery,
                )
            )
        except Exception:
            # A detached consumer must not interrupt the model or the database commit.
            pass

    def record(self, trace: RunTrace) -> str | None:
        try:
            self.trace_dir.mkdir(parents=True, exist_ok=True)
            (self.trace_dir / f"{trace.run_id}.json").write_text(
                json.dumps(asdict(trace), indent=2) + "\n", encoding="utf-8"
            )
        except OSError:
            return "运行轨迹写入失败，请检查数据目录权限。"
        return None
