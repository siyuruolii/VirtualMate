import json
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from time import perf_counter
from typing import Literal
from uuid import uuid4

from virtualmate.agent import Memory, Message, Model, RunTrace, Stage, run_turn
from virtualmate.conversations import Conversations, StoredMessage
from virtualmate.role_memory import RoleMemories
from virtualmate.roles import Roles


@dataclass(frozen=True)
class SendResult:
    reply: StoredMessage
    warning: str | None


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

    def send(self, conversation_id: str, text: str) -> SendResult:
        text = text.strip()
        if not text:
            raise ValueError("请输入消息。")
        conversation = self.conversations.get(conversation_id)
        role = self.roles.get(conversation.role_id)
        history = self.conversations.messages(conversation_id)
        user = StoredMessage(uuid4().hex, "user", text)
        messages = tuple(
            Message(
                message.id,
                "user" if message.role == "user" else "assistant",
                message.text,
            )
            for message in [*history, user]
        )
        memories = tuple(
            Memory(memory.id, memory.text)
            for memory in self.memories.list_for_role(role.id)
        )
        traces: list[RunTrace] = []
        try:
            reply = run_turn(
                role.instructions,
                messages,
                model=self.model,
                record_trace=traces.append,
                memories=memories,
            )
        except Exception:
            self.record(traces[0])
            raise
        assistant = StoredMessage(uuid4().hex, "assistant", reply.text)
        started = perf_counter()
        status: Literal["ok", "error"] = "error"
        try:
            self.conversations.save_turn(conversation_id, user, assistant)
            status = "ok"
        finally:
            trace = replace(
                traces[0],
                stages=(
                    *traces[0].stages,
                    Stage("persistence", status, (perf_counter() - started) * 1000),
                ),
            )
            warning = self.record(trace)
        return SendResult(assistant, warning)

    def record(self, trace: RunTrace) -> str | None:
        try:
            self.trace_dir.mkdir(parents=True, exist_ok=True)
            (self.trace_dir / f"{trace.run_id}.json").write_text(
                json.dumps(asdict(trace), indent=2) + "\n", encoding="utf-8"
            )
        except OSError:
            return "聊天已保存，但运行轨迹写入失败，请检查数据目录权限。"
        return None
