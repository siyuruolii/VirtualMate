import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any


def session(
    directory: str, *commands: dict[str, Any], mode: str = "fixture"
) -> list[dict[str, Any]]:
    environment = {**os.environ, "VIRTUALMATE_MODEL_MODE": mode}
    environment.pop("OPENAI_API_KEY", None)
    with subprocess.Popen(
        [sys.executable, "-m", "virtualmate.desktop", "--data-dir", directory],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        env=environment,
    ) as process:
        assert process.stdin and process.stdout
        responses: list[dict[str, Any]] = []
        try:
            for index, request in enumerate(commands):
                process.stdin.write(json.dumps({"id": index, **request}) + "\n")
                process.stdin.flush()
                response = json.loads(process.stdout.readline())
                assert response["id"] == index
                responses.append(response)
                if request["method"] != "chat.send" or "error" in response:
                    continue
                run_id = response["result"]
                reply = None
                while True:
                    update = json.loads(process.stdout.readline())["update"]
                    event = update["event"]
                    outcome = update["outcome"]
                    if event is not None:
                        assert event["run_id"] == run_id
                        if event["type"] == "message_end":
                            reply = event["message"]
                    if outcome is not None:
                        assert outcome["run_id"] == run_id
                        response.update(reply=reply, terminal=outcome)
                        break
        finally:
            process.stdin.close()
        return responses


def command(method: str, **params: Any) -> dict[str, Any]:
    return {"method": method, "params": params}


class DesktopTest(unittest.TestCase):
    def test_persists_input_before_model_and_restores_order(self) -> None:
        with tempfile.TemporaryDirectory() as directory:

            def call(method: str, **params: Any) -> Any:
                return session(directory, command(method, **params))[0]["result"]

            role = call("roles.create", name=" 小岚 ", soul="温和地回答")
            self.assertEqual(role["name"], "小岚")
            self.assertEqual(call("roles.list"), [role])
            role_id = role["id"]

            failed = session(
                directory,
                command("chat.send", role_id=role_id, text="  先保存我\n"),
                mode="fixture-error",
            )[0]
            self.assertIsNone(failed["reply"])
            self.assertTrue(failed["terminal"]["error"])
            self.assertNotIn("private provider response", failed["terminal"]["error"])
            history = call("messages.list", role_id=role_id)
            self.assertEqual(len(history), 1)
            self.assertEqual(
                history[0]["message"]["content"][0]["text"], "  先保存我\n"
            )
            self.assertEqual(history[0]["message"]["role"], "user")
            self.assertNotEqual(
                history[0]["entry_id"], history[0]["message"]["message_id"]
            )

            reply = session(
                directory, command("chat.send", role_id=role_id, text="继续聊")
            )[0]["reply"]
            restored = call("messages.list", role_id=role_id)
            self.assertEqual(restored[0], history[0])
            self.assertEqual([item["position"] for item in restored], [1, 2, 3])
            self.assertTrue(
                all(
                    item["conversation_id"] == history[0]["conversation_id"]
                    for item in restored
                )
            )
            self.assertEqual(restored[2]["message"], reply)
            self.assertIn("温和地回答 · 已收到 2 条消息", reply["content"][0]["text"])
            self.assertEqual(reply["usage"], {"input_tokens": 10, "output_tokens": 5})
            self.assertEqual(reply["finish_reason"], "stop")

            traces = [
                json.loads(path.read_text(encoding="utf-8"))
                for path in Path(directory, "traces").glob("*.json")
            ]
            self.assertEqual(len(traces), 2)
            failure = next(trace for trace in traces if trace["model"] is None)
            self.assertEqual(
                failure["message_ids"], [history[0]["message"]["message_id"]]
            )
            self.assertEqual(
                [(stage["name"], stage["status"]) for stage in failure["stages"]],
                [("user_persistence", "ok"), ("context", "ok"), ("model", "error")],
            )
            self.assertNotIn("先保存我", json.dumps(traces, ensure_ascii=False))

    def test_protocol_rejects_missing_wrong_type_and_unknown_fields(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            responses = session(
                directory,
                command("roles.create", name="测试"),
                command("roles.create", name=123, soul="务实"),
                command("roles.create", name="测试", soul="务实", extra="不允许"),
                command("roles.list", extra="不允许"),
                command("chat.send", role_id="x", text=" \n "),
                command("conversations.create", role_id="x"),
                {**command("roles.list"), "extra": "不允许"},
                command("roles.list"),
            )
            for rejected in responses[:-1]:
                self.assertIn("error", rejected)
            self.assertEqual(responses[-1]["result"], [])
