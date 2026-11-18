import argparse
import json
import os
import sqlite3
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

from openai import OpenAI, OpenAIError

from virtualmate.adapters.openai_chat import OpenAIChatModel
from virtualmate.agent import ModelInput, ModelReply
from virtualmate.application import Chat
from virtualmate.conversations import Conversations
from virtualmate.role_memory import RoleMemories
from virtualmate.roles import Roles
from virtualmate.storage import connect


class DesktopModel:
    def reply(self, request: ModelInput) -> ModelReply:
        if os.environ.get("VIRTUALMATE_MODEL_MODE") == "fixture":
            return ModelReply(
                f"{request.instructions} · 已收到 {len(request.messages)} 条消息。\n"
                "对话输入："
                + json.dumps(
                    [m.text for m in request.messages if m.role == "user"],
                    ensure_ascii=False,
                ),
                "fixture",
                10,
                5,
            )
        if not os.environ.get("OPENAI_API_KEY"):
            raise ValueError("请先配置 OPENAI_API_KEY，并重新打开应用。")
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
    connection = connect(args.data_dir / "virtualmate.sqlite3")
    roles = Roles(connection)
    conversations = Conversations(connection)
    memories = RoleMemories(connection)
    chat = Chat(
        roles, conversations, memories, DesktopModel(), args.data_dir / "traces"
    )

    def dispatch(method: str, params: dict[str, Any]) -> Any:
        match method:
            case "roles.list":
                return [asdict(role) for role in roles.list()]
            case "roles.create":
                return asdict(roles.create(params["name"], params["instructions"]))
            case "conversations.list":
                return [
                    asdict(c) for c in conversations.list_for_role(params["role_id"])
                ]
            case "conversations.create":
                roles.get(params["role_id"])
                return asdict(conversations.create(params["role_id"]))
            case "messages.list":
                return [
                    asdict(m) for m in conversations.messages(params["conversation_id"])
                ]
            case "chat.send":
                return asdict(chat.send(params["conversation_id"], params["text"]))
            case "memories.list":
                roles.get(params["role_id"])
                return [asdict(m) for m in memories.list_for_role(params["role_id"])]
            case "memories.add":
                roles.get(params["role_id"])
                return asdict(memories.add(params["role_id"], params["text"]))
            case "memories.update":
                return asdict(
                    memories.update(
                        params["role_id"], params["memory_id"], params["text"]
                    )
                )
            case "memories.delete":
                memories.delete(params["role_id"], params["memory_id"])
                return None
            case _:
                raise ValueError("未知操作。")

    try:
        for line in sys.stdin:
            request: dict[str, Any] = {}
            try:
                request = json.loads(line)
                if not isinstance(request, dict):
                    request = {}
                    raise ValueError("无效请求。")
                params = request.get("params", {})
                if not isinstance(params, dict) or not all(
                    isinstance(value, str) for value in params.values()
                ):
                    raise ValueError("无效参数。")
                result = dispatch(request["method"], request.get("params", {}))
                response = {"id": request["id"], "result": result}
            except ValueError as error:
                response = {"id": request.get("id"), "error": str(error)}
            except (OpenAIError, sqlite3.Error, KeyError, TypeError, OSError):
                response = {
                    "id": request.get("id"),
                    "error": "本次操作失败，请检查模型配置或本机数据目录后重试。",
                }
            print(json.dumps(response, ensure_ascii=True), flush=True)
    finally:
        connection.close()


if __name__ == "__main__":
    main()
