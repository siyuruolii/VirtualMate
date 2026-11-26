import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from typing import IO, Any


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


def send_and_read_response(
    stdin: IO[str],
    stdout: IO[str],
    request_id: int,
    method: str,
    **params: Any,
) -> dict[str, Any]:
    stdin.write(
        json.dumps({"id": request_id, "method": method, "params": params}) + "\n"
    )
    stdin.flush()
    while True:
        payload = json.loads(stdout.readline())
        if "update" in payload:
            continue
        assert payload["id"] == request_id
        return dict(payload)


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

    def test_role_crud_optional_fields_blank_normalization_and_cascade_delete(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            responses = session(
                directory,
                command(
                    "roles.create",
                    name=" 小岚 ",
                    soul=" 温和地回答 ",
                    summary="  温柔陪伴  ",
                    relationship=" 挚友 ",
                    example_dialogue="  用户：在吗\n小岚：一直都在。  ",
                ),
                command(
                    "roles.create",
                    name="阿衡",
                    soul="冷静克制",
                    summary="   ",
                    relationship="\n\t",
                    example_dialogue=" ",
                ),
            )
            role_a = responses[0]["result"]
            role_b = responses[1]["result"]
            self.assertEqual(role_a["name"], "小岚")
            self.assertEqual(role_a["soul"], "温和地回答")
            self.assertEqual(role_a["summary"], "温柔陪伴")
            self.assertEqual(role_a["relationship"], "挚友")
            self.assertEqual(role_a["example_dialogue"], "用户：在吗\n小岚：一直都在。")
            self.assertIsNone(role_b["summary"])
            self.assertIsNone(role_b["relationship"])
            self.assertIsNone(role_b["example_dialogue"])

            fetched, memory_res, first_chat = session(
                directory,
                command("roles.get", role_id=role_a["id"]),
                command("memories.add", role_id=role_a["id"], text="喜欢热茶"),
                command("chat.send", role_id=role_a["id"], text="第一句"),
            )
            self.assertEqual(fetched["result"], role_a)
            self.assertEqual(memory_res["result"]["text"], "喜欢热茶")
            self.assertEqual(first_chat["terminal"]["status"], "ok")

            updated_res, second_chat, memories_after = session(
                directory,
                command(
                    "roles.update",
                    role_id=role_a["id"],
                    name=" 阿岚 ",
                    soul=" 干脆利落 ",
                    summary="  新版简介  ",
                    relationship=" 搭档 ",
                    example_dialogue="  用户：走吗\n阿岚：马上出发。  ",
                ),
                command("chat.send", role_id=role_a["id"], text="第二句"),
                command("memories.list", role_id=role_a["id"]),
            )
            updated = updated_res["result"]
            self.assertEqual(updated["id"], role_a["id"])
            self.assertEqual(updated["created_at"], role_a["created_at"])
            self.assertEqual(updated["name"], "阿岚")
            self.assertEqual(updated["summary"], "新版简介")
            reply_text = second_chat["reply"]["content"][0]["text"]
            self.assertIn("阿岚", reply_text)
            self.assertIn("干脆利落", reply_text)
            self.assertIn("搭档", reply_text)
            self.assertIn("马上出发。", reply_text)
            self.assertIn("喜欢热茶", reply_text)
            self.assertNotIn("新版简介", reply_text)
            self.assertIn("已收到 3 条消息", reply_text)
            self.assertEqual(
                [item["text"] for item in memories_after["result"]], ["喜欢热茶"]
            )

            cleared_res, listed_res, deleted_res, after_delete_list, missing_get = (
                session(
                    directory,
                    command(
                        "roles.update",
                        role_id=role_a["id"],
                        name="阿岚",
                        soul="干脆利落",
                        summary="   ",
                    ),
                    command("roles.list"),
                    command("roles.delete", role_id=role_a["id"]),
                    command("roles.list"),
                    command("roles.get", role_id=role_a["id"]),
                )
            )
            self.assertIsNone(cleared_res["result"]["summary"])
            self.assertIsNone(cleared_res["result"]["relationship"])
            self.assertIsNone(cleared_res["result"]["example_dialogue"])
            self.assertEqual(
                [item["id"] for item in listed_res["result"]],
                [role_a["id"], role_b["id"]],
            )
            self.assertIsNone(deleted_res["result"])
            self.assertEqual(after_delete_list["result"], [role_b])
            self.assertIn("error", missing_get)

            with closing(
                sqlite3.connect(Path(directory) / "virtualmate-v3.sqlite3")
            ) as db:
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM conversations").fetchone()[0], 0
                )
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM message_entries").fetchone()[0], 0
                )
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM role_memories").fetchone()[0], 0
                )

    def test_role_protocol_rejects_invalid_types_and_unknown_fields(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            created = session(
                directory, command("roles.create", name="测试", soul="务实")
            )[0]["result"]
            role_id = created["id"]
            responses = session(
                directory,
                command("roles.create", name="测试", soul="务实", summary=123),
                command("roles.create", name="测试", soul="务实", summary="a\nb"),
                command("roles.create", name="测试", soul="务实", relationship=False),
                command("roles.create", name="测试", soul="务实", example_dialogue=456),
                command("roles.get"),
                command("roles.get", role_id=123),
                command("roles.get", role_id=role_id, extra="不允许"),
                command("roles.update", role_id=role_id, name="测试"),
                command(
                    "roles.update",
                    role_id=role_id,
                    name="测试",
                    soul="务实",
                    summary=123,
                ),
                command(
                    "roles.update",
                    role_id=role_id,
                    name="测试",
                    soul="务实",
                    summary="a\nb",
                ),
                command(
                    "roles.update",
                    role_id=role_id,
                    name="测试",
                    soul="务实",
                    extra="不允许",
                ),
                command("roles.delete"),
                command("roles.delete", role_id=123),
                command("roles.delete", role_id=role_id, extra="不允许"),
                command("roles.get", role_id=role_id),
            )
            for rejected in responses[:-1]:
                self.assertIn("error", rejected)
            self.assertEqual(responses[-1]["result"], created)

    def test_running_role_rejects_update_and_delete_over_subprocess(self) -> None:
        model_started = threading.Event()
        finish_model = threading.Event()
        server_errors: list[BaseException] = []

        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]

        def serve_model() -> None:
            try:
                conn, _ = server.accept()
                with conn:
                    reader = conn.makefile("r", encoding="utf-8")
                    writer = conn.makefile("w", encoding="utf-8")
                    reader.readline()
                    model_started.set()
                    finish_model.wait(timeout=10)
                    for event in (
                        {"type": "response_start", "model": "fixture"},
                        {"type": "text_delta", "delta": "ok"},
                        {
                            "type": "response_end",
                            "message": {},
                            "finish_reason": "stop",
                        },
                    ):
                        writer.write(json.dumps(event) + "\n")
                    writer.flush()
            except BaseException as exc:  # pragma: no cover
                server_errors.append(exc)

        thread = threading.Thread(target=serve_model, daemon=True)
        thread.start()

        try:
            with tempfile.TemporaryDirectory() as directory:
                environment = {
                    **os.environ,
                    "VIRTUALMATE_MODEL_MODE": "fixture-controlled",
                    "VIRTUALMATE_MODEL_FIXTURE_PORT": str(port),
                }
                environment.pop("OPENAI_API_KEY", None)
                with subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        "virtualmate.desktop",
                        "--data-dir",
                        directory,
                    ],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    env=environment,
                ) as process:
                    assert process.stdin and process.stdout
                    try:
                        role_a = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            1,
                            "roles.create",
                            name="小岚",
                            soul="温和",
                        )["result"]
                        role_b = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            2,
                            "roles.create",
                            name="阿衡",
                            soul="冷静",
                        )["result"]

                        send_res = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            3,
                            "chat.send",
                            role_id=role_a["id"],
                            text="请稍等",
                        )
                        run_id = send_res["result"]
                        self.assertTrue(model_started.wait(timeout=5))

                        get_a = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            4,
                            "roles.get",
                            role_id=role_a["id"],
                        )
                        self.assertEqual(get_a["result"], role_a)

                        blocked_update = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            5,
                            "roles.update",
                            role_id=role_a["id"],
                            name="小岚改",
                            soul="新灵魂",
                        )
                        self.assertEqual(
                            blocked_update["error"],
                            "当前角色正在回复，暂时无法编辑角色。",
                        )

                        blocked_delete = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            6,
                            "roles.delete",
                            role_id=role_a["id"],
                        )
                        self.assertEqual(
                            blocked_delete["error"],
                            "当前角色正在回复，暂时无法删除角色。",
                        )

                        updated_b = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            7,
                            "roles.update",
                            role_id=role_b["id"],
                            name="阿衡改",
                            soul="更冷静",
                        )
                        self.assertEqual(updated_b["result"]["name"], "阿衡改")

                        deleted_b = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            8,
                            "roles.delete",
                            role_id=role_b["id"],
                        )
                        self.assertIsNone(deleted_b["result"])

                        finish_model.set()
                        while True:
                            payload = json.loads(process.stdout.readline())
                            update = payload.get("update")
                            if update and update["outcome"] is not None:
                                self.assertEqual(update["outcome"]["run_id"], run_id)
                                self.assertEqual(update["outcome"]["status"], "ok")
                                break

                        unblocked_update = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            9,
                            "roles.update",
                            role_id=role_a["id"],
                            name="完成后改名",
                            soul="完成后灵魂",
                        )
                        self.assertEqual(
                            unblocked_update["result"]["name"], "完成后改名"
                        )
                    finally:
                        finish_model.set()
                        process.stdin.close()
                    self.assertEqual(process.wait(timeout=5), 0)
        finally:
            server.close()
            thread.join(timeout=5)
        self.assertEqual(server_errors, [])
