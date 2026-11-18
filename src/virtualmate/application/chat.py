import json
import sqlite3
from dataclasses import asdict, replace
from pathlib import Path
from time import perf_counter
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict

from virtualmate.agent import Memory, Model, RunTrace, Stage, run_turn
from virtualmate.conversations import Conversations
from virtualmate.messages import AssistantMessage, TextContent, UserMessage
from virtualmate.role_memory import RoleMemories
from virtualmate.roles import Roles


class SendResult(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    reply: AssistantMessage | None = None
    error: str | None = None
    warning: str | None = None


class Chat:
    def __init__(
        self,
        roles: Roles,
        conversations: Conversations,
        memories: RoleMemories,
        model: Model,
        trace_dir: Path,
    ) -> None:
        self.roles = roles
        self.conversations = conversations
        self.memories = memories
        self.model = model
        self.trace_dir = trace_dir

    def send(self, role_id: str, text: str) -> SendResult:
        role = self.roles.get(role_id)
        user = UserMessage(message_id=uuid4().hex, content=(TextContent(text=text),))
        history = self.conversations.entries_for_role(role.id)
        memories = tuple(
            Memory(memory.id, memory.text)
            for memory in self.memories.list_for_role(role.id)
        )

        started = perf_counter()
        try:
            conversation = self.conversations.for_role(role.id)
            self.conversations.append(conversation.id, user)
        except (sqlite3.Error, ValueError):
            failed = Stage(
                "user_persistence", "error", (perf_counter() - started) * 1000
            )
            self.record(RunTrace(uuid4().hex, (), (failed,), None, None, None))
            raise
        user_saved = Stage("user_persistence", "ok", (perf_counter() - started) * 1000)
        traces: list[RunTrace] = []
        try:
            reply = run_turn(
                role.soul,
                (*(entry.message for entry in history), user),
                model=self.model,
                record_trace=traces.append,
                memories=memories,
            )
        except Exception:
            trace = traces[0]
            warning = self.record(replace(trace, stages=(user_saved, *trace.stages)))
            return SendResult(
                error="消息已保存，模型回复失败，请检查模型配置。", warning=warning
            )

        started = perf_counter()
        status: Literal["ok", "error"] = "ok"
        try:
            self.conversations.append(conversation.id, reply)
        except (sqlite3.Error, ValueError):
            status = "error"
        trace = traces[0]
        saved = Stage("persistence", status, (perf_counter() - started) * 1000)
        warning = self.record(replace(trace, stages=(user_saved, *trace.stages, saved)))
        if status == "error":
            return SendResult(
                error="消息已保存，回复保存失败，请检查数据目录。", warning=warning
            )
        return SendResult(reply=reply, warning=warning)

    def record(self, trace: RunTrace) -> str | None:
        try:
            self.trace_dir.mkdir(parents=True, exist_ok=True)
            (self.trace_dir / f"{trace.run_id}.json").write_text(
                json.dumps(asdict(trace), indent=2) + "\n", encoding="utf-8"
            )
        except OSError:
            return "消息已保存，但运行轨迹写入失败，请检查数据目录权限。"
        return None
