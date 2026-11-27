import asyncio
import base64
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
    AgentEvent,
    ChatPayload,
    ContextPayload,
    ContextPrepared,
    InvokeAgentPayload,
    MessageStartEvent,
    MessageUpdateEvent,
    PersistenceRecorded,
    RunObserver,
    RunTrace,
    RunTrigger,
    TraceCaptureConfig,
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
from virtualmate.traces import (
    FailingTraceSink,
    TraceStore,
    close_traces,
    connect_traces,
)


class RecordingTraceSink:
    def __init__(self) -> None:
        self.traces: list[RunTrace] = []

    def record(self, trace: RunTrace) -> None:
        self.traces.append(trace)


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
                        CREATE TRIGGER reject_assistant BEFORE INSERT ON conversation_entries
                        WHEN NEW.kind = 'message' AND json_extract(NEW.payload, '$.role') = 'assistant'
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
                    RecordingTraceSink(),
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
                CREATE TRIGGER reject_tool_result BEFORE INSERT ON conversation_entries
                WHEN NEW.kind = 'message' AND json_extract(NEW.payload, '$.role') = 'tool'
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

            sink = RecordingTraceSink()
            chat = Chat(
                roles,
                Conversations(connection),
                RoleMemories(connection),
                model,
                sink,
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
            self.assertEqual(len(sink.traces), 1)
            self.assertEqual(sink.traces[0].status, "error")
            self.assertEqual(sink.traces[0].stop_reason, "persistence_error")
            self.assertTrue(
                any(
                    span.operation == "persistence"
                    and span.status == "error"
                    and span.error_type == "storage_error"
                    for span in sink.traces[0].spans
                )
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
                    RecordingTraceSink(),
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
                    RecordingTraceSink(),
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
                FailingTraceSink("read-only traces db"),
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
            self.assertEqual(
                terminal.outcome.warning, "运行轨迹写入失败，请检查数据目录权限。"
            )
            assert isinstance(terminal.event, AgentEndEvent)
            self.assertEqual(terminal.event.status, "ok")
            self.assertFalse(hasattr(terminal.event, "warning"))
            self.assertEqual(
                [
                    message_text(entry.message)
                    for entry in chat.history(role.id).entries
                ],
                ["hello", "ok"],
            )

            ended.clear()
            updates.clear()
            trace_db = Path(directory) / "traces.sqlite3"
            trace_conn = connect_traces(trace_db)
            try:
                store = TraceStore(trace_conn)
                broken_chat = Chat(
                    roles,
                    Conversations(connection),
                    RoleMemories(connection),
                    BrokenRawModel(),
                    store,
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
                self.assertIsNone(failed.outcome.warning)
                self.assertEqual(failed.outcome.recovery, "retry")
                assert isinstance(failed.event, AgentEndEvent)
                self.assertEqual(failed.event.status, "error")
                self.assertEqual(failed.event.error, failed.outcome.error)
                trace = store.get_run(run_id)
                assert trace is not None
                self.assertEqual(trace.status, "error")
                self.assertEqual(trace.stop_reason, "model_error")
                self.assertFalse(trace.content_captured)
                self.assertEqual(
                    [(span.operation, span.status) for span in trace.spans],
                    [
                        ("invoke_agent", "error"),
                        ("user_persistence", "ok"),
                        ("context", "ok"),
                        ("chat", "error"),
                    ],
                )
            finally:
                close_traces(trace_conn)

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
                RecordingTraceSink(),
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
                connection.execute(
                    "SELECT COUNT(*) FROM conversation_entries"
                ).fetchone()[0],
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
                RecordingTraceSink(),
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
                RecordingTraceSink(),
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

    async def test_observer_factories_fan_out_facts_and_isolate_errors(self) -> None:
        class Model(StreamingProvider):
            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                yield ProviderResponseStartEvent(model="fixture")
                yield ProviderTextDeltaEvent(delta="已收到。")
                yield ProviderResponseEndEvent(
                    finish_reason="stop", message=AssistantSnapshot()
                )

        recorded: list[tuple[str, object]] = []

        class RecordingObserver:
            def __init__(self, run_id: str, role_id: str, trigger: RunTrigger) -> None:
                self.meta = (run_id, role_id, trigger)

            def on_context(self, fact: ContextPrepared) -> None:
                recorded.append(("context", fact))

            def on_event(self, event: AgentEvent) -> None:
                recorded.append(("event", event.type))

            def on_persistence(self, fact: PersistenceRecorded) -> None:
                recorded.append(("persistence", fact.operation))

        class BrokenObserver:
            def on_context(self, fact: ContextPrepared) -> None:
                raise RuntimeError("context observer crash")

            def on_event(self, event: AgentEvent) -> None:
                raise RuntimeError("event observer crash")

            def on_persistence(self, fact: PersistenceRecorded) -> None:
                raise RuntimeError("persistence observer crash")

        def make_recording(
            run_id: str, role_id: str, trigger: RunTrigger
        ) -> RunObserver:
            return RecordingObserver(run_id, role_id, trigger)

        def make_broken(run_id: str, role_id: str, trigger: RunTrigger) -> RunObserver:
            return BrokenObserver()

        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "chat.sqlite3")) as connection,
        ):
            roles = Roles(connection)
            role = roles.create("小岚", "温和")
            sink = RecordingTraceSink()
            ended = asyncio.Event()
            outcomes: list[ChatOutcome] = []

            def notify(update: ChatUpdate) -> None:
                if update.outcome is not None:
                    outcomes.append(update.outcome)
                    ended.set()

            chat = Chat(
                roles,
                Conversations(connection),
                RoleMemories(connection),
                Model(),
                sink,
                notify,
                observer_factories=(make_recording, make_broken),
            )
            run_id = chat.start(role.id, text="测试扇出")
            try:
                async with asyncio.timeout(5):
                    await ended.wait()
            finally:
                await chat.close()

            self.assertEqual(len(outcomes), 1)
            self.assertEqual(outcomes[0].status, "ok")
            self.assertIsNone(outcomes[0].warning)
            self.assertEqual(len(sink.traces), 1)
            self.assertEqual(sink.traces[0].run_id, run_id)
            self.assertEqual(sink.traces[0].trigger, "send")
            self.assertEqual(recorded[0], ("persistence", "user_persistence"))
            self.assertEqual(recorded[1][0], "context")
            self.assertIn(("persistence", "persistence"), recorded)
            self.assertIn(("event", "agent_end"), recorded)

    async def test_capture_content_redacts_and_truncates_while_default_omits_payload(
        self,
    ) -> None:
        class SecretModel(StreamingProvider):
            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                yield ProviderResponseStartEvent(model="fixture")
                yield ProviderTextDeltaEvent(
                    delta="Authorization: Bearer supersecretvalue12345 " + ("x" * 90)
                )
                yield ProviderResponseEndEvent(
                    finish_reason="stop", message=AssistantSnapshot()
                )

        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "chat.sqlite3")) as connection,
        ):
            roles = Roles(connection)
            role = roles.create("小岚", "温和")
            trace_conn = connect_traces(Path(directory) / "traces.sqlite3")
            try:
                store = TraceStore(trace_conn)
                ended = asyncio.Event()

                def notify(update: ChatUpdate) -> None:
                    if update.outcome is not None:
                        ended.set()

                default_chat = Chat(
                    roles,
                    Conversations(connection),
                    RoleMemories(connection),
                    SecretModel(),
                    store,
                    notify,
                )
                default_run = default_chat.start(
                    role.id, text="token sk-secret1234567890"
                )
                try:
                    async with asyncio.timeout(5):
                        await ended.wait()
                finally:
                    await default_chat.close()

                default_trace = store.get_run(default_run)
                assert default_trace is not None
                self.assertFalse(default_trace.content_captured)
                self.assertTrue(
                    all(span.payload is None for span in default_trace.spans)
                )
                self.assertNotIn("sk-secret1234567890", default_trace.model_dump_json())

                ended.clear()
                captured_chat = Chat(
                    roles,
                    Conversations(connection),
                    RoleMemories(connection),
                    SecretModel(),
                    store,
                    notify,
                    capture=TraceCaptureConfig(capture_content=True, max_text_chars=50),
                )
                captured_run = captured_chat.start(
                    role.id,
                    text="use sk-secret1234567890 " + ("y" * 80),
                )
                try:
                    async with asyncio.timeout(5):
                        await ended.wait()
                finally:
                    await captured_chat.close()

                captured_trace = store.get_run(captured_run)
                assert captured_trace is not None
                self.assertTrue(captured_trace.content_captured)
                serialized = captured_trace.model_dump_json()
                self.assertNotIn("sk-secret1234567890", serialized)
                self.assertNotIn("supersecretvalue12345", serialized)
                self.assertIn("<REDACTED>", serialized)
                self.assertIn("... [truncated ", serialized)

                root_span = captured_trace.spans[0]
                assert isinstance(root_span.payload, InvokeAgentPayload)
                self.assertTrue(root_span.payload.truncated)
                ctx_span = next(
                    span for span in captured_trace.spans if span.operation == "context"
                )
                assert isinstance(ctx_span.payload, ContextPayload)
                self.assertTrue(ctx_span.payload.user_input_truncated)
                chat_span = next(
                    span for span in captured_trace.spans if span.operation == "chat"
                )
                assert isinstance(chat_span.payload, ChatPayload)
                self.assertTrue(chat_span.payload.reply_truncated)
            finally:
                close_traces(trace_conn)
