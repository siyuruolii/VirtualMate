import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import assert_never
from uuid import uuid4

from openai import OpenAI
from pydantic import ValidationError

from virtualmate.adapters.openai_chat import OpenAIChatModel
from virtualmate.agent import ModelInput
from virtualmate.application import Chat
from virtualmate.conversations import Conversations
from virtualmate.messages import AssistantMessage, TextContent, Usage, message_text
from virtualmate.role_memory import RoleMemories
from virtualmate.roles import Roles
from virtualmate.storage import connect

from .protocol import (
    AddMemory,
    CreateRole,
    DeleteMemory,
    Failure,
    ForRole,
    Params,
    Request,
    Result,
    SendMessage,
    Success,
    UpdateMemory,
)


class DesktopModel:
    def reply(self, request: ModelInput) -> AssistantMessage:
        mode = os.environ.get("VIRTUALMATE_MODEL_MODE")
        if mode == "fixture-error":
            raise RuntimeError("private provider response")
        if mode == "fixture":
            text = (
                f"{request.instructions} · 已收到 {len(request.messages)} 条消息。\n"
                "对话输入："
                + json.dumps(
                    [message_text(m) for m in request.messages if m.role == "user"],
                    ensure_ascii=False,
                )
            )
            return AssistantMessage(
                message_id=uuid4().hex,
                content=(TextContent(text=text),),
                model="fixture",
                usage=Usage(input_tokens=10, output_tokens=5),
                finish_reason="stop",
            )
        if not os.environ.get("OPENAI_API_KEY"):
            raise ValueError("OPENAI_API_KEY is missing.")
        with OpenAI(
            base_url=os.environ.get("OPENAI_BASE_URL", "https://api.deepseek.com"),
            timeout=30,
            max_retries=0,
        ) as client:
            return OpenAIChatModel(
                client, os.environ.get("OPENAI_MODEL", "deepseek-flash")
            ).reply(request)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", type=Path, required=True)
    args = parser.parse_args()
    connection = connect(args.data_dir / "virtualmate-v2.sqlite3")
    roles = Roles(connection)
    conversations = Conversations(connection)
    memories = RoleMemories(connection)
    chat = Chat(
        roles, conversations, memories, DesktopModel(), args.data_dir / "traces"
    )

    def dispatch(request: Request) -> Result:
        match request.method:
            case "roles.list":
                Params.model_validate(request.params)
                return roles.list()
            case "roles.create":
                role = CreateRole.model_validate(request.params)
                return roles.create(role.name, role.soul)
            case "messages.list":
                role_id = ForRole.model_validate(request.params).role_id
                roles.get(role_id)
                return conversations.entries_for_role(role_id)
            case "chat.send":
                message = SendMessage.model_validate(request.params)
                return chat.send(message.role_id, message.text)
            case "memories.list":
                role_id = ForRole.model_validate(request.params).role_id
                roles.get(role_id)
                return memories.list_for_role(role_id)
            case "memories.add":
                addition = AddMemory.model_validate(request.params)
                roles.get(addition.role_id)
                return memories.add(addition.role_id, addition.text)
            case "memories.update":
                update = UpdateMemory.model_validate(request.params)
                return memories.update(update.role_id, update.memory_id, update.text)
            case "memories.delete":
                deletion = DeleteMemory.model_validate(request.params)
                memories.delete(deletion.role_id, deletion.memory_id)
                return None
        assert_never(request.method)

    try:
        for line in sys.stdin:
            request_id = None
            try:
                raw = json.loads(line)
                if isinstance(raw, dict) and type(raw.get("id")) is int:
                    request_id = raw["id"]
                request = Request.model_validate(raw)
                response: Success | Failure = Success(
                    id=request.id, result=dispatch(request)
                )
            except ValidationError:
                response = Failure(id=request_id, error="请求字段无效，请检查后重试。")
            except ValueError as error:
                response = Failure(id=request_id, error=str(error))
            except (sqlite3.Error, OSError):
                response = Failure(
                    id=request_id, error="本次操作失败，请检查本机数据目录后重试。"
                )
            payload = response.model_dump(
                mode="json", include=response.model_fields_set
            )
            print(json.dumps(payload, ensure_ascii=True), flush=True)
    finally:
        connection.close()


if __name__ == "__main__":
    main()
