import base64
import json
import os
import re
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from typing import IO, Any

from pydantic import ValidationError

from virtualmate.agent.events import ModelRetryEvent, TurnEndEvent
from virtualmate.application import ChatHistory, ChatUpdate
from virtualmate.desktop.protocol import Notification, Request, Success
from virtualmate.evaluation.session import (
    ControlledFixtureServer,
    ScriptedToolCall,
    ScriptedTurn,
)
from virtualmate.inbox import EventInbox
from virtualmate.roles import Roles
from virtualmate.storage import connect
from virtualmate.tasks import BackgroundTaskView, TaskRegistry
from virtualmate.traces import TraceStore, close_traces, connect_traces

AVATAR_RE = re.compile(r"^[0-9a-f]{32}\.(png|jpg|webp)\Z")
MAX_AVATAR_BYTES = 2 * 1024 * 1024
MAX_BASE64_CHARS = 4_000_000


def make_png_bytes(
    width: int = 16, height: int = 16, *, total_bytes: int | None = None
) -> bytes:
    header = (
        b"\x89PNG\r\n\x1a\n"
        + struct.pack(">I", 13)
        + b"IHDR"
        + struct.pack(">II", width, height)
        + b"\x08\x02\x00\x00\x00\x00\x00\x00\x00"
    )
    if total_bytes is None:
        return header
    assert total_bytes >= len(header)
    return header + b"\x00" * (total_bytes - len(header))


def session(
    directory: str,
    *commands: dict[str, Any],
    mode: str = "fixture",
    env: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    environment = {**os.environ, "VIRTUALMATE_MODEL_MODE": mode}
    environment.pop("OPENAI_API_KEY", None)
    environment.pop("VIRTUALMATE_TRACE_CAPTURE_CONTENT", None)
    if env is not None:
        environment.update(env)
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
            self.assertIn("温和地回答", reply["content"][0]["text"])
            self.assertIn("已收到 2 条消息。", reply["content"][0]["text"])
            self.assertEqual(
                reply["usage"],
                {"input_tokens": 10, "output_tokens": 5, "cached_tokens": None},
            )
            self.assertEqual(reply["finish_reason"], "stop")

            trace_conn = connect_traces(Path(directory) / "traces.sqlite3")
            try:
                runs = TraceStore(trace_conn).list_runs()
                self.assertEqual(len(runs), 2)
                failure = next(run for run in runs if run.status == "error")
                self.assertEqual(failure.stop_reason, "model_error")
                self.assertEqual(
                    failure.message_ids, (history[0]["message"]["message_id"],)
                )
                self.assertEqual(
                    [(span.operation, span.status) for span in failure.spans],
                    [
                        ("invoke_agent", "error"),
                        ("user_persistence", "ok"),
                        ("context", "ok"),
                        ("chat", "error"),
                    ],
                )
                for run in runs:
                    self.assertFalse(run.content_captured)
                    self.assertTrue(all(span.payload is None for span in run.spans))
                self.assertNotIn(
                    "先保存我",
                    "".join(run.model_dump_json() for run in runs),
                )
                raw_rows = trace_conn.execute("SELECT * FROM spans").fetchall()
                self.assertTrue(all(row["payload_json"] is None for row in raw_rows))
                self.assertNotIn("先保存我", str([tuple(row) for row in raw_rows]))
            finally:
                close_traces(trace_conn)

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
                sqlite3.connect(Path(directory) / "virtualmate-v9.sqlite3")
            ) as db:
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM conversations").fetchone()[0], 0
                )
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM conversation_entries").fetchone()[
                        0
                    ],
                    0,
                )
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM role_memories").fetchone()[0], 0
                )

            trace_conn = connect_traces(Path(directory) / "traces.sqlite3")
            try:
                preserved_runs = TraceStore(trace_conn).list_runs(role_id=role_a["id"])
                self.assertEqual(len(preserved_runs), 2)
            finally:
                close_traces(trace_conn)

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
                command("roles.create", name="测试", soul="务实", capabilities={}),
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
                command(
                    "roles.update",
                    role_id=role_id,
                    name="测试",
                    soul="务实",
                    capabilities={},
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

    def test_role_avatars_create_update_delete_and_startup_prune_over_subprocess(
        self,
    ) -> None:
        exact_2mib_png = make_png_bytes(total_bytes=MAX_AVATAR_BYTES)
        exact_2mib_b64 = base64.b64encode(exact_2mib_png).decode("ascii")
        over_2mib_b64 = base64.b64encode(
            make_png_bytes(total_bytes=MAX_AVATAR_BYTES + 1)
        ).decode("ascii")
        over_chars_b64 = "A" * (MAX_BASE64_CHARS + 1)
        webp_b64 = base64.b64encode(
            b"RIFF\x00\x00\x00\x00WEBPVP8 \x00\x00\x00\x00"
        ).decode("ascii")

        with tempfile.TemporaryDirectory() as directory:
            avatars_dir = Path(directory) / "avatars"

            (
                created_res,
                over_bytes_res,
                over_chars_res,
                listed_res,
                fetched_res,
            ) = session(
                directory,
                command(
                    "roles.create",
                    name="带头像角色",
                    soul="温和",
                    avatar_base64=exact_2mib_b64,
                ),
                command(
                    "roles.create",
                    name="超限字节",
                    soul="温和",
                    avatar_base64=over_2mib_b64,
                ),
                command(
                    "roles.create",
                    name="超限字符",
                    soul="温和",
                    avatar_base64=over_chars_b64,
                ),
                command("roles.list"),
                # placeholder replaced below after knowing role_id
                command("roles.list"),
            )

            role = created_res["result"]
            avatar_1 = role["avatar"]
            self.assertIsNotNone(avatar_1)
            assert isinstance(avatar_1, str)
            self.assertRegex(avatar_1, AVATAR_RE)
            self.assertTrue(avatar_1.endswith(".png"))
            self.assertEqual((avatars_dir / avatar_1).read_bytes(), exact_2mib_png)

            self.assertEqual(over_bytes_res["error"], "头像图片不能超过 2 MB。")
            self.assertIn("error", over_chars_res)
            self.assertNotIn("AAAA", over_chars_res["error"])

            self.assertEqual(listed_res["result"], [role])
            self.assertEqual(fetched_res["result"], [role])

            got_res, keep_omitted_res, invalid_remove_res, invalid_replace_res = (
                session(
                    directory,
                    command("roles.get", role_id=role["id"]),
                    command(
                        "roles.update",
                        role_id=role["id"],
                        name="改名不改头像",
                        soul="依然温和",
                    ),
                    command(
                        "roles.update",
                        role_id=role["id"],
                        name="非法移除",
                        soul="温和",
                        avatar={"kind": "remove", "base64": webp_b64},
                    ),
                    command(
                        "roles.update",
                        role_id=role["id"],
                        name="非法替换",
                        soul="温和",
                        avatar={"kind": "replace", "base64": ""},
                    ),
                )
            )
            self.assertEqual(got_res["result"]["avatar"], avatar_1)
            self.assertEqual(keep_omitted_res["result"]["avatar"], avatar_1)
            self.assertTrue((avatars_dir / avatar_1).is_file())
            self.assertIn("error", invalid_remove_res)
            self.assertIn("error", invalid_replace_res)

            (replaced_res,) = session(
                directory,
                command(
                    "roles.update",
                    role_id=role["id"],
                    name="替换头像",
                    soul="依然温和",
                    avatar={"kind": "replace", "base64": webp_b64},
                ),
            )
            avatar_2 = replaced_res["result"]["avatar"]
            self.assertRegex(avatar_2, AVATAR_RE)
            self.assertTrue(avatar_2.endswith(".webp"))
            self.assertNotEqual(avatar_2, avatar_1)
            self.assertFalse((avatars_dir / avatar_1).exists())
            self.assertTrue((avatars_dir / avatar_2).is_file())

            # Place an orphan managed file and restart backend to verify startup prune_orphans
            orphan_file = avatars_dir / "0123456789abcdef0123456789abcdef.png"
            orphan_file.write_bytes(make_png_bytes())
            non_managed_file = avatars_dir / "note.txt"
            non_managed_file.write_text("keep", encoding="utf-8")

            restarted_list, removed_res, deleted_res = session(
                directory,
                command("roles.list"),
                command(
                    "roles.update",
                    role_id=role["id"],
                    name="移除头像",
                    soul="依然温和",
                    avatar={"kind": "remove"},
                ),
                command("roles.delete", role_id=role["id"]),
            )
            self.assertEqual(restarted_list["result"][0]["avatar"], avatar_2)
            self.assertFalse(orphan_file.exists())
            self.assertTrue(non_managed_file.exists())
            self.assertIsNone(removed_res["result"]["avatar"])
            self.assertIsNone(deleted_res["result"])
            self.assertFalse((avatars_dir / avatar_2).exists())

    def test_trace_capture_content_env_flag_and_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            role = session(
                directory,
                command("roles.create", name="小岚", soul="温和"),
            )[0]["result"]
            role_id = role["id"]

            default_res = session(
                directory,
                command(
                    "chat.send",
                    role_id=role_id,
                    text="普通问题 sk-secret1234567890",
                ),
            )[0]
            captured_res = session(
                directory,
                command(
                    "chat.send",
                    role_id=role_id,
                    text="opt-in sk-secret1234567890 " + ("z" * 2050),
                ),
                env={"VIRTUALMATE_TRACE_CAPTURE_CONTENT": " true "},
            )[0]

            trace_conn = connect_traces(Path(directory) / "traces.sqlite3")
            try:
                store = TraceStore(trace_conn)
                default_trace = store.get_run(default_res["result"])
                captured_trace = store.get_run(captured_res["result"])
                assert default_trace is not None
                assert captured_trace is not None
                self.assertFalse(default_trace.content_captured)
                self.assertTrue(
                    all(span.payload is None for span in default_trace.spans)
                )
                self.assertNotIn("普通问题", default_trace.model_dump_json())

                self.assertTrue(captured_trace.content_captured)
                self.assertTrue(
                    any(span.payload is not None for span in captured_trace.spans)
                )
                captured_json = captured_trace.model_dump_json()
                self.assertNotIn("sk-secret1234567890", captured_json)
                self.assertIn("<REDACTED>", captured_json)
                self.assertIn("... [truncated ", captured_json)
            finally:
                close_traces(trace_conn)

    def test_model_context_window_env_validation_and_observable_pruning(self) -> None:
        # Invalid VIRTUALMATE_MODEL_CONTEXT_WINDOW values fail fast on subprocess startup
        with tempfile.TemporaryDirectory() as directory:
            for invalid in ("0", "-100", "abc", "12.5"):
                with self.subTest(invalid=invalid):
                    env = {
                        **os.environ,
                        "VIRTUALMATE_MODEL_MODE": "fixture",
                        "VIRTUALMATE_MODEL_CONTEXT_WINDOW": invalid,
                    }
                    env.pop("OPENAI_API_KEY", None)
                    completed = subprocess.run(
                        [
                            sys.executable,
                            "-m",
                            "virtualmate.desktop",
                            "--data-dir",
                            directory,
                        ],
                        input="",
                        text=True,
                        encoding="utf-8",
                        capture_output=True,
                        env=env,
                    )
                    self.assertNotEqual(completed.returncode, 0)
                    self.assertIn("VIRTUALMATE_MODEL_CONTEXT_WINDOW", completed.stderr)

        # Compare observable pruning behavior over real desktop subprocess:
        # VIRTUALMATE_MODEL_CONTEXT_WINDOW=2000 (high=1000) prunes a 3,600-char read result,
        # whereas default window (64K -> high=32K) sends the full result verbatim.
        large_content = "LOG_LINE_0123456789 " * 180  # 3,600 ASCII chars (~900 tokens)
        for window_env, expect_pruned in (("2000", True), (None, False)):
            with (
                self.subTest(window_env=window_env),
                tempfile.TemporaryDirectory() as directory,
            ):
                project_root = Path(directory) / "project"
                workspace = project_root / ".virtualmate" / "workspace"
                large_file = workspace / "notes" / "large.txt"
                large_file.parent.mkdir(parents=True, exist_ok=True)
                large_file.write_text(large_content, encoding="utf-8", newline="\n")

                turns = (
                    ScriptedTurn(
                        model="fixture",
                        tool_calls=(
                            ScriptedToolCall(
                                tool_call_id="desk-read-1",
                                name="read_file",
                                arguments={"path": "notes/large.txt"},
                            ),
                        ),
                    ),
                    ScriptedTurn(
                        model="fixture",
                        text_deltas=("已读取大日志。",),
                    ),
                    ScriptedTurn(
                        model="fixture",
                        text_deltas=("第二轮回复完成。",),
                    ),
                )
                with ControlledFixtureServer(turns) as server:
                    env_overrides: dict[str, str] = {
                        "VIRTUALMATE_MODEL_FIXTURE_PORT": str(server.port),
                        "VIRTUALMATE_PROJECT_ROOT": str(project_root.resolve()),
                    }
                    if window_env is not None:
                        env_overrides["VIRTUALMATE_MODEL_CONTEXT_WINDOW"] = window_env
                    else:
                        env_overrides["VIRTUALMATE_MODEL_CONTEXT_WINDOW"] = ""

                    created = session(
                        directory,
                        command(
                            "roles.create",
                            name="小岚",
                            soul="温和",
                        ),
                        mode="fixture-controlled",
                        env=env_overrides,
                    )[0]["result"]
                    role_id = created["id"]
                    responses = session(
                        directory,
                        command("chat.send", role_id=role_id, text="请读取日志"),
                        command("chat.send", role_id=role_id, text="继续讨论"),
                        command("messages.list", role_id=role_id),
                        mode="fixture-controlled",
                        env=env_overrides,
                    )
                    self.assertEqual(responses[0]["terminal"]["status"], "ok")
                    self.assertEqual(responses[1]["terminal"]["status"], "ok")
                    turn2_request = server.requests[-1]

                turn2_tool_messages = [
                    msg for msg in turn2_request["messages"] if msg["role"] == "tool"
                ]
                self.assertEqual(len(turn2_tool_messages), 1)
                delivered_text = "".join(
                    block["text"]
                    for block in turn2_tool_messages[0]["content"]
                    if block["type"] == "text"
                )
                if expect_pruned:
                    self.assertIn("历史工具输出已省略", delivered_text)
                    self.assertIn("tool=read_file", delivered_text)
                    self.assertIn("path=notes/large.txt", delivered_text)
                    self.assertNotIn("LOG_LINE_0123456789", delivered_text)
                else:
                    self.assertNotIn("历史工具输出已省略", delivered_text)
                    self.assertIn(large_content, delivered_text)

                # UI history always keeps full original text regardless of window override
                history_entries = responses[2]["result"]
                history_tool = next(
                    entry["message"]
                    for entry in history_entries
                    if entry["message"]["role"] == "tool"
                )
                history_text = "".join(
                    block["text"]
                    for block in history_tool["content"]
                    if block["type"] == "text"
                )
                self.assertEqual(
                    history_text,
                    f"     1→{large_content}\n[第 1–1 行 / 共 1 行 / {len(large_content.encode('utf-8'))} B（已到文件末尾）]",
                )

    def test_desktop_compaction_events_preserve_full_history_and_support_cancel(
        self,
    ) -> None:
        """验证桌面子进程支持摘要压缩事件推送、无损历史保留以及压缩期间 chat.stop 取消。"""
        with tempfile.TemporaryDirectory() as directory:
            # 1) Compaction flow over desktop subprocess with VIRTUALMATE_MODEL_CONTEXT_WINDOW=4000
            # (L1 high=2000, L2 trigger=3000, keep_recent=1000, min_prefix=1000)
            turns = [
                ScriptedTurn(model="fixture", text_deltas=("答1 " + ("甲" * 500),)),
                ScriptedTurn(model="fixture", text_deltas=("答2 " + ("乙" * 500),)),
                ScriptedTurn(model="fixture", text_deltas=("答3 " + ("丙" * 300),)),
                ScriptedTurn(model="fixture", text_deltas=("答4 " + ("丁" * 200),)),
                ScriptedTurn(
                    model="fixture",
                    text_deltas=("### 关键事实与用户决策\n- 桌面端摘要已生成",),
                ),
                ScriptedTurn(model="fixture", text_deltas=("压缩后答5",)),
                ScriptedTurn(model="fixture", text_deltas=("重启后答6",)),
            ]

            def on_compaction_flow_request(
                _index: int, payload: dict[str, Any]
            ) -> ScriptedTurn:
                instructions = str(payload.get("instructions", ""))
                if "长期记忆提取器" in instructions:
                    return ScriptedTurn(
                        model="fixture", text_deltas=('{"operations": []}',)
                    )
                return turns.pop(0)

            with ControlledFixtureServer(
                on_request=on_compaction_flow_request
            ) as server:
                env_overrides = {
                    "VIRTUALMATE_MODEL_FIXTURE_PORT": str(server.port),
                    "VIRTUALMATE_MODEL_CONTEXT_WINDOW": "4000",
                }
                role = session(
                    directory,
                    command("roles.create", name="小岚", soul="温和"),
                    mode="fixture-controlled",
                    env=env_overrides,
                )[0]["result"]
                role_id = role["id"]

                # Turns 1-4 stay below 3000 trigger_tokens (~2600 total)
                session(
                    directory,
                    command("chat.send", role_id=role_id, text="问1 " + ("戌" * 400)),
                    command("chat.send", role_id=role_id, text="问2 " + ("己" * 400)),
                    command("chat.send", role_id=role_id, text="问3 " + ("庚" * 200)),
                    command("chat.send", role_id=role_id, text="问4 " + ("辛" * 200)),
                    mode="fixture-controlled",
                    env=env_overrides,
                )

                # Turn 5 crosses 3000 trigger_tokens -> compaction_start / compaction_end + reply
                env = {
                    **os.environ,
                    "VIRTUALMATE_MODEL_MODE": "fixture-controlled",
                    **env_overrides,
                }
                env.pop("OPENAI_API_KEY", None)
                seen_compaction_events: list[dict[str, Any]] = []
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
                    env=env,
                ) as process:
                    assert process.stdin and process.stdout
                    try:
                        send_res = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            10,
                            "chat.send",
                            role_id=role_id,
                            text="触发压缩的第五句 " + ("壬" * 500),
                        )
                        run_id = send_res["result"]
                        while True:
                            update = json.loads(process.stdout.readline())["update"]
                            ev = update.get("event")
                            if ev and ev["type"] in (
                                "compaction_start",
                                "compaction_end",
                            ):
                                seen_compaction_events.append(ev)
                            if update.get("outcome") is not None:
                                self.assertEqual(update["outcome"]["run_id"], run_id)
                                self.assertEqual(update["outcome"]["status"], "ok")
                                break
                        listed = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            11,
                            "messages.list",
                            role_id=role_id,
                        )["result"]
                    finally:
                        process.stdin.close()
                    self.assertEqual(process.wait(timeout=5), 0)

                self.assertEqual(
                    [ev["type"] for ev in seen_compaction_events],
                    ["compaction_start", "compaction_end"],
                )
                self.assertEqual(seen_compaction_events[1]["status"], "ok")
                self.assertEqual(len(listed), 10)
                self.assertIn("问1", listed[0]["message"]["content"][0]["text"])

                # Next turn after process restart delivers compaction_summary cleanly
                turn6 = session(
                    directory,
                    command("chat.send", role_id=role_id, text="第六句"),
                    mode="fixture-controlled",
                    env=env_overrides,
                )[0]
                self.assertEqual(turn6["terminal"]["status"], "ok")
                last_req = server.requests[-1]
                self.assertIn("桌面端摘要已生成", last_req["compaction_summary"])
                self.assertNotIn("桌面端摘要已生成", last_req["instructions"])

            # 2) Cancel mid-compaction over desktop subprocess via chat.stop
            setup_turns = (
                ScriptedTurn(model="fixture", text_deltas=("预热答1 " + ("甲" * 500),)),
                ScriptedTurn(model="fixture", text_deltas=("预热答2 " + ("乙" * 500),)),
                ScriptedTurn(model="fixture", text_deltas=("预热答3 " + ("丙" * 300),)),
                ScriptedTurn(model="fixture", text_deltas=("预热答4 " + ("丁" * 200),)),
            )
            with ControlledFixtureServer(setup_turns) as setup_server:
                setup_env = {
                    "VIRTUALMATE_MODEL_FIXTURE_PORT": str(setup_server.port),
                    "VIRTUALMATE_MODEL_CONTEXT_WINDOW": "4000",
                }
                role2 = session(
                    directory,
                    command("roles.create", name="阿衡", soul="冷静"),
                    mode="fixture-controlled",
                    env=setup_env,
                )[0]["result"]
                role2_id = role2["id"]
                session(
                    directory,
                    command(
                        "chat.send", role_id=role2_id, text="预热1 " + ("戌" * 400)
                    ),
                    command(
                        "chat.send", role_id=role2_id, text="预热2 " + ("己" * 400)
                    ),
                    command(
                        "chat.send", role_id=role2_id, text="预热3 " + ("庚" * 200)
                    ),
                    command(
                        "chat.send", role_id=role2_id, text="预热4 " + ("辛" * 200)
                    ),
                    mode="fixture-controlled",
                    env=setup_env,
                )

            comp_started = threading.Event()
            comp_cancelled_seen = threading.Event()
            cancel_server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            cancel_server.bind(("127.0.0.1", 0))
            cancel_server.listen(1)
            cancel_port = cancel_server.getsockname()[1]
            cancel_errors: list[BaseException] = []

            def serve_cancel_compaction() -> None:
                try:
                    # First handle Pre-Compaction Flush request before compaction summary
                    flush_conn, _ = cancel_server.accept()
                    with flush_conn:
                        fr = flush_conn.makefile("r", encoding="utf-8")
                        fw = flush_conn.makefile("w", encoding="utf-8")
                        flush_req = json.loads(fr.readline())
                        assert "长期记忆提取器" in flush_req["instructions"]
                        for ev in (
                            {"type": "response_start", "model": "fixture"},
                            {"type": "text_delta", "delta": '{"operations": []}'},
                            {
                                "type": "response_end",
                                "message": {},
                                "finish_reason": "stop",
                            },
                        ):
                            fw.write(json.dumps(ev) + "\n")
                        fw.flush()

                    conn, _ = cancel_server.accept()
                    with conn:
                        reader = conn.makefile("r", encoding="utf-8")
                        writer = conn.makefile("w", encoding="utf-8")
                        raw_req = json.loads(reader.readline())
                        assert "纪要整理者" in raw_req["instructions"]
                        writer.write(
                            json.dumps({"type": "response_start", "model": "fixture"})
                            + "\n"
                        )
                        writer.write(
                            json.dumps({"type": "text_delta", "delta": "半截摘要"})
                            + "\n"
                        )
                        writer.write(json.dumps({"hold_cancel": True}) + "\n")
                        writer.flush()
                        self.assertEqual(
                            json.loads(reader.readline()),
                            {"hold_cancel_ack": True},
                        )
                        comp_started.set()
                        line = reader.readline()
                        if line and json.loads(line).get("cancelled"):
                            comp_cancelled_seen.set()
                            writer.write(
                                json.dumps(
                                    {
                                        "type": "response_end",
                                        "message": {},
                                        "finish_reason": "interrupted",
                                    }
                                )
                                + "\n"
                            )
                            writer.flush()
                except BaseException as exc:  # pragma: no cover
                    cancel_errors.append(exc)

            thread = threading.Thread(target=serve_cancel_compaction, daemon=True)
            thread.start()
            try:
                cancel_env = {
                    **os.environ,
                    "VIRTUALMATE_MODEL_MODE": "fixture-controlled",
                    "VIRTUALMATE_MODEL_FIXTURE_PORT": str(cancel_port),
                    "VIRTUALMATE_MODEL_CONTEXT_WINDOW": "4000",
                }
                cancel_env.pop("OPENAI_API_KEY", None)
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
                    env=cancel_env,
                ) as process:
                    assert process.stdin and process.stdout
                    try:
                        send_res = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            20,
                            "chat.send",
                            role_id=role2_id,
                            text="触发取消的第五句 " + ("壬" * 500),
                        )
                        run_id = send_res["result"]
                        self.assertTrue(comp_started.wait(timeout=5))
                        send_and_read_response(
                            process.stdin,
                            process.stdout,
                            21,
                            "chat.stop",
                            run_id=run_id,
                        )
                        self.assertTrue(comp_cancelled_seen.wait(timeout=5))
                        while True:
                            payload = json.loads(process.stdout.readline())
                            update = payload.get("update")
                            if update and update.get("outcome") is not None:
                                self.assertEqual(
                                    update["outcome"]["status"], "cancelled"
                                )
                                self.assertEqual(update["outcome"]["recovery"], "retry")
                                break
                    finally:
                        process.stdin.close()
                    self.assertEqual(process.wait(timeout=5), 0)
            finally:
                cancel_server.close()
                thread.join(timeout=5)
            self.assertEqual(cancel_errors, [])

    def test_v5_memory_governance_rpcs_and_field_preservation(self) -> None:
        """验证 v5 桌面内存治理 RPC（分类、关键词、置顶、note 时效、筛选搜索与归档恢复）。"""
        with tempfile.TemporaryDirectory() as directory:
            env = {**os.environ, "VIRTUALMATE_MODEL_MODE": "fixture"}
            env.pop("OPENAI_API_KEY", None)
            with subprocess.Popen(
                [sys.executable, "-m", "virtualmate.desktop", "--data-dir", directory],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                env=env,
            ) as process:
                assert process.stdin and process.stdout
                try:
                    role = send_and_read_response(
                        process.stdin,
                        process.stdout,
                        1,
                        "roles.create",
                        name="小岚",
                        soul="温和",
                    )["result"]
                    role_id = role["id"]

                    pref = send_and_read_response(
                        process.stdin,
                        process.stdout,
                        2,
                        "memories.add",
                        role_id=role_id,
                        text="喜欢喝无糖冰美式",
                        category="preference",
                        keywords=["喝", "饮品"],
                        pinned=True,
                    )["result"]
                    note = send_and_read_response(
                        process.stdin,
                        process.stdout,
                        3,
                        "memories.add",
                        role_id=role_id,
                        text="周五提交项目周报",
                        category="note",
                        ttl_days=7,
                    )["result"]
                    maint_1 = send_and_read_response(
                        process.stdin,
                        process.stdout,
                        4,
                        "memories.maintenance",
                        role_id=role_id,
                    )["result"]
                    self.assertEqual(pref["category"], "preference")
                    self.assertEqual(pref["keywords"], ["喝", "饮品"])
                    self.assertTrue(pref["pinned"])
                    self.assertEqual(note["category"], "note")
                    self.assertIsNotNone(note["expires_at"])
                    self.assertEqual(maint_1["active_count"], 2)
                    self.assertEqual(maint_1["writes_since_consolidation"], 2)

                    # Update without expires_at preserves note's existing expires_at;
                    # passing expires_at=None explicitly clears it.
                    keep_exp = send_and_read_response(
                        process.stdin,
                        process.stdout,
                        5,
                        "memories.update",
                        role_id=role_id,
                        memory_id=note["id"],
                        text="周五提交 Q4 周报",
                    )["result"]
                    clear_exp = send_and_read_response(
                        process.stdin,
                        process.stdout,
                        6,
                        "memories.update",
                        role_id=role_id,
                        memory_id=note["id"],
                        text="周五提交 Q4 周报（不限期）",
                        expires_at=None,
                    )["result"]
                    search_kw = send_and_read_response(
                        process.stdin,
                        process.stdout,
                        7,
                        "memories.list",
                        role_id=role_id,
                        status="active",
                        category="preference",
                        query="饮品",
                    )["result"]
                    pin_res = send_and_read_response(
                        process.stdin,
                        process.stdout,
                        8,
                        "memories.set_pinned",
                        role_id=role_id,
                        memory_id=note["id"],
                        pinned=True,
                    )["result"]
                    self.assertEqual(keep_exp["expires_at"], note["expires_at"])
                    self.assertIsNone(clear_exp["expires_at"])
                    self.assertEqual([item["id"] for item in search_kw], [pref["id"]])
                    self.assertTrue(pin_res["pinned"])

                    archived = send_and_read_response(
                        process.stdin,
                        process.stdout,
                        9,
                        "memories.archive",
                        role_id=role_id,
                        memory_id=note["id"],
                    )["result"]
                    archived_list = send_and_read_response(
                        process.stdin,
                        process.stdout,
                        10,
                        "memories.list",
                        role_id=role_id,
                        status="archived",
                    )["result"]
                    restored = send_and_read_response(
                        process.stdin,
                        process.stdout,
                        11,
                        "memories.restore",
                        role_id=role_id,
                        memory_id=note["id"],
                    )["result"]
                    active_list = send_and_read_response(
                        process.stdin,
                        process.stdout,
                        12,
                        "memories.list",
                        role_id=role_id,
                        status="active",
                    )["result"]
                    deleted = send_and_read_response(
                        process.stdin,
                        process.stdout,
                        13,
                        "memories.delete",
                        role_id=role_id,
                        memory_id=note["id"],
                    )["result"]
                    self.assertEqual(archived["status"], "archived")
                    self.assertEqual(
                        [item["id"] for item in archived_list], [note["id"]]
                    )
                    self.assertEqual(restored["status"], "active")
                    self.assertEqual(len(active_list), 2)
                    self.assertIsNone(deleted)
                finally:
                    process.stdin.close()
                self.assertEqual(process.wait(timeout=5), 0)

    def test_memory_consolidation_async_cancel_mutual_exclusion_and_breaker(
        self,
    ) -> None:
        """验证桌面端 memories.consolidate 异步互斥、取消零写入、成功合并与 50% 熔断。"""
        with tempfile.TemporaryDirectory() as directory:
            cons_started = threading.Event()
            cons_cancelled = threading.Event()
            ids_ready = threading.Event()
            seed_ids: dict[str, str] = {}
            server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            port = server.getsockname()[1]
            server_errors: list[BaseException] = []

            def serve_consolidation() -> None:
                try:
                    # Connection 1: hold_cancel -> wait cancel -> interrupted
                    conn1, _ = server.accept()
                    with conn1:
                        r1 = conn1.makefile("r", encoding="utf-8")
                        w1 = conn1.makefile("w", encoding="utf-8")
                        req1 = json.loads(r1.readline())
                        assert "当前本地日期：" in req1["instructions"]
                        assert req1["tools"] == []
                        w1.write(
                            json.dumps({"type": "response_start", "model": "fixture"})
                            + "\n"
                        )
                        w1.write(json.dumps({"hold_cancel": True}) + "\n")
                        w1.flush()
                        assert json.loads(r1.readline()) == {"hold_cancel_ack": True}
                        cons_started.set()
                        line = r1.readline()
                        if line and json.loads(line).get("cancelled"):
                            cons_cancelled.set()
                            w1.write(
                                json.dumps(
                                    {
                                        "type": "response_end",
                                        "message": {},
                                        "finish_reason": "interrupted",
                                    }
                                )
                                + "\n"
                            )
                            w1.flush()

                    # Connection 2: valid incremental merge + archive
                    conn2, _ = server.accept()
                    with conn2:
                        r2 = conn2.makefile("r", encoding="utf-8")
                        w2 = conn2.makefile("w", encoding="utf-8")
                        r2.readline()
                        assert ids_ready.wait(timeout=5)
                        plan_json = json.dumps(
                            {
                                "merges": [
                                    {
                                        "replaces_ids": [
                                            seed_ids["m1"],
                                            seed_ids["m2"],
                                        ],
                                        "text": "喜欢喝无糖黑咖啡",
                                        "category": "preference",
                                        "keywords": ["咖啡", "饮品"],
                                    }
                                ],
                                "archives": [{"memory_id": seed_ids["m3"]}],
                            },
                            ensure_ascii=False,
                        )
                        for ev in (
                            {"type": "response_start", "model": "fixture"},
                            {"type": "text_delta", "delta": plan_json},
                            {
                                "type": "response_end",
                                "message": {
                                    "usage": {"input_tokens": 15, "output_tokens": 8}
                                },
                                "finish_reason": "stop",
                            },
                        ):
                            w2.write(json.dumps(ev) + "\n")
                        w2.flush()

                    # Connection 3: >50% breaker plan -> zero writes
                    conn3, _ = server.accept()
                    with conn3:
                        r3 = conn3.makefile("r", encoding="utf-8")
                        w3 = conn3.makefile("w", encoding="utf-8")
                        req3 = json.loads(r3.readline())
                        user_payload = req3["messages"][0]["content"][0]["text"]
                        parsed_ids = re.findall(
                            r'"id":\s*"(m_[0-9a-f]{8})"', user_payload
                        )
                        non_pinned = [
                            mid for mid in parsed_ids if mid != seed_ids["m4"]
                        ]
                        breaker_json = json.dumps(
                            {
                                "merges": [],
                                "archives": [{"memory_id": mid} for mid in non_pinned],
                            }
                        )
                        for ev in (
                            {"type": "response_start", "model": "fixture"},
                            {"type": "text_delta", "delta": breaker_json},
                            {
                                "type": "response_end",
                                "message": {},
                                "finish_reason": "stop",
                            },
                        ):
                            w3.write(json.dumps(ev) + "\n")
                        w3.flush()
                except BaseException as exc:  # pragma: no cover
                    server_errors.append(exc)

            thread = threading.Thread(target=serve_consolidation, daemon=True)
            thread.start()
            try:
                env = {
                    **os.environ,
                    "VIRTUALMATE_MODEL_MODE": "fixture-controlled",
                    "VIRTUALMATE_MODEL_FIXTURE_PORT": str(port),
                }
                env.pop("OPENAI_API_KEY", None)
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
                    env=env,
                ) as process:
                    assert process.stdin and process.stdout
                    try:
                        role_id = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            100,
                            "roles.create",
                            name="小岚",
                            soul="温和",
                        )["result"]["id"]
                        m1 = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            101,
                            "memories.add",
                            role_id=role_id,
                            text="喜欢喝黑咖啡",
                            category="preference",
                        )["result"]
                        m2 = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            102,
                            "memories.add",
                            role_id=role_id,
                            text="喝咖啡不加糖",
                            category="preference",
                        )["result"]
                        m3 = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            103,
                            "memories.add",
                            role_id=role_id,
                            text="昨天临时有点累",
                            category="note",
                        )["result"]
                        m4 = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            104,
                            "memories.add",
                            role_id=role_id,
                            text="家里养了一只橘猫",
                            category="profile",
                            pinned=True,
                        )["result"]
                        seed_ids.update(
                            m1=m1["id"], m2=m2["id"], m3=m3["id"], m4=m4["id"]
                        )
                        ids_ready.set()

                        start_res = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            1,
                            "memories.consolidate",
                            role_id=role_id,
                        )
                        run_1 = start_res["result"]
                        self.assertTrue(cons_started.wait(timeout=5))

                        # Mutating ops & chat.send blocked while consolidating; read-only allowed
                        blocked_add = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            2,
                            "memories.add",
                            role_id=role_id,
                            text="并发新增",
                        )
                        self.assertIn("error", blocked_add)
                        blocked_chat = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            3,
                            "chat.send",
                            role_id=role_id,
                            text="并发聊天",
                        )
                        self.assertIn("error", blocked_chat)
                        blocked_role = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            4,
                            "roles.update",
                            role_id=role_id,
                            name="改名",
                            soul="温和",
                        )
                        self.assertIn("error", blocked_role)
                        read_list = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            5,
                            "memories.list",
                            role_id=role_id,
                        )
                        self.assertEqual(len(read_list["result"]), 4)

                        send_and_read_response(
                            process.stdin,
                            process.stdout,
                            6,
                            "memories.consolidate_cancel",
                            run_id=run_1,
                        )
                        self.assertTrue(cons_cancelled.wait(timeout=5))
                        while True:
                            update = json.loads(process.stdout.readline())["update"]
                            if update.get("consolidation"):
                                self.assertEqual(
                                    update["consolidation"]["status"], "cancelled"
                                )
                                self.assertFalse(update["memories_changed"])
                                break
                        self.assertEqual(
                            len(
                                send_and_read_response(
                                    process.stdin,
                                    process.stdout,
                                    7,
                                    "memories.list",
                                    role_id=role_id,
                                )["result"]
                            ),
                            4,
                        )

                        # Run 2: valid merge + archive
                        run_2 = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            8,
                            "memories.consolidate",
                            role_id=role_id,
                        )["result"]
                        while True:
                            update = json.loads(process.stdout.readline())["update"]
                            if update.get("consolidation"):
                                cons = update["consolidation"]
                                self.assertEqual(cons["run_id"], run_2)
                                self.assertEqual(cons["status"], "ok")
                                self.assertEqual(cons["merged_source_count"], 2)
                                self.assertEqual(cons["created_count"], 1)
                                self.assertEqual(cons["archived_count"], 3)
                                self.assertTrue(update["memories_changed"])
                                break
                        active_after = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            9,
                            "memories.list",
                            role_id=role_id,
                        )["result"]
                        self.assertEqual(len(active_after), 2)
                        maint_after = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            10,
                            "memories.maintenance",
                            role_id=role_id,
                        )["result"]
                        self.assertEqual(maint_after["writes_since_consolidation"], 0)

                        # Add 2 more memories so active == 4 and run 3 trips 50% breaker
                        send_and_read_response(
                            process.stdin,
                            process.stdout,
                            11,
                            "memories.add",
                            role_id=role_id,
                            text="周末喜欢跑步",
                        )
                        send_and_read_response(
                            process.stdin,
                            process.stdout,
                            12,
                            "memories.add",
                            role_id=role_id,
                            text="平时住在北京海淀",
                        )
                        run_3 = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            13,
                            "memories.consolidate",
                            role_id=role_id,
                        )["result"]
                        while True:
                            update = json.loads(process.stdout.readline())["update"]
                            if update.get("consolidation"):
                                cons = update["consolidation"]
                                self.assertEqual(cons["run_id"], run_3)
                                self.assertEqual(cons["status"], "error")
                                self.assertTrue(cons["circuit_breaker_tripped"])
                                self.assertFalse(update["memories_changed"])
                                break
                        self.assertEqual(
                            len(
                                send_and_read_response(
                                    process.stdin,
                                    process.stdout,
                                    14,
                                    "memories.list",
                                    role_id=role_id,
                                )["result"]
                            ),
                            4,
                        )
                    finally:
                        process.stdin.close()
                    self.assertEqual(process.wait(timeout=5), 0)
            finally:
                server.close()
                thread.join(timeout=5)
            self.assertEqual(server_errors, [])

            trace_conn = connect_traces(Path(directory) / "traces.sqlite3")
            try:
                runs = TraceStore(trace_conn).list_runs(role_id=role_id)
                by_run = {run.run_id: run for run in runs}
                self.assertEqual(
                    {run_1, run_2, run_3},
                    {run.run_id for run in runs if run.trigger == "consolidate"},
                )
                self.assertEqual(by_run[run_1].status, "cancelled")
                self.assertEqual(by_run[run_2].status, "ok")
                self.assertEqual(
                    (by_run[run_2].input_tokens, by_run[run_2].output_tokens), (15, 8)
                )
                self.assertEqual(by_run[run_3].status, "error")
                for rid in (run_1, run_2, run_3):
                    trace = by_run[rid]
                    self.assertFalse(trace.content_captured)
                    self.assertEqual(
                        [s.operation for s in trace.spans],
                        ["invoke_agent", "memory_consolidation"],
                    )
                    self.assertTrue(all(s.payload is None for s in trace.spans))
                    dumped = trace.model_dump_json()
                    for secret in ("黑咖啡", "不加糖", "海淀", "饮品"):
                        self.assertNotIn(secret, dumped)
            finally:
                close_traces(trace_conn)

    def test_settings_rpcs_and_override_with_pure_roles(self) -> None:
        """验证 settings.get/update、VIRTUALMATE_PROJECT_ROOT 覆盖提示与纯粹角色持久化。"""
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            data_dir = str(base / "data")
            global_ws = base / "global_ws"
            project_root = base / "proj"
            global_ws.mkdir()
            project_root.mkdir()

            (
                initial_settings,
                bad_path_update,
                bad_extra_update,
                updated_settings,
                pure_role,
                rejected_caps_role,
            ) = session(
                data_dir,
                command("settings.get"),
                command(
                    "settings.update",
                    allowed_directories=["relative/path"],
                    workspace_read_enabled=True,
                    workspace_write_enabled=True,
                    web_enabled=True,
                    host_command_enabled=False,
                ),
                command(
                    "settings.update",
                    workspace_read_enabled=True,
                    unknown_field=True,
                ),
                command(
                    "settings.update",
                    allowed_directories=[str(global_ws)],
                    workspace_read_enabled=True,
                    workspace_write_enabled=False,
                    web_enabled=True,
                    host_command_enabled=True,
                ),
                command("roles.create", name="小岚", soul="温和"),
                command(
                    "roles.create",
                    name="旧协议",
                    soul="务实",
                    capabilities={"preset": "assistant"},
                ),
            )

            self.assertEqual(
                initial_settings["result"],
                {
                    "settings": {
                        "allowed_directories": [],
                        "workspace_read_enabled": True,
                        "workspace_write_enabled": True,
                        "web_enabled": True,
                        "host_command_enabled": False,
                        "models": [],
                        "active_chat_model_id": None,
                        "reasoning_effort": "off",
                        "vision_model_id": None,
                        "max_model_requests": None,
                    },
                    "project_root_override": None,
                },
            )
            self.assertIn("error", bad_path_update)
            self.assertIn("绝对路径", bad_path_update["error"])
            self.assertIn("error", bad_extra_update)
            self.assertIn("error", rejected_caps_role)
            self.assertEqual(
                updated_settings["result"]["settings"],
                {
                    "allowed_directories": [str(global_ws.resolve())],
                    "workspace_read_enabled": True,
                    "workspace_write_enabled": False,
                    "web_enabled": True,
                    "host_command_enabled": True,
                    "models": [],
                    "active_chat_model_id": None,
                    "reasoning_effort": "off",
                    "vision_model_id": None,
                    "max_model_requests": None,
                },
            )
            self.assertNotIn("capabilities", pure_role["result"])
            self.assertIsNone(pure_role["result"]["workspace_dir"])
            self.assertEqual(
                pure_role["result"]["effective_workspace_dir"],
                str(Path(data_dir) / "workspaces" / pure_role["result"]["id"]),
            )
            self.assertTrue(
                Path(pure_role["result"]["effective_workspace_dir"]).is_dir()
            )

            # Restart with VIRTUALMATE_PROJECT_ROOT set: settings persist and override shows up
            restarted_settings, updated_role = session(
                data_dir,
                command("settings.get"),
                command(
                    "roles.update",
                    role_id=pure_role["result"]["id"],
                    name="小岚·改",
                    soul="温和务实",
                ),
                env={"VIRTUALMATE_PROJECT_ROOT": str(project_root.resolve())},
            )
            self.assertEqual(
                restarted_settings["result"]["settings"],
                updated_settings["result"]["settings"],
            )
            self.assertEqual(
                restarted_settings["result"]["project_root_override"],
                str(project_root.resolve() / ".virtualmate" / "workspace"),
            )
            self.assertEqual(updated_role["result"]["name"], "小岚·改")
            self.assertEqual(
                updated_role["result"]["effective_workspace_dir"],
                str(project_root.resolve() / ".virtualmate" / "workspace"),
            )
            self.assertNotIn("capabilities", updated_role["result"])

    def test_role_workspace_crud_clear_missing_and_preserve_external_dir(self) -> None:
        """验证角色工作区配置、空串清空恢复默认、外部目录缺失容错及删角不误删外部目录。"""
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            data_dir = str(base / "data")
            custom_ws = base / "custom_ws"
            custom_ws.mkdir()
            marker = custom_ws / "user_keep.txt"
            marker.write_text("do-not-delete", encoding="utf-8")
            missing_ws = base / "does_not_exist"

            (
                bad_rel,
                bad_missing,
                created_empty,
                created_custom,
                cleared_custom,
            ) = session(
                data_dir,
                command(
                    "roles.create",
                    name="相对路径",
                    soul="测试",
                    workspace_dir="relative/ws",
                ),
                command(
                    "roles.create",
                    name="不存在目录",
                    soul="测试",
                    workspace_dir=str(missing_ws),
                ),
                command(
                    "roles.create",
                    name="空串默认",
                    soul="温和",
                    workspace_dir="   ",
                ),
                command(
                    "roles.create",
                    name="自定义目录",
                    soul="务实",
                    workspace_dir=str(custom_ws),
                ),
                command(
                    "roles.update",
                    role_id="missing-id-placeholder",
                    name="x",
                    soul="y",
                ),
            )
            self.assertIn("绝对路径", bad_rel["error"])
            self.assertIn("不存在", bad_missing["error"])
            self.assertIn("error", cleared_custom)
            self.assertIsNone(created_empty["result"]["workspace_dir"])
            default_dir = Path(created_empty["result"]["effective_workspace_dir"])
            self.assertTrue(default_dir.is_dir())
            self.assertEqual(created_custom["result"]["workspace_dir"], str(custom_ws))
            self.assertEqual(
                created_custom["result"]["effective_workspace_dir"], str(custom_ws)
            )

            # Update keeping custom, clearing to default, then re-attaching and deleting external dir
            kept, cleared, reattached = session(
                data_dir,
                command(
                    "roles.update",
                    role_id=created_custom["result"]["id"],
                    name="自定义目录·改",
                    soul="务实",
                ),
                command(
                    "roles.update",
                    role_id=created_custom["result"]["id"],
                    name="自定义目录·改",
                    soul="务实",
                    workspace_dir="",
                ),
                command(
                    "roles.update",
                    role_id=created_custom["result"]["id"],
                    name="自定义目录·改",
                    soul="务实",
                    workspace_dir=str(custom_ws),
                ),
            )
            self.assertEqual(kept["result"]["workspace_dir"], str(custom_ws))
            self.assertIsNone(cleared["result"]["workspace_dir"])
            self.assertEqual(
                cleared["result"]["effective_workspace_dir"],
                str(Path(data_dir) / "workspaces" / created_custom["result"]["id"]),
            )
            self.assertTrue(Path(cleared["result"]["effective_workspace_dir"]).is_dir())
            self.assertEqual(reattached["result"]["workspace_dir"], str(custom_ws))

            # Deleting roles cleans managed default dir, never deletes external custom_ws
            del_default, del_custom = session(
                data_dir,
                command("roles.delete", role_id=created_empty["result"]["id"]),
                command("roles.delete", role_id=created_custom["result"]["id"]),
            )
            self.assertIsNone(del_default["result"])
            self.assertIsNone(del_custom["result"])
            self.assertFalse(default_dir.exists())
            self.assertTrue(marker.is_file())

            # External deletion of custom_ws does not crash roles.list / roles.get
            temp_ws = base / "ephemeral_ws"
            temp_ws.mkdir()
            (ephemeral_role,) = session(
                data_dir,
                command(
                    "roles.create",
                    name="外部删除测试",
                    soul="温和",
                    workspace_dir=str(temp_ws),
                ),
            )
            temp_ws.rmdir()
            listed_after, fetched_after = session(
                data_dir,
                command("roles.list"),
                command("roles.get", role_id=ephemeral_role["result"]["id"]),
            )
            self.assertEqual(len(listed_after["result"]), 1)
            self.assertEqual(fetched_after["result"]["workspace_dir"], str(temp_ws))

    def test_desktop_approval_rpc_pending_history_reject_and_approve(self) -> None:
        """验证桌面子进程审批流：pending_approvals、chat.history、拒绝带理由与批准执行。"""
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            data_dir = str(base / "data")
            project_root = base / "proj"
            workspace = project_root / ".virtualmate" / "workspace"
            workspace.mkdir(parents=True)

            bash_cmd = (
                "Write-Output rpc-approved"
                if os.name == "nt"
                else "printf rpc-approved"
            )
            turns = (
                ScriptedTurn(
                    model="fixture",
                    tool_calls=(
                        ScriptedToolCall(
                            tool_call_id="call-reject",
                            name="bash",
                            arguments={
                                "cwd": ".",
                                "command": bash_cmd,
                                "timeout": 15,
                                "intent": "运行测试命令",
                            },
                        ),
                    ),
                ),
                ScriptedTurn(model="fixture", text_deltas=("好的，已取消执行。",)),
                ScriptedTurn(
                    model="fixture",
                    tool_calls=(
                        ScriptedToolCall(
                            tool_call_id="call-approve",
                            name="bash",
                            arguments={
                                "cwd": ".",
                                "command": bash_cmd,
                                "timeout": 15,
                                "intent": "再次运行命令",
                            },
                        ),
                    ),
                ),
                ScriptedTurn(model="fixture", text_deltas=("命令执行成功。",)),
            )

            with ControlledFixtureServer(turns) as server:
                env = {
                    **os.environ,
                    "VIRTUALMATE_MODEL_MODE": "fixture-controlled",
                    "VIRTUALMATE_MODEL_FIXTURE_PORT": str(server.port),
                    "VIRTUALMATE_PROJECT_ROOT": str(project_root.resolve()),
                }
                env.pop("OPENAI_API_KEY", None)
                with subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        "virtualmate.desktop",
                        "--data-dir",
                        data_dir,
                    ],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    env=env,
                ) as process:
                    assert process.stdin and process.stdout
                    try:
                        send_and_read_response(
                            process.stdin,
                            process.stdout,
                            1,
                            "settings.update",
                            allowed_directories=[],
                            workspace_read_enabled=True,
                            workspace_write_enabled=True,
                            web_enabled=True,
                            host_command_enabled=True,
                        )
                        role = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            2,
                            "roles.create",
                            name="开发助手",
                            soul="务实",
                        )["result"]
                        role_id = role["id"]

                        # Turn 1: trigger bash approval, inspect pending state, reject with reason
                        run1_id = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            3,
                            "chat.send",
                            role_id=role_id,
                            text="请运行命令",
                        )["result"]
                        req1: dict[str, Any] | None = None
                        while True:
                            payload = json.loads(process.stdout.readline())
                            ev = payload.get("update", {}).get("event")
                            if ev and ev["type"] == "tool_approval_requested":
                                req1 = ev
                                break
                        assert req1 is not None
                        self.assertEqual(req1["claimed_intent"], "运行测试命令")
                        self.assertEqual(req1["display"]["command"], bash_cmd)

                        pending_map = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            4,
                            "chat.pending_approvals",
                        )["result"]
                        self.assertEqual(
                            pending_map[role_id]["approval_id"], req1["approval_id"]
                        )
                        hist1 = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            5,
                            "chat.history",
                            role_id=role_id,
                        )["result"]
                        self.assertEqual(hist1["active_run_id"], run1_id)
                        self.assertEqual(
                            hist1["pending_approval"]["approval_id"],
                            req1["approval_id"],
                        )

                        # Cannot edit role while waiting for approval; cannot pass "interrupted" to RPC
                        blocked_edit = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            6,
                            "roles.update",
                            role_id=role_id,
                            name="改名",
                            soul="务实",
                        )
                        self.assertIn("error", blocked_edit)
                        bad_decision = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            7,
                            "chat.resolve_approval",
                            role_id=role_id,
                            run_id=run1_id,
                            approval_id=req1["approval_id"],
                            decision="interrupted",
                        )
                        self.assertIn("error", bad_decision)

                        resolve1 = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            8,
                            "chat.resolve_approval",
                            role_id=role_id,
                            run_id=run1_id,
                            approval_id=req1["approval_id"],
                            decision="rejected",
                            reason="暂时不要执行",
                        )
                        self.assertIsNone(resolve1["result"])
                        while True:
                            payload = json.loads(process.stdout.readline())
                            if payload.get("update", {}).get("outcome") is not None:
                                self.assertEqual(
                                    payload["update"]["outcome"]["status"], "ok"
                                )
                                break
                        self.assertEqual(
                            send_and_read_response(
                                process.stdin,
                                process.stdout,
                                9,
                                "chat.pending_approvals",
                            )["result"],
                            {},
                        )
                        self.assertIn(
                            "暂时不要执行",
                            server.requests[1]["messages"][-1]["content"][0]["text"],
                        )

                        # Turn 2: approve bash and verify execution result
                        run2_id = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            10,
                            "chat.send",
                            role_id=role_id,
                            text="再运行一次",
                        )["result"]
                        req2: dict[str, Any] | None = None
                        while True:
                            payload = json.loads(process.stdout.readline())
                            ev = payload.get("update", {}).get("event")
                            if ev and ev["type"] == "tool_approval_requested":
                                req2 = ev
                                break
                        assert req2 is not None
                        send_and_read_response(
                            process.stdin,
                            process.stdout,
                            11,
                            "chat.resolve_approval",
                            role_id=role_id,
                            run_id=run2_id,
                            approval_id=req2["approval_id"],
                            decision="approved",
                        )
                        while True:
                            payload = json.loads(process.stdout.readline())
                            if payload.get("update", {}).get("outcome") is not None:
                                self.assertEqual(
                                    payload["update"]["outcome"]["status"], "ok"
                                )
                                break
                        self.assertIn(
                            "rpc-approved",
                            server.requests[3]["messages"][-1]["content"][0]["text"],
                        )
                    finally:
                        process.stdin.close()
                    self.assertEqual(process.wait(timeout=5), 0)

    def test_chat_previews_and_history_context_stats_over_rpc(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            role = session(
                directory, command("roles.create", name="小岚", soul="温和")
            )[0]["result"]
            role_id = role["id"]

            empty_previews = session(directory, command("chat.previews"))[0]["result"]
            self.assertEqual(empty_previews, {})

            send_resp = session(
                directory, command("chat.send", role_id=role_id, text="你好呀")
            )[0]
            previews_resp, history_resp = session(
                directory,
                command("chat.previews"),
                command("chat.history", role_id=role_id),
            )
            previews = previews_resp["result"]
            self.assertIn(role_id, previews)
            self.assertEqual(previews[role_id]["role_id"], role_id)
            self.assertIn("温和", previews[role_id]["preview_text"])
            self.assertEqual(
                previews[role_id]["last_message_at"],
                history_resp["result"]["entries"][-1]["created_at"],
            )
            self.assertIsNotNone(send_resp["reply"])

            stats = history_resp["result"]["context_stats"]
            self.assertEqual(stats["model_name"], "fixture")
            self.assertEqual(stats["context_window_tokens"], 64_000)
            self.assertEqual(stats["compaction_trigger_tokens"], 48_000)
            self.assertEqual(stats["compaction_count"], 0)
            self.assertIsNone(stats["last_compaction_position"])
            self.assertGreater(stats["active_estimated_tokens"], 0)


class DesktopProtocolSerializationTest(unittest.TestCase):
    def test_notification_round_trips_model_retry_and_turn_end_events(self) -> None:
        retry_notification = Notification(
            update=ChatUpdate(
                role_id="role-1",
                sequence=4,
                event=ModelRetryEvent(
                    run_id="run-1",
                    round_number=2,
                    attempt=1,
                    max_attempts=2,
                    delay_seconds=1.5,
                    error_kind="rate_limit",
                    status_code=429,
                ),
            )
        )
        retry_json = retry_notification.model_dump_json()
        parsed_retry = Notification.model_validate_json(retry_json)
        self.assertEqual(parsed_retry, retry_notification)
        self.assertEqual(
            json.loads(retry_json)["update"]["event"],
            {
                "run_id": "run-1",
                "type": "model_retry",
                "round_number": 2,
                "attempt": 1,
                "max_attempts": 2,
                "delay_seconds": 1.5,
                "error_kind": "rate_limit",
                "status_code": 429,
            },
        )

        turn_end_notification = Notification(
            update=ChatUpdate(
                role_id="role-1",
                sequence=5,
                event=TurnEndEvent(
                    run_id="run-1",
                    round_number=2,
                    status="error",
                    error_kind="timeout",
                    status_code=None,
                ),
            )
        )
        turn_end_json = turn_end_notification.model_dump_json()
        self.assertEqual(
            Notification.model_validate_json(turn_end_json), turn_end_notification
        )

        with self.assertRaises(ValidationError):
            Notification.model_validate(
                {
                    "update": {
                        "role_id": "role-1",
                        "sequence": 6,
                        "event": {
                            "run_id": "run-1",
                            "type": "model_retry",
                            "round_number": 1,
                            "attempt": 1,
                            "max_attempts": 2,
                            "delay_seconds": 1.0,
                            "error_kind": "unknown_kind",
                        },
                    }
                }
            )

    def test_chat_previews_protocol_validation(self) -> None:
        req = Request.model_validate({"id": 7, "method": "chat.previews", "params": {}})
        self.assertEqual(req.method, "chat.previews")

        resp = Success.model_validate(
            {
                "id": 7,
                "result": {
                    "role-1": {
                        "role_id": "role-1",
                        "preview_text": "你好",
                        "last_message_at": "2026-12-04T10:00:00+00:00",
                    }
                },
            }
        )
        self.assertEqual(resp.id, 7)

        with self.assertRaises(ValidationError):
            Success.model_validate(
                {
                    "id": 7,
                    "result": {
                        "role-1": {
                            "role_id": "role-1",
                            "preview_text": "你好",
                            "last_message_at": "2026-12-04T10:00:00+00:00",
                            "extra": 1,
                        }
                    },
                }
            )

    def test_tasks_protocol_and_chat_update_history_validation(self) -> None:
        """验证 tasks.list/get/stop 请求包络、BackgroundTaskView 响应与 ChatHistory/ChatUpdate 字段校验。"""
        req_list = Request.model_validate(
            {"id": 10, "method": "tasks.list", "params": {"role_id": "role-1"}}
        )
        req_get = Request.model_validate(
            {
                "id": 11,
                "method": "tasks.get",
                "params": {"role_id": "role-1", "task_id": "task-1"},
            }
        )
        req_stop = Request.model_validate(
            {
                "id": 12,
                "method": "tasks.stop",
                "params": {"role_id": "role-1", "task_id": "task-1"},
            }
        )
        self.assertEqual(req_list.method, "tasks.list")
        self.assertEqual(req_get.method, "tasks.get")
        self.assertEqual(req_stop.method, "tasks.stop")

        task_dict = {
            "id": "task-1",
            "role_id": "role-1",
            "kind": "bash",
            "recovery_policy": "ephemeral",
            "status": "running",
            "summary": "后台命令：pytest",
            "output_tail": "running...",
            "output_truncated": False,
            "exit_code": None,
            "error_message": None,
            "created_at": "2026-12-06T00:00:00+00:00",
            "started_at": "2026-12-06T00:00:00+00:00",
            "ended_at": None,
            "updated_at": "2026-12-06T00:00:01+00:00",
        }
        view = BackgroundTaskView.model_validate(task_dict)
        self.assertEqual(
            Success.model_validate({"id": 10, "result": [task_dict]}).result, [view]
        )
        self.assertEqual(
            Success.model_validate({"id": 11, "result": task_dict}).result, view
        )

        history = ChatHistory.model_validate(
            {"entries": [], "recovery": None, "background_tasks": [task_dict]}
        )
        self.assertEqual(history.background_tasks, [view])
        self.assertEqual(
            ChatHistory.model_validate(
                {"entries": [], "recovery": None}
            ).background_tasks,
            [],
        )

        notif = Notification.model_validate(
            {"update": {"role_id": "role-1", "sequence": 9, "task": task_dict}}
        )
        self.assertEqual(notif.update.task, view)

    def test_desktop_tasks_ipc_wakeup_stop_delete_and_cold_boot_reconcile(
        self,
    ) -> None:
        """验证桌面端 v9 库 tasks.* RPC、ChatUpdate.task 推送、后台唤醒、roles.delete 释放锁与冷启动静默对账。"""
        import queue

        def _bg_print_cmd(text: str) -> str:
            code = f"import sys; print({text!r}, flush=True); sys.exit(0)"
            if os.name == "nt":
                return f'& "{sys.executable}" -c "{code}"'
            return f'"{sys.executable}" -c "{code}"'

        def _bg_sleep_cmd(seconds: float) -> str:
            code = f"import time; time.sleep({seconds})"
            if os.name == "nt":
                return f'& "{sys.executable}" -c "{code}"'
            return f'"{sys.executable}" -c "{code}"'

        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            data_dir = base / "data"
            project_root = base / "proj"
            workspace = project_root / ".virtualmate" / "workspace"
            workspace.mkdir(parents=True)

            turns = (
                ScriptedTurn(
                    model="fixture",
                    tool_calls=(
                        ScriptedToolCall(
                            tool_call_id="call-bg-fast",
                            name="bash",
                            arguments={
                                "cwd": ".",
                                "command": _bg_print_cmd("DESKTOP_BG_DONE"),
                                "background": True,
                            },
                        ),
                    ),
                ),
                ScriptedTurn(model="fixture", text_deltas=("已启动后台任务。",)),
                ScriptedTurn(model="fixture", text_deltas=("后台唤醒确认完成。",)),
                ScriptedTurn(
                    model="fixture",
                    tool_calls=(
                        ScriptedToolCall(
                            tool_call_id="call-bg-stop",
                            name="bash",
                            arguments={
                                "cwd": ".",
                                "command": _bg_sleep_cmd(30.0),
                                "background": True,
                            },
                        ),
                    ),
                ),
                ScriptedTurn(model="fixture", text_deltas=("睡眠任务运行中。",)),
                ScriptedTurn(
                    model="fixture",
                    tool_calls=(
                        ScriptedToolCall(
                            tool_call_id="call-bg-delete",
                            name="bash",
                            arguments={
                                "cwd": ".",
                                "command": _bg_sleep_cmd(30.0),
                                "background": True,
                            },
                        ),
                    ),
                ),
                ScriptedTurn(model="fixture", text_deltas=("准备删角色验证。",)),
            )

            with ControlledFixtureServer(turns) as server:
                env = {
                    **os.environ,
                    "VIRTUALMATE_MODEL_MODE": "fixture-controlled",
                    "VIRTUALMATE_MODEL_FIXTURE_PORT": str(server.port),
                    "VIRTUALMATE_PROJECT_ROOT": str(project_root.resolve()),
                }
                env.pop("OPENAI_API_KEY", None)
                with subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        "virtualmate.desktop",
                        "--data-dir",
                        str(data_dir),
                    ],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    text=True,
                    encoding="utf-8",
                    env=env,
                ) as process:
                    assert process.stdin and process.stdout
                    msg_queue: queue.Queue[dict[str, Any] | None] = queue.Queue()

                    def _reader() -> None:
                        assert process.stdout is not None
                        for raw_line in process.stdout:
                            line = raw_line.strip()
                            if line:
                                msg_queue.put(json.loads(line))
                        msg_queue.put(None)

                    reader_thread = threading.Thread(target=_reader, daemon=True)
                    reader_thread.start()

                    next_id = 1
                    notifications: list[dict[str, Any]] = []

                    def rpc(method: str, **params: Any) -> dict[str, Any]:
                        nonlocal next_id
                        req_id = next_id
                        next_id += 1
                        assert process.stdin is not None
                        process.stdin.write(
                            json.dumps(
                                {"id": req_id, "method": method, "params": params}
                            )
                            + "\n"
                        )
                        process.stdin.flush()
                        while True:
                            item = msg_queue.get(timeout=10)
                            assert item is not None, "backend exited unexpectedly"
                            if "update" in item:
                                notifications.append(item["update"])
                                continue
                            if item.get("id") == req_id:
                                return item

                    def pump_until(
                        predicate: Any, *, timeout: float = 10.0
                    ) -> list[dict[str, Any]]:
                        import time as _time

                        deadline = _time.monotonic() + timeout
                        while not predicate(notifications):
                            remaining = max(0.05, deadline - _time.monotonic())
                            item = msg_queue.get(timeout=remaining)
                            assert item is not None, "backend exited while waiting"
                            if "update" in item:
                                notifications.append(item["update"])
                        return notifications

                    try:
                        rpc(
                            "settings.update",
                            allowed_directories=[],
                            workspace_read_enabled=True,
                            workspace_write_enabled=True,
                            web_enabled=True,
                            host_command_enabled=True,
                        )
                        role = rpc("roles.create", name="任务角色", soul="沉稳")[
                            "result"
                        ]
                        role_id = role["id"]

                        # Run 1 + auto wakeup Run 2
                        rpc("chat.send", role_id=role_id, text="跑个后台脚本")
                        pump_until(
                            lambda ns: any(
                                (u.get("event") or {}).get("type")
                                == "tool_approval_requested"
                                for u in ns
                            )
                        )
                        approval_ev = next(
                            u["event"]
                            for u in notifications
                            if (u.get("event") or {}).get("type")
                            == "tool_approval_requested"
                        )
                        rpc(
                            "chat.resolve_approval",
                            role_id=role_id,
                            run_id=approval_ev["run_id"],
                            approval_id=approval_ev["approval_id"],
                            decision="approved",
                        )
                        pump_until(
                            lambda ns: (
                                sum(1 for u in ns if u.get("outcome") is not None) >= 2
                            )
                        )
                        task_updates = [
                            u["task"]
                            for u in notifications
                            if u.get("task") is not None
                        ]
                        self.assertGreaterEqual(len(task_updates), 2)
                        task1_id = task_updates[0]["id"]
                        self.assertEqual(task_updates[-1]["status"], "succeeded")

                        hist = rpc("chat.history", role_id=role_id)["result"]
                        self.assertEqual(len(hist["background_tasks"]), 1)
                        self.assertEqual(hist["background_tasks"][0]["id"], task1_id)
                        self.assertEqual(
                            hist["background_tasks"][0]["status"], "succeeded"
                        )
                        self.assertEqual(
                            hist["entries"][-1]["message"]["content"][0]["text"],
                            "后台唤醒确认完成。",
                        )

                        listed = rpc("tasks.list", role_id=role_id)["result"]
                        self.assertEqual([t["id"] for t in listed], [task1_id])
                        fetched = rpc("tasks.get", role_id=role_id, task_id=task1_id)[
                            "result"
                        ]
                        self.assertIsNotNone(fetched)
                        self.assertIn("DESKTOP_BG_DONE", fetched["output_tail"])

                        # Run 3: long-running task stopped manually via tasks.stop
                        notif_cursor = len(notifications)
                        rpc("chat.send", role_id=role_id, text="跑一个长睡眠任务")
                        pump_until(
                            lambda ns: any(
                                (u.get("event") or {}).get("type")
                                == "tool_approval_requested"
                                for u in ns[notif_cursor:]
                            )
                        )
                        approval_stop = next(
                            u["event"]
                            for u in notifications[notif_cursor:]
                            if (u.get("event") or {}).get("type")
                            == "tool_approval_requested"
                        )
                        rpc(
                            "chat.resolve_approval",
                            role_id=role_id,
                            run_id=approval_stop["run_id"],
                            approval_id=approval_stop["approval_id"],
                            decision="approved",
                        )
                        pump_until(
                            lambda ns: (
                                any(
                                    u.get("outcome") is not None
                                    for u in ns[notif_cursor:]
                                )
                                and any(
                                    u.get("task") is not None
                                    and u["task"]["id"] != task1_id
                                    and u["task"]["status"] == "running"
                                    for u in ns[notif_cursor:]
                                )
                            )
                        )
                        task2_id = next(
                            u["task"]["id"]
                            for u in notifications[notif_cursor:]
                            if u.get("task") is not None and u["task"]["id"] != task1_id
                        )
                        stop_res = rpc("tasks.stop", role_id=role_id, task_id=task2_id)[
                            "result"
                        ]
                        self.assertEqual(stop_res["id"], task2_id)
                        self.assertEqual(stop_res["status"], "cancelled")

                        # Run 4: long-running task + roles.delete must terminate process cleanly
                        del_cursor = len(notifications)
                        rpc(
                            "chat.send",
                            role_id=role_id,
                            text="再启动睡眠任务用于删角色",
                        )
                        pump_until(
                            lambda ns: any(
                                (u.get("event") or {}).get("type")
                                == "tool_approval_requested"
                                for u in ns[del_cursor:]
                            )
                        )
                        approval_del = next(
                            u["event"]
                            for u in notifications[del_cursor:]
                            if (u.get("event") or {}).get("type")
                            == "tool_approval_requested"
                        )
                        rpc(
                            "chat.resolve_approval",
                            role_id=role_id,
                            run_id=approval_del["run_id"],
                            approval_id=approval_del["approval_id"],
                            decision="approved",
                        )
                        pump_until(
                            lambda ns: any(
                                u.get("outcome") is not None for u in ns[del_cursor:]
                            )
                        )
                        del_res = rpc("roles.delete", role_id=role_id)
                        self.assertIsNone(del_res["result"])
                    finally:
                        process.stdin.close()
                        reader_thread.join(timeout=5)
                self.assertEqual(process.returncode, 0)

            with closing(connect(data_dir / "virtualmate-v9.sqlite3")) as db:
                self.assertEqual(
                    db.execute("SELECT COUNT(*) FROM task_registry").fetchone()[0], 0
                )

            # Part B: cold boot reconcile_startup silence
            cold_dir = base / "cold"
            cold_dir.mkdir()
            with closing(connect(cold_dir / "virtualmate-v9.sqlite3")) as conn:
                cold_role = Roles(conn).create("冷启动角色", "沉着")
                stale_task = TaskRegistry(conn).create(
                    cold_role.id, kind="bash", summary="遗留任务"
                )
                EventInbox(conn).enqueue(
                    cold_role.id,
                    source="bash",
                    kind="task_completed",
                    trust="workspace",
                    deliver_on_restart=False,
                    payload_json=json.dumps({"summary": "不应投递"}),
                )

            cold_reqs = [
                {"id": 1, "method": "tasks.list", "params": {"role_id": cold_role.id}},
                {
                    "id": 2,
                    "method": "chat.history",
                    "params": {"role_id": cold_role.id},
                },
            ]
            cold_proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "virtualmate.desktop",
                    "--data-dir",
                    str(cold_dir),
                ],
                input="\n".join(json.dumps(r) for r in cold_reqs) + "\n",
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=True,
                timeout=15,
            )
            cold_lines = [
                json.loads(line)
                for line in cold_proc.stdout.splitlines()
                if line.strip()
            ]
            # Strictly 2 RPC responses and ZERO startup notification broadcasts
            self.assertEqual(len(cold_lines), 2)
            self.assertEqual(cold_lines[0]["result"][0]["id"], stale_task.id)
            self.assertEqual(cold_lines[0]["result"][0]["status"], "interrupted")
            self.assertEqual(cold_lines[1]["result"]["entries"], [])
            with closing(connect(cold_dir / "virtualmate-v9.sqlite3")) as conn:
                self.assertFalse(EventInbox(conn).has_pending(cold_role.id))

    def test_desktop_settings_max_model_requests_and_pending_queue_rpcs(self) -> None:
        """验证 settings.update 的 max_model_requests 持久化与 chat.enqueue/pending_* 桌面 RPC。"""
        with tempfile.TemporaryDirectory() as directory:
            # 1. settings.update persists max_model_requests, preserves when omitted, clears on None, rejects invalid
            r_get, r_set5, r_preserve, r_clear, r_bad = session(
                directory,
                command("settings.get"),
                command("settings.update", max_model_requests=5),
                command("settings.update", web_enabled=False),
                command("settings.update", max_model_requests=None),
                command("settings.update", max_model_requests=0),
            )
            self.assertIsNone(r_get["result"]["settings"]["max_model_requests"])
            self.assertEqual(r_set5["result"]["settings"]["max_model_requests"], 5)
            self.assertEqual(r_preserve["result"]["settings"]["max_model_requests"], 5)
            self.assertFalse(r_preserve["result"]["settings"]["web_enabled"])
            self.assertIsNone(r_clear["result"]["settings"]["max_model_requests"])
            self.assertIn("error", r_bad)

        with tempfile.TemporaryDirectory() as directory:
            # 2. Live RPCs: chat.enqueue (idle->started, running->enqueued), pending_update, pending_remove, stop->paused, pending_resume
            first_req_entered = threading.Event()
            release_first_req = threading.Event()
            hold_ack = threading.Event()
            turn_index = 0

            def on_request(_idx: int, _payload: dict[str, Any]) -> ScriptedTurn:
                nonlocal turn_index
                turn_index += 1
                if turn_index == 1:
                    first_req_entered.set()
                    release_first_req.wait(timeout=10.0)
                    return ScriptedTurn(
                        tool_calls=(
                            ScriptedToolCall(
                                tool_call_id="t-1",
                                name="get_local_time",
                                arguments={},
                            ),
                        ),
                    )
                if turn_index == 2:
                    return ScriptedTurn(text_deltas=("转向后回复",))
                if turn_index == 3:
                    return ScriptedTurn(hold_cancel=True, text_deltas=("将被中断",))
                return ScriptedTurn(text_deltas=("恢复队列完成",))

            with ControlledFixtureServer(
                on_request=on_request,
                on_hold_cancel_ack=hold_ack.set,
            ) as server:
                env = {
                    **os.environ,
                    "VIRTUALMATE_MODEL_MODE": "fixture-controlled",
                    "VIRTUALMATE_MODEL_FIXTURE_PORT": str(server.port),
                }
                env.pop("OPENAI_API_KEY", None)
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
                    env=env,
                ) as process:
                    assert process.stdin and process.stdout
                    try:
                        role_resp = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            1,
                            "roles.create",
                            name="测试",
                            soul="温和",
                        )
                        role_id = role_resp["result"]["id"]

                        # Idle chat.enqueue starts immediately
                        enq1 = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            2,
                            "chat.enqueue",
                            role_id=role_id,
                            text="第一句",
                            mode="queue",
                        )
                        self.assertEqual(enq1["result"]["kind"], "started")
                        run_id_1 = enq1["result"]["run_id"]
                        self.assertTrue(first_req_entered.wait(timeout=10.0))

                        # Running chat.enqueue queues and updates pending_inputs
                        enq_q = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            3,
                            "chat.enqueue",
                            role_id=role_id,
                            text="要删除",
                            mode="queue",
                        )
                        self.assertEqual(enq_q["result"]["kind"], "enqueued")
                        del_id = enq_q["result"]["item"]["id"]

                        enq_s = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            4,
                            "chat.enqueue",
                            role_id=role_id,
                            text="初始文本",
                            mode="queue",
                        )
                        steer_id = enq_s["result"]["item"]["id"]

                        upd = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            5,
                            "chat.pending_update",
                            role_id=role_id,
                            input_id=steer_id,
                            text="转向文本",
                            mode="steer",
                        )
                        self.assertEqual(len(upd["result"]["items"]), 2)
                        self.assertEqual(upd["result"]["items"][1]["mode"], "steer")

                        rem = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            6,
                            "chat.pending_remove",
                            role_id=role_id,
                            input_id=del_id,
                        )
                        self.assertEqual(
                            [i["id"] for i in rem["result"]["items"]], [steer_id]
                        )

                        release_first_req.set()
                        while True:
                            line = json.loads(process.stdout.readline())
                            update = line.get("update")
                            if (
                                isinstance(update, dict)
                                and update.get("outcome") is not None
                                and update["outcome"]["run_id"] == run_id_1
                            ):
                                self.assertEqual(update["outcome"]["status"], "ok")
                                break

                        # Next run holds on cancel so we can test stop -> paused -> chat.pending_resume
                        enq_hold = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            7,
                            "chat.enqueue",
                            role_id=role_id,
                            text="触发中断",
                        )
                        run_id_2 = enq_hold["result"]["run_id"]
                        self.assertTrue(hold_ack.wait(timeout=10.0))
                        # Enqueue item while run 2 is active (before stopping)
                        enq_wait = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            8,
                            "chat.enqueue",
                            role_id=role_id,
                            text="恢复后继续",
                            mode="queue",
                        )
                        wait_id = enq_wait["result"]["item"]["id"]
                        send_and_read_response(
                            process.stdin,
                            process.stdout,
                            9,
                            "chat.stop",
                            run_id=run_id_2,
                        )
                        while True:
                            line = json.loads(process.stdout.readline())
                            update = line.get("update")
                            if (
                                isinstance(update, dict)
                                and update.get("outcome") is not None
                                and update["outcome"]["run_id"] == run_id_2
                            ):
                                self.assertEqual(
                                    update["outcome"]["status"], "cancelled"
                                )
                                break

                        hist = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            10,
                            "chat.history",
                            role_id=role_id,
                        )
                        self.assertTrue(hist["result"]["pending_inputs"]["paused"])
                        self.assertEqual(
                            [
                                i["id"]
                                for i in hist["result"]["pending_inputs"]["items"]
                            ],
                            [wait_id],
                        )

                        # While idle + paused, chat.enqueue appends instead of starting ahead
                        enq_paused = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            11,
                            "chat.enqueue",
                            role_id=role_id,
                            text="暂停追加",
                            mode="queue",
                        )
                        self.assertEqual(enq_paused["result"]["kind"], "enqueued")
                        self.assertTrue(
                            enq_paused["result"]["pending_inputs"]["paused"]
                        )
                        self.assertEqual(
                            len(enq_paused["result"]["pending_inputs"]["items"]), 2
                        )

                        # Atomic clear-all with input_id=None clears all and resets paused=False
                        cleared_all = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            12,
                            "chat.pending_remove",
                            role_id=role_id,
                            input_id=None,
                        )
                        self.assertEqual(cleared_all["result"]["items"], [])
                        self.assertFalse(cleared_all["result"]["paused"])

                        # Enqueue again when idle starts immediately and finishes
                        resumed = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            13,
                            "chat.enqueue",
                            role_id=role_id,
                            text="恢复后继续",
                        )
                        self.assertEqual(resumed["result"]["kind"], "started")
                        run_id_3 = resumed["result"]["run_id"]
                        while True:
                            line = json.loads(process.stdout.readline())
                            update = line.get("update")
                            if (
                                isinstance(update, dict)
                                and update.get("outcome") is not None
                                and update["outcome"]["run_id"] == run_id_3
                            ):
                                self.assertEqual(update["outcome"]["status"], "ok")
                                break

                        # Also verify chat.pending_resume on a paused queue
                        enq_empty_resume = send_and_read_response(
                            process.stdin,
                            process.stdout,
                            14,
                            "chat.pending_resume",
                            role_id=role_id,
                        )
                        self.assertEqual(
                            enq_empty_resume["result"]["pending_inputs"]["paused"],
                            False,
                        )
                    finally:
                        process.stdin.close()
