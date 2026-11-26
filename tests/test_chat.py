import asyncio
import base64
import json
import struct
import unittest
from collections.abc import AsyncGenerator
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from virtualmate.adapters._provider_events import (
    ProviderEvent,
    ProviderResponseEndEvent,
    ProviderResponseStartEvent,
    ProviderTextDeltaEvent,
    ProviderToolCallEvent,
)
from virtualmate.adapters.provider import ModelInput
from virtualmate.adapters.provider_stream import StreamingProvider
from virtualmate.agent import (
    AgentEndEvent,
    MessageStartEvent,
    MessageUpdateEvent,
    TurnEndEvent,
    local_time_tool,
)
from virtualmate.agent.provider_events import (
    AssistantMessageEvent,
    AssistantSnapshot,
    TextEndEvent,
)
from virtualmate.application import Chat, ChatOutcome, ChatUpdate, RoleLifecycle
from virtualmate.conversations import Conversations
from virtualmate.messages import (
    AssistantMessage,
    ToolCallContent,
    ToolResultMessage,
    message_text,
)
from virtualmate.role_memory import RoleMemories
from virtualmate.roles import AvatarStore, Roles
from virtualmate.storage import connect


class ChatTest(unittest.IsolatedAsyncioTestCase):
    async def test_late_stop_preserves_final_reply_save_outcome(self) -> None:
        class Model(StreamingProvider):
            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                yield ProviderResponseStartEvent(model="fixture")
                yield ProviderTextDeltaEvent(delta="final reply")
                yield ProviderResponseEndEvent(
                    finish_reason="stop", message=AssistantSnapshot()
                )

        for reject_save in (False, True):
            with (
                self.subTest(reject_save=reject_save),
                TemporaryDirectory() as directory,
                closing(connect(Path(directory) / "chat.sqlite3")) as connection,
            ):
                if reject_save:
                    connection.executescript("""
                        CREATE TRIGGER reject_assistant BEFORE INSERT ON message_entries
                        WHEN json_extract(NEW.message, '$.role') = 'assistant'
                        BEGIN SELECT RAISE(ABORT, 'synthetic write failure'); END;
                    """)
                roles = Roles(connection)
                role = roles.create("角色", "耐心")
                ended = asyncio.Event()
                stops: list[str] = []
                terminals: list[ChatUpdate] = []

                def notify(update: ChatUpdate) -> None:
                    event = update.event
                    if isinstance(event, MessageUpdateEvent) and isinstance(
                        event.assistant_message_event, TextEndEvent
                    ):
                        stops.append(event.run_id)
                        chat.stop(event.run_id)
                    if update.outcome is not None:
                        terminals.append(update)
                        ended.set()

                chat = Chat(
                    roles,
                    Conversations(connection),
                    RoleMemories(connection),
                    Model(),
                    Path(directory) / "traces",
                    notify,
                )
                run_id = chat.start(role.id, text="user question")
                try:
                    async with asyncio.timeout(5):
                        await ended.wait()
                finally:
                    await chat.close()

                self.assertEqual(stops, [run_id])
                self.assertEqual(
                    [
                        (item.outcome.run_id, item.outcome.status)
                        for item in terminals
                        if item.outcome is not None
                    ],
                    [(run_id, "error" if reject_save else "ok")],
                )
                self.assertEqual(
                    [
                        item.event.status
                        for item in terminals
                        if isinstance(item.event, AgentEndEvent)
                    ],
                    ["ok"],
                )
                messages = [entry.message for entry in chat.history(role.id).entries]
                self.assertEqual(
                    [message_text(message) for message in messages],
                    ["user question"]
                    if reject_save
                    else ["user question", "final reply"],
                )
                if not reject_save:
                    reply = messages[-1]
                    assert isinstance(reply, AssistantMessage)
                    self.assertEqual(reply.finish_reason, "stop")

    async def test_failed_tool_result_save_rolls_back_the_call_batch(self) -> None:
        class Model(StreamingProvider):
            requests = 0

            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                self.requests += 1
                yield ProviderResponseStartEvent(model="fixture")
                yield ProviderToolCallEvent(
                    tool_call=ToolCallContent(
                        tool_call_id="clock", name="get_local_time", arguments={}
                    )
                )
                yield ProviderResponseEndEvent(
                    finish_reason="tool_calls", message=AssistantSnapshot()
                )

        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "chat.sqlite3")) as connection,
        ):
            connection.executescript("""
                CREATE TRIGGER reject_tool_result BEFORE INSERT ON message_entries
                WHEN json_extract(NEW.message, '$.role') = 'tool'
                BEGIN SELECT RAISE(ABORT, 'synthetic write failure'); END;
            """)
            roles = Roles(connection)
            role = roles.create("角色", "耐心")
            model = Model()
            ended = asyncio.Event()
            updates: list[ChatUpdate] = []

            def notify(update: ChatUpdate) -> None:
                updates.append(update)
                if update.outcome is not None:
                    ended.set()

            chat = Chat(
                roles,
                Conversations(connection),
                RoleMemories(connection),
                model,
                Path(directory) / "traces",
                notify,
                tools=(local_time_tool(),),
            )
            chat.start(role.id, text="现在几点？")
            try:
                async with asyncio.timeout(5):
                    await ended.wait()
            finally:
                await chat.close()

            self.assertEqual(model.requests, 1)
            history = chat.history(role.id)
            self.assertEqual(
                [entry.message.role for entry in history.entries], ["user"]
            )
            self.assertEqual(history.recovery, "retry")
            self.assertFalse(
                any(
                    isinstance(update.event, MessageStartEvent)
                    and isinstance(update.event.message, ToolResultMessage)
                    for update in updates
                )
            )
            terminal_update = updates[-1]
            assert terminal_update.outcome is not None
            self.assertEqual(terminal_update.outcome.status, "error")
            self.assertEqual(
                terminal_update.outcome.error, "助手回复保存失败，未写入聊天记录。"
            )
            assert isinstance(terminal_update.event, AgentEndEvent)
            self.assertEqual(terminal_update.event.status, "cancelled")
            rounds = [
                update.event
                for update in updates
                if isinstance(update.event, TurnEndEvent)
            ]
            self.assertEqual(
                [(event.round_number, event.status) for event in rounds], [(1, "ok")]
            )

    async def test_notification_failure_does_not_lose_committed_reply(self) -> None:
        class Model(StreamingProvider):
            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                yield ProviderResponseStartEvent(model="fixture")
                yield ProviderTextDeltaEvent(delta="first ")
                yield ProviderTextDeltaEvent(delta="second")
                yield ProviderResponseEndEvent(
                    finish_reason="stop", message=AssistantSnapshot()
                )

        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "chat.sqlite3"
            ended = asyncio.Event()
            terminal_updates: list[ChatOutcome] = []
            failed_notifications: list[str] = []

            def notify(update: ChatUpdate) -> None:
                if (
                    isinstance(update.event, MessageUpdateEvent)
                    and not failed_notifications
                ):
                    failed_notifications.append(update.event.run_id)
                    raise RuntimeError("notification receiver detached")
                if update.outcome is not None:
                    terminal_updates.append(update.outcome)
                    ended.set()

            with closing(connect(db_path)) as connection:
                roles = Roles(connection)
                role = roles.create("角色", "耐心")
                chat = Chat(
                    roles,
                    Conversations(connection),
                    RoleMemories(connection),
                    Model(),
                    Path(directory) / "traces",
                    notify,
                )
                run_id = chat.start(role.id, text="user question")
                try:
                    async with asyncio.timeout(5):
                        await ended.wait()
                finally:
                    await chat.close()

            self.assertEqual(failed_notifications, [run_id])
            self.assertEqual(
                [(update.run_id, update.status) for update in terminal_updates],
                [(run_id, "ok")],
            )
            with closing(connect(db_path)) as reopened:
                chat = Chat(
                    Roles(reopened),
                    Conversations(reopened),
                    RoleMemories(reopened),
                    Model(),
                    Path(directory) / "traces",
                    notify,
                )
                messages = [entry.message for entry in chat.history(role.id).entries]

            self.assertEqual(
                [message.role for message in messages], ["user", "assistant"]
            )
            self.assertEqual(
                [message_text(message) for message in messages],
                ["user question", "first second"],
            )
            assert isinstance(messages[-1], AssistantMessage)
            self.assertEqual(messages[-1].finish_reason, "stop")

    async def test_trace_warning_and_raw_model_error_surface_cleanly(self) -> None:
        class GoodModel(StreamingProvider):
            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                yield ProviderResponseStartEvent(model="fixture")
                yield ProviderTextDeltaEvent(delta="ok")
                yield ProviderResponseEndEvent(
                    finish_reason="stop", message=AssistantSnapshot()
                )

        class BrokenRawModel:
            async def stream_response(
                self, request: ModelInput, stop: asyncio.Event
            ) -> AsyncGenerator[AssistantMessageEvent]:
                raise RuntimeError("unexpected adapter crash")
                yield  # pragma: no cover

        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "chat.sqlite3")) as connection,
        ):
            roles = Roles(connection)
            role = roles.create("角色", "耐心")
            blocked_trace_dir = Path(directory) / "not-a-dir"
            blocked_trace_dir.write_text("file", encoding="utf-8")

            ended = asyncio.Event()
            updates: list[ChatUpdate] = []

            def notify(update: ChatUpdate) -> None:
                updates.append(update)
                if update.outcome is not None:
                    ended.set()

            chat = Chat(
                roles,
                Conversations(connection),
                RoleMemories(connection),
                GoodModel(),
                blocked_trace_dir,
                notify,
            )
            chat.start(role.id, text="hello")
            try:
                async with asyncio.timeout(5):
                    await ended.wait()
            finally:
                await chat.close()

            terminal = updates[-1]
            assert terminal.outcome is not None
            self.assertEqual(terminal.outcome.status, "ok")
            self.assertIsNotNone(terminal.outcome.warning)
            assert isinstance(terminal.event, AgentEndEvent)
            self.assertEqual(terminal.event.status, "ok")
            self.assertFalse(hasattr(terminal.event, "warning"))

            ended.clear()
            updates.clear()
            trace_dir = Path(directory) / "traces"
            broken_chat = Chat(
                roles,
                Conversations(connection),
                RoleMemories(connection),
                BrokenRawModel(),
                trace_dir,
                notify,
            )
            run_id = broken_chat.start(role.id, text="trigger crash")
            try:
                async with asyncio.timeout(5):
                    await ended.wait()
            finally:
                await broken_chat.close()

            failed = updates[-1]
            assert failed.outcome is not None
            self.assertEqual(failed.outcome.status, "error")
            self.assertEqual(failed.outcome.recovery, "retry")
            assert isinstance(failed.event, AgentEndEvent)
            self.assertEqual(failed.event.status, "error")
            self.assertEqual(failed.event.error, failed.outcome.error)
            trace = json.loads((trace_dir / f"{run_id}.json").read_text("utf-8"))
            self.assertEqual(
                [(stage["name"], stage["status"]) for stage in trace["stages"]],
                [("user_persistence", "ok"), ("context", "ok"), ("run", "error")],
            )

    async def test_role_lifecycle_guards_active_run_and_clears_state_on_delete(
        self,
    ) -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        class ControlledFailModel(StreamingProvider):
            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                started.set()
                await release.wait()
                raise RuntimeError("synthetic mid-stream failure")
                yield  # pragma: no cover

        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "chat.sqlite3")) as connection,
        ):
            roles = Roles(connection)
            conversations = Conversations(connection)
            memories = RoleMemories(connection)
            role_a = roles.create("小岚", "温和")
            role_b = roles.create("阿衡", "理性")
            role_c = roles.create("林夏", "沉稳")
            memories.add(role_a.id, "记住小岚的设定")
            memories.add(role_c.id, "保留林夏的记忆")

            ended = asyncio.Event()
            active_during_outcome: list[bool] = []

            def notify(update: ChatUpdate) -> None:
                if update.outcome is not None:
                    active_during_outcome.append(chat.has_active_run(update.role_id))
                    ended.set()

            chat = Chat(
                roles,
                conversations,
                memories,
                ControlledFailModel(),
                Path(directory) / "traces",
                notify,
            )
            lifecycle = RoleLifecycle(roles, chat)
            chat.start(role_a.id, text="你好")
            try:
                async with asyncio.timeout(5):
                    await started.wait()

                self.assertTrue(chat.has_active_run(role_a.id))
                self.assertFalse(chat.has_active_run(role_b.id))
                self.assertEqual(lifecycle.get(role_a.id), role_a)
                self.assertEqual(
                    [item.id for item in lifecycle.list()],
                    [role_a.id, role_b.id, role_c.id],
                )

                with self.assertRaisesRegex(
                    ValueError, "当前角色正在回复，暂时无法编辑角色。"
                ):
                    lifecycle.update(role_a.id, name="改名", soul="新灵魂")
                with self.assertRaisesRegex(
                    ValueError, "当前角色正在回复，暂时无法删除角色。"
                ):
                    lifecycle.delete(role_a.id)

                updated_b = lifecycle.update(
                    role_b.id,
                    name="阿衡改",
                    soul="更冷静",
                    summary="副角色简介",
                    relationship="同事",
                    example_dialogue="阿衡：先看数据。",
                )
                self.assertEqual(updated_b.name, "阿衡改")
                self.assertIsNone(lifecycle.delete(role_b.id))

                release.set()
                async with asyncio.timeout(5):
                    await ended.wait()
            finally:
                await chat.close()

            self.assertEqual(active_during_outcome, [False])
            self.assertFalse(chat.has_active_run(role_a.id))
            self.assertEqual(chat.recovery.get(role_a.id), "retry")

            self.assertIsNone(lifecycle.delete(role_a.id))
            self.assertNotIn(role_a.id, chat.recovery)
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM roles WHERE id = ?", (role_a.id,)
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM conversations WHERE role_id = ?", (role_a.id,)
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM message_entries").fetchone()[
                    0
                ],
                0,
            )
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM role_memories WHERE role_id = ?", (role_a.id,)
                ).fetchone()[0],
                0,
            )
            self.assertEqual([item.id for item in lifecycle.list()], [role_c.id])
            self.assertEqual(
                [item.text for item in memories.list_for_role(role_c.id)],
                ["保留林夏的记忆"],
            )

    async def test_role_edit_updates_next_turn_instructions_preserving_history_and_memories(
        self,
    ) -> None:
        recorded_requests: list[ModelInput] = []

        class RecordingModel(StreamingProvider):
            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                recorded_requests.append(request)
                yield ProviderResponseStartEvent(model="fixture")
                yield ProviderTextDeltaEvent(delta=f"reply-{len(recorded_requests)}")
                yield ProviderResponseEndEvent(
                    finish_reason="stop", message=AssistantSnapshot()
                )

        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "chat.sqlite3")) as connection,
        ):
            roles = Roles(connection)
            conversations = Conversations(connection)
            memories = RoleMemories(connection)
            role = roles.create(
                "小岚",
                "温和耐心",
                summary="仅展示的初版简介",
                relationship="老朋友",
                example_dialogue="用户：在吗\n小岚：一直都在。",
            )
            memories.add(role.id, "喜欢喝热茶")

            ended = asyncio.Event()

            def notify(update: ChatUpdate) -> None:
                if update.outcome is not None:
                    ended.set()

            chat = Chat(
                roles,
                conversations,
                memories,
                RecordingModel(),
                Path(directory) / "traces",
                notify,
            )
            lifecycle = RoleLifecycle(roles, chat)

            try:
                chat.start(role.id, text="第一句")
                async with asyncio.timeout(5):
                    await ended.wait()

                lifecycle.update(
                    role.id,
                    name="阿岚",
                    soul="干脆利落",
                    summary="仅展示的新版简介",
                    relationship="默契搭档",
                    example_dialogue="用户：走吗\n阿岚：马上出发。",
                )

                ended.clear()
                chat.start(role.id, text="第二句")
                async with asyncio.timeout(5):
                    await ended.wait()
            finally:
                await chat.close()

            self.assertEqual(len(recorded_requests), 2)
            first_instructions = recorded_requests[0].instructions
            self.assertIn("小岚", first_instructions)
            self.assertIn("温和耐心", first_instructions)
            self.assertIn("老朋友", first_instructions)
            self.assertIn("一直都在。", first_instructions)
            self.assertIn("喜欢喝热茶", first_instructions)
            self.assertNotIn("仅展示的初版简介", first_instructions)

            second_instructions = recorded_requests[1].instructions
            self.assertIn("阿岚", second_instructions)
            self.assertIn("干脆利落", second_instructions)
            self.assertIn("默契搭档", second_instructions)
            self.assertIn("马上出发。", second_instructions)
            self.assertIn("喜欢喝热茶", second_instructions)
            self.assertNotIn("小岚", second_instructions)
            self.assertNotIn("温和耐心", second_instructions)
            self.assertNotIn("老朋友", second_instructions)
            self.assertNotIn("一直都在。", second_instructions)
            self.assertNotIn("仅展示的新版简介", second_instructions)

            self.assertEqual(
                [message_text(msg) for msg in recorded_requests[1].messages],
                ["第一句", "reply-1", "第二句"],
            )

    async def test_role_lifecycle_cleans_avatar_on_delete_and_guards_active_run(
        self,
    ) -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        class ControlledModel(StreamingProvider):
            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                started.set()
                await release.wait()
                yield ProviderResponseStartEvent(model="fixture")
                yield ProviderTextDeltaEvent(delta="done")
                yield ProviderResponseEndEvent(
                    finish_reason="stop", message=AssistantSnapshot()
                )

        png_b64 = base64.b64encode(
            b"\x89PNG\r\n\x1a\n"
            + struct.pack(">I", 13)
            + b"IHDR"
            + struct.pack(">II", 8, 8)
            + b"\x08\x02\x00\x00\x00\x00\x00\x00\x00"
        ).decode("ascii")

        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "chat.sqlite3")) as connection,
        ):
            avatars_dir = Path(directory) / "avatars"
            avatars = AvatarStore(avatars_dir)
            roles = Roles(connection)
            ended = asyncio.Event()

            def notify(update: ChatUpdate) -> None:
                if update.outcome is not None:
                    ended.set()

            chat = Chat(
                roles,
                Conversations(connection),
                RoleMemories(connection),
                ControlledModel(),
                Path(directory) / "traces",
                notify,
            )
            lifecycle = RoleLifecycle(roles, chat, avatars=avatars)
            role = lifecycle.create("小岚", "温和", avatar_base64=png_b64)
            assert role.avatar is not None
            self.assertTrue((avatars_dir / role.avatar).is_file())

            chat.start(role.id, text="你好")
            try:
                async with asyncio.timeout(5):
                    await started.wait()

                with self.assertRaisesRegex(
                    ValueError, "当前角色正在回复，暂时无法编辑角色。"
                ):
                    lifecycle.update(
                        role.id,
                        name="小岚",
                        soul="温和",
                        avatar_action="remove",
                    )
                self.assertTrue((avatars_dir / role.avatar).is_file())

                release.set()
                async with asyncio.timeout(5):
                    await ended.wait()
            finally:
                await chat.close()

            deleted_avatar = lifecycle.delete(role.id)
            self.assertEqual(deleted_avatar, role.avatar)
            self.assertFalse((avatars_dir / role.avatar).exists())
