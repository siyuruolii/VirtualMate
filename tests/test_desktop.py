import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any


class DesktopTest(unittest.TestCase):
    def test_chat_survives_restart_and_new_conversations_are_isolated(self) -> None:
        with tempfile.TemporaryDirectory() as directory:

            def session(commands: list[dict[str, Any]]) -> list[Any]:
                environment = {**os.environ, "VIRTUALMATE_MODEL_MODE": "fixture"}
                process = subprocess.run(
                    [
                        sys.executable,
                        "-m",
                        "virtualmate.desktop",
                        "--data-dir",
                        directory,
                    ],
                    input="".join(
                        json.dumps({"id": index, **command}) + "\n"
                        for index, command in enumerate(commands)
                    ),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    env=environment,
                    check=True,
                )
                responses = [json.loads(line) for line in process.stdout.splitlines()]
                for response in responses:
                    self.assertNotIn("error", response)
                return [response["result"] for response in responses]

            role = session(
                [
                    {
                        "method": "roles.create",
                        "params": {"name": "小岚", "instructions": "温和地回答"},
                    }
                ]
            )[0]
            conversation = session(
                [{"method": "conversations.create", "params": {"role_id": role["id"]}}]
            )[0]
            result = session(
                [
                    {
                        "method": "chat.send",
                        "params": {
                            "conversation_id": conversation["id"],
                            "text": "今天有点累",
                        },
                    }
                ]
            )[0]
            self.assertIn("温和地回答", result["reply"]["text"])
            self.assertIn("1", result["reply"]["text"])
            restored = session(
                [
                    {"method": "roles.list"},
                    {"method": "conversations.list", "params": {"role_id": role["id"]}},
                    {
                        "method": "messages.list",
                        "params": {"conversation_id": conversation["id"]},
                    },
                    {
                        "method": "conversations.create",
                        "params": {"role_id": role["id"]},
                    },
                ]
            )
            self.assertEqual(restored[0][0]["name"], "小岚")
            self.assertEqual(restored[1][0]["id"], conversation["id"])
            self.assertEqual(
                [message["role"] for message in restored[2]], ["user", "assistant"]
            )
            new_reply = session(
                [
                    {
                        "method": "chat.send",
                        "params": {
                            "conversation_id": restored[3]["id"],
                            "text": "你好",
                        },
                    }
                ]
            )[0]
            self.assertIn("1", new_reply["reply"]["text"])
            traces = [
                json.loads(path.read_text(encoding="utf-8"))
                for path in Path(directory, "traces").glob("*.json")
            ]
            self.assertEqual(len(traces), 2)
            self.assertEqual(
                [s["name"] for s in traces[0]["stages"]],
                ["context", "model", "persistence"],
            )
            self.assertNotIn("今天有点累", json.dumps(traces, ensure_ascii=False))
