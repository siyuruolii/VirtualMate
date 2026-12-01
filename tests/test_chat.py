import asyncio
import base64
import struct
import unittest
from collections.abc import AsyncGenerator
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from pydantic import JsonValue

from virtualmate.adapters._provider_events import (
    ProviderErrorEvent,
    ProviderEvent,
    ProviderResponseEndEvent,
    ProviderResponseStartEvent,
    ProviderTextDeltaEvent,
    ProviderToolCallEvent,
)
from virtualmate.adapters.provider import ModelInput, ToolDefinition
from virtualmate.adapters.provider_stream import StreamingProvider
from virtualmate.agent import (
    AgentEndEvent,
    AgentEvent,
    ChatPayload,
    CompactionEndEvent,
    CompactionPolicy,
    CompactionRecorded,
    CompactionStartEvent,
    ContextPayload,
    ContextPrepared,
    InvokeAgentPayload,
    MessageStartEvent,
    MessageUpdateEvent,
    PersistenceRecorded,
    RunObserver,
    RunTrace,
    RunTrigger,
    Tool,
    ToolResultPruningPolicy,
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
from virtualmate.conversations import (
    CompactionEntry,
    Conversations,
    PersonaUpdatedEntry,
    ToolResultPrunedEntry,
)
from virtualmate.messages import (
    AssistantMessage,
    TextContent,
    ToolCallContent,
    ToolResult,
    ToolResultMessage,
    Usage,
    UserMessage,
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

            def on_compaction(self, fact: CompactionRecorded) -> None:
                recorded.append(("compaction", fact.outcome))

            def on_memory_flush(self, fact: object) -> None:
                recorded.append(("memory_flush", fact))

            def on_memory_consolidation(self, fact: object) -> None:
                recorded.append(("memory_consolidation", fact))

            def on_event(self, event: AgentEvent) -> None:
                recorded.append(("event", event.type))

            def on_persistence(self, fact: PersistenceRecorded) -> None:
                recorded.append(("persistence", fact.operation))

        class BrokenObserver:
            def on_context(self, fact: ContextPrepared) -> None:
                raise RuntimeError("context observer crash")

            def on_compaction(self, fact: CompactionRecorded) -> None:
                raise RuntimeError("compaction observer crash")

            def on_memory_flush(self, fact: object) -> None:
                raise RuntimeError("memory flush observer crash")

            def on_memory_consolidation(self, fact: object) -> None:
                raise RuntimeError("memory consolidation observer crash")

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

    async def test_below_watermark_tool_results_are_not_pruned(self) -> None:
        recorded_requests: list[ModelInput] = []
        large_payload = "L" * 1200

        async def read_log(
            arguments: dict[str, JsonValue], _progress: object, _stop: object
        ) -> ToolResult:
            return ToolResult.from_text(
                large_payload,
                metadata={"path": str(arguments["path"]), "next_offset": 1201},
            )

        read_log_tool = Tool(
            definition=ToolDefinition(
                name="read",
                description="读取日志",
                parameters={
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                },
            ),
            execute=read_log,
        )

        class TwoTurnModel(StreamingProvider):
            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                recorded_requests.append(request)
                yield ProviderResponseStartEvent(model="fixture")
                if len(recorded_requests) == 1:
                    yield ProviderToolCallEvent(
                        tool_call=ToolCallContent(
                            tool_call_id="tc-1",
                            name="read",
                            arguments={"path": "logs/a.log"},
                        )
                    )
                    yield ProviderResponseEndEvent(
                        finish_reason="tool_calls", message=AssistantSnapshot()
                    )
                    return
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
            role = roles.create("小岚", "温和")
            sink = RecordingTraceSink()
            ended = asyncio.Event()

            def notify(update: ChatUpdate) -> None:
                if update.outcome is not None:
                    ended.set()

            chat = Chat(
                roles,
                conversations,
                RoleMemories(connection),
                TwoTurnModel(),
                sink,
                notify,
                tools=(read_log_tool,),
                pruning_policy=ToolResultPruningPolicy(
                    high_watermark_tokens=10_000,
                    low_watermark_tokens=5_000,
                    min_result_chars=500,
                ),
            )
            try:
                chat.start(role.id, text="先读日志")
                async with asyncio.timeout(5):
                    await ended.wait()

                ended.clear()
                chat.start(role.id, text="再确认一下")
                async with asyncio.timeout(5):
                    await ended.wait()
            finally:
                await chat.close()

            self.assertEqual(len(recorded_requests), 3)
            turn2_tools = [
                msg
                for msg in recorded_requests[2].messages
                if isinstance(msg, ToolResultMessage)
            ]
            self.assertEqual(len(turn2_tools), 1)
            self.assertEqual(message_text(turn2_tools[0]), large_payload)
            self.assertFalse(
                any(
                    isinstance(entry, ToolResultPrunedEntry)
                    for entry in conversations.timeline_for_role(role.id)
                )
            )
            turn2_budget = sink.traces[-1].context_budget
            assert turn2_budget is not None
            self.assertFalse(turn2_budget.compaction_applied)
            self.assertEqual(turn2_budget.pruned_tool_result_count, 0)
            self.assertEqual(turn2_budget.pruned_chars, 0)

    async def test_tool_result_pruning_persists_replays_after_restart_and_preserves_hysteresis(
        self,
    ) -> None:
        recorded_requests: list[ModelInput] = []
        payload_a = "A" * 2400
        payload_b = "B" * 2400

        async def read_log(
            arguments: dict[str, JsonValue], _progress: object, _stop: object
        ) -> ToolResult:
            path_arg = str(arguments["path"])
            text = payload_a if path_arg.endswith("a.log") else payload_b
            return ToolResult.from_text(
                text,
                metadata={"path": path_arg, "next_offset": len(text) + 1},
            )

        read_log_tool = Tool(
            definition=ToolDefinition(
                name="read",
                description="读取日志",
                parameters={
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                },
            ),
            execute=read_log,
        )

        class MultiTurnModel(StreamingProvider):
            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                recorded_requests.append(request)
                call_idx = len(recorded_requests)
                yield ProviderResponseStartEvent(model="fixture")
                if call_idx == 1:
                    yield ProviderToolCallEvent(
                        tool_call=ToolCallContent(
                            tool_call_id="tc-a",
                            name="read",
                            arguments={"path": "logs/a.log"},
                        )
                    )
                    yield ProviderResponseEndEvent(
                        finish_reason="tool_calls", message=AssistantSnapshot()
                    )
                    return
                if call_idx == 3:
                    yield ProviderToolCallEvent(
                        tool_call=ToolCallContent(
                            tool_call_id="tc-b",
                            name="read",
                            arguments={"path": "logs/b.log"},
                        )
                    )
                    yield ProviderResponseEndEvent(
                        finish_reason="tool_calls", message=AssistantSnapshot()
                    )
                    return
                yield ProviderTextDeltaEvent(delta=f"reply-{call_idx}")
                yield ProviderResponseEndEvent(
                    finish_reason="stop", message=AssistantSnapshot()
                )

        policy = ToolResultPruningPolicy(
            high_watermark_tokens=2240,
            low_watermark_tokens=1840,
            min_result_chars=500,
        )

        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "chat.sqlite3"
            sink = RecordingTraceSink()
            ended = asyncio.Event()

            def notify(update: ChatUpdate) -> None:
                if update.outcome is not None:
                    ended.set()

            with closing(connect(db_path)) as connection:
                roles = Roles(connection)
                conversations = Conversations(connection)
                role = roles.create("小岚", "温和")
                chat = Chat(
                    roles,
                    conversations,
                    RoleMemories(connection),
                    MultiTurnModel(),
                    sink,
                    notify,
                    tools=(read_log_tool,),
                    pruning_policy=policy,
                )
                try:
                    chat.start(role.id, text="读第一份日志")
                    async with asyncio.timeout(5):
                        await ended.wait()

                    ended.clear()
                    chat.start(role.id, text="读第二份日志")
                    async with asyncio.timeout(5):
                        await ended.wait()

                    # Turn 3 crosses high watermark (1400), pruning only tool A down below low watermark (1000)
                    ended.clear()
                    chat.start(
                        role.id,
                        text="总结两份日志的详细要点与核心结论" + ("。" * 55),
                    )
                    async with asyncio.timeout(5):
                        await ended.wait()
                finally:
                    await chat.close()

                timeline_before_restart = conversations.timeline_for_role(role.id)
                pruned_entries = [
                    entry
                    for entry in timeline_before_restart
                    if isinstance(entry, ToolResultPrunedEntry)
                ]
                self.assertEqual(len(pruned_entries), 1)
                history_tools = [
                    entry.message
                    for entry in chat.history(role.id).entries
                    if isinstance(entry.message, ToolResultMessage)
                ]
                self.assertEqual(len(history_tools), 2)
                tool_a_id = history_tools[0].message_id
                self.assertEqual(pruned_entries[0].target_message_ids, (tool_a_id,))
                # Full original text stays intact in UI history view
                self.assertEqual(message_text(history_tools[0]), payload_a)
                self.assertEqual(message_text(history_tools[1]), payload_b)

                turn3_tools = [
                    msg
                    for msg in recorded_requests[4].messages
                    if isinstance(msg, ToolResultMessage)
                ]
                self.assertEqual(len(turn3_tools), 2)
                placeholder_a = message_text(turn3_tools[0])
                self.assertIn("历史工具输出已省略", placeholder_a)
                self.assertIn("tool=read", placeholder_a)
                self.assertIn("path=logs/a.log", placeholder_a)
                self.assertIn("next_offset=2401", placeholder_a)
                self.assertIn("original_chars=2400", placeholder_a)
                self.assertNotIn("AAAA", placeholder_a)
                self.assertEqual(message_text(turn3_tools[1]), payload_b)

                turn3_trace = sink.traces[2]
                assert turn3_trace.context_budget is not None
                self.assertTrue(turn3_trace.context_budget.compaction_applied)
                self.assertEqual(turn3_trace.context_budget.pruned_tool_result_count, 1)
                self.assertGreater(turn3_trace.context_budget.pruned_chars, 2000)
                span_ops = [span.operation for span in turn3_trace.spans]
                ctx_idx = span_ops.index("context")
                chat_idx = span_ops.index("chat")
                prune_spans = [
                    span
                    for span in turn3_trace.spans[ctx_idx + 1 : chat_idx]
                    if span.operation == "persistence"
                ]
                self.assertEqual(len(prune_spans), 1)
                self.assertEqual(prune_spans[0].status, "ok")
                self.assertEqual(
                    prune_spans[0].attributes.get("saved_message_ids"), [tool_a_id]
                )

            # Simulate app restart: reopen DB and instantiate a fresh Chat
            reopened_sink = RecordingTraceSink()
            ended.clear()
            with closing(connect(db_path)) as reopened_conn:
                reopened_conversations = Conversations(reopened_conn)
                reopened_chat = Chat(
                    Roles(reopened_conn),
                    reopened_conversations,
                    RoleMemories(reopened_conn),
                    MultiTurnModel(),
                    reopened_sink,
                    notify,
                    tools=(read_log_tool,),
                    pruning_policy=policy,
                )
                try:
                    # Adds ~100 tokens -> effective context stays in (850, 1200) hysteresis band
                    reopened_chat.start(role.id, text="x" * 400)
                    async with asyncio.timeout(5):
                        await ended.wait()
                finally:
                    await reopened_chat.close()

                turn4_tools = [
                    msg
                    for msg in recorded_requests[5].messages
                    if isinstance(msg, ToolResultMessage)
                ]
                self.assertEqual(len(turn4_tools), 2)
                self.assertIn("历史工具输出已省略", message_text(turn4_tools[0]))
                self.assertEqual(message_text(turn4_tools[1]), payload_b)

                pruned_after_restart = [
                    entry
                    for entry in reopened_conversations.timeline_for_role(role.id)
                    if isinstance(entry, ToolResultPrunedEntry)
                ]
                self.assertEqual(len(pruned_after_restart), 1)

                reopened_history_tools = [
                    entry.message
                    for entry in reopened_chat.history(role.id).entries
                    if isinstance(entry.message, ToolResultMessage)
                ]
                self.assertEqual(message_text(reopened_history_tools[0]), payload_a)
                self.assertEqual(message_text(reopened_history_tools[1]), payload_b)

                turn4_budget = reopened_sink.traces[0].context_budget
                assert turn4_budget is not None
                self.assertTrue(turn4_budget.compaction_applied)
                self.assertEqual(turn4_budget.pruned_tool_result_count, 1)
                self.assertGreater(turn4_budget.pruned_chars, 2000)

    async def test_continue_protects_current_turn_unconsumed_tool_result_from_pruning(
        self,
    ) -> None:
        recorded_requests: list[ModelInput] = []
        large_payload = "C" * 2400

        async def read_log(
            arguments: dict[str, JsonValue], _progress: object, _stop: object
        ) -> ToolResult:
            return ToolResult.from_text(
                large_payload, metadata={"path": "logs/current.log"}
            )

        read_log_tool = Tool(
            definition=ToolDefinition(
                name="read",
                description="读取日志",
                parameters={"type": "object", "properties": {}},
            ),
            execute=read_log,
        )

        class FailAfterToolThenSucceed(StreamingProvider):
            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                recorded_requests.append(request)
                call_idx = len(recorded_requests)
                if call_idx == 1:
                    yield ProviderResponseStartEvent(model="fixture")
                    yield ProviderToolCallEvent(
                        tool_call=ToolCallContent(
                            tool_call_id="tc-curr",
                            name="read",
                            arguments={},
                        )
                    )
                    yield ProviderResponseEndEvent(
                        finish_reason="tool_calls", message=AssistantSnapshot()
                    )
                    return
                if call_idx == 2:
                    raise RuntimeError("transient network drop before consuming tool")
                yield ProviderResponseStartEvent(model="fixture")
                yield ProviderTextDeltaEvent(delta="已读取并继续完成。")
                yield ProviderResponseEndEvent(
                    finish_reason="stop", message=AssistantSnapshot()
                )

        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "chat.sqlite3")) as connection,
        ):
            roles = Roles(connection)
            conversations = Conversations(connection)
            role = roles.create("小岚", "温和")
            sink = RecordingTraceSink()
            ended = asyncio.Event()

            def notify(update: ChatUpdate) -> None:
                if update.outcome is not None:
                    ended.set()

            chat = Chat(
                roles,
                conversations,
                RoleMemories(connection),
                FailAfterToolThenSucceed(),
                sink,
                notify,
                tools=(read_log_tool,),
                pruning_policy=ToolResultPruningPolicy(
                    high_watermark_tokens=200,
                    low_watermark_tokens=50,
                    min_result_chars=500,
                ),
            )
            try:
                chat.start(role.id, text="读当前日志")
                async with asyncio.timeout(5):
                    await ended.wait()

                self.assertEqual(chat.history(role.id).recovery, "continue")
                ended.clear()
                chat.start(role.id, recovery="continue")
                async with asyncio.timeout(5):
                    await ended.wait()
            finally:
                await chat.close()

            self.assertEqual(len(recorded_requests), 3)
            resumed_tools = [
                msg
                for msg in recorded_requests[2].messages
                if isinstance(msg, ToolResultMessage)
            ]
            self.assertEqual(len(resumed_tools), 1)
            self.assertEqual(message_text(resumed_tools[0]), large_payload)
            self.assertFalse(
                any(
                    isinstance(entry, ToolResultPrunedEntry)
                    for entry in conversations.timeline_for_role(role.id)
                )
            )
            resumed_budget = sink.traces[-1].context_budget
            assert resumed_budget is not None
            self.assertFalse(resumed_budget.compaction_applied)
            self.assertEqual(resumed_budget.pruned_tool_result_count, 0)

    async def test_failed_pruning_persistence_warns_without_breaking_reply(
        self,
    ) -> None:
        large_payload = "D" * 2400

        async def read_log(
            arguments: dict[str, JsonValue], _progress: object, _stop: object
        ) -> ToolResult:
            return ToolResult.from_text(
                large_payload, metadata={"path": "logs/warn.log"}
            )

        read_log_tool = Tool(
            definition=ToolDefinition(
                name="read",
                description="读取日志",
                parameters={"type": "object", "properties": {}},
            ),
            execute=read_log,
        )

        for trace_fails in (False, True):
            with (
                self.subTest(trace_fails=trace_fails),
                TemporaryDirectory() as directory,
                closing(connect(Path(directory) / "chat.sqlite3")) as connection,
            ):
                call_count = 0

                class Model(StreamingProvider):
                    async def _stream_provider_events(
                        self, request: ModelInput
                    ) -> AsyncGenerator[ProviderEvent]:
                        nonlocal call_count
                        call_count += 1
                        yield ProviderResponseStartEvent(model="fixture")
                        if call_count == 1:
                            yield ProviderToolCallEvent(
                                tool_call=ToolCallContent(
                                    tool_call_id="tc-warn",
                                    name="read",
                                    arguments={},
                                )
                            )
                            yield ProviderResponseEndEvent(
                                finish_reason="tool_calls", message=AssistantSnapshot()
                            )
                            return
                        yield ProviderTextDeltaEvent(delta=f"ok-{call_count}")
                        yield ProviderResponseEndEvent(
                            finish_reason="stop", message=AssistantSnapshot()
                        )

                roles = Roles(connection)
                conversations = Conversations(connection)
                role = roles.create("小岚", "温和")
                ended = asyncio.Event()
                outcomes: list[ChatOutcome] = []

                def notify(update: ChatUpdate) -> None:
                    if update.outcome is not None:
                        outcomes.append(update.outcome)
                        ended.set()

                sink: RecordingTraceSink | FailingTraceSink = (
                    FailingTraceSink("readonly trace db")
                    if trace_fails
                    else RecordingTraceSink()
                )
                chat = Chat(
                    roles,
                    conversations,
                    RoleMemories(connection),
                    Model(),
                    sink,
                    notify,
                    tools=(read_log_tool,),
                    pruning_policy=ToolResultPruningPolicy(
                        high_watermark_tokens=400,
                        low_watermark_tokens=200,
                        min_result_chars=500,
                    ),
                )
                try:
                    chat.start(role.id, text="第一轮读取")
                    async with asyncio.timeout(5):
                        await ended.wait()

                    connection.executescript("""
                        CREATE TRIGGER reject_pruned BEFORE INSERT ON conversation_entries
                        WHEN NEW.kind = 'tool_result_pruned'
                        BEGIN SELECT RAISE(ABORT, 'synthetic prune failure'); END;
                    """)

                    ended.clear()
                    chat.start(role.id, text="第二轮触发裁剪")
                    async with asyncio.timeout(5):
                        await ended.wait()
                finally:
                    await chat.close()

                turn2_outcome = outcomes[-1]
                self.assertEqual(turn2_outcome.status, "ok")
                self.assertIsNone(turn2_outcome.error)
                assert turn2_outcome.warning is not None
                self.assertIn("上下文裁剪记录保存失败", turn2_outcome.warning)
                if trace_fails:
                    self.assertIn("运行轨迹写入失败", turn2_outcome.warning)
                else:
                    self.assertNotIn("运行轨迹写入失败", turn2_outcome.warning)
                    assert isinstance(sink, RecordingTraceSink)
                    turn2_trace = sink.traces[-1]
                    span_ops = [span.operation for span in turn2_trace.spans]
                    ctx_idx = span_ops.index("context")
                    chat_idx = span_ops.index("chat")
                    failed_prune_spans = [
                        span
                        for span in turn2_trace.spans[ctx_idx + 1 : chat_idx]
                        if span.operation == "persistence"
                    ]
                    self.assertEqual(len(failed_prune_spans), 1)
                    self.assertEqual(failed_prune_spans[0].status, "error")
                    self.assertEqual(failed_prune_spans[0].error_type, "storage_error")

                saved_texts = [
                    message_text(entry.message)
                    for entry in chat.history(role.id).entries
                ]
                self.assertIn("第二轮触发裁剪", saved_texts)
                self.assertEqual(saved_texts[-1], "ok-3")

    async def test_retry_and_continue_after_pruning_do_not_over_prune_from_stale_usage(
        self,
    ) -> None:
        payload_a = "A" * 2400
        payload_b = "B" * 2400

        async def read_log(
            arguments: dict[str, JsonValue], _progress: object, _stop: object
        ) -> ToolResult:
            path_arg = str(arguments["path"])
            text = payload_a if path_arg.endswith("a.log") else payload_b
            return ToolResult.from_text(
                text, metadata={"path": path_arg, "next_offset": len(text) + 1}
            )

        read_tool_stub = Tool(
            definition=ToolDefinition(
                name="read",
                description="读取日志",
                parameters={
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                },
            ),
            execute=read_log,
        )
        policy = ToolResultPruningPolicy(
            high_watermark_tokens=2040,
            low_watermark_tokens=1640,
            min_result_chars=500,
        )

        # (a) Turn 2 prunes t1 and fails with model_error -> chat.retry must not over-prune t2
        with (
            self.subTest(case="retry_after_model_error"),
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "chat.sqlite3")) as connection,
        ):
            recorded_requests: list[ModelInput] = []

            class FailOnTurn2Model(StreamingProvider):
                async def _stream_provider_events(
                    self, request: ModelInput
                ) -> AsyncGenerator[ProviderEvent]:
                    recorded_requests.append(request)
                    idx = len(recorded_requests)
                    if idx == 1:
                        yield ProviderResponseStartEvent(model="fixture")
                        yield ProviderToolCallEvent(
                            tool_call=ToolCallContent(
                                tool_call_id="tc-a",
                                name="read",
                                arguments={"path": "logs/a.log"},
                            )
                        )
                        yield ProviderToolCallEvent(
                            tool_call=ToolCallContent(
                                tool_call_id="tc-b",
                                name="read",
                                arguments={"path": "logs/b.log"},
                            )
                        )
                        yield ProviderResponseEndEvent(
                            finish_reason="tool_calls",
                            message=AssistantSnapshot(
                                usage=Usage(input_tokens=120, output_tokens=20)
                            ),
                        )
                        return
                    if idx == 2:
                        yield ProviderResponseStartEvent(model="fixture")
                        yield ProviderTextDeltaEvent(delta="两份日志都已读完。")
                        yield ProviderResponseEndEvent(
                            finish_reason="stop",
                            message=AssistantSnapshot(
                                usage=Usage(input_tokens=2140, output_tokens=20)
                            ),
                        )
                        return
                    if idx == 3:
                        yield ProviderErrorEvent(message="synthetic provider error")
                        return
                    yield ProviderResponseStartEvent(model="fixture")
                    yield ProviderTextDeltaEvent(delta="重试成功。")
                    yield ProviderResponseEndEvent(
                        finish_reason="stop",
                        message=AssistantSnapshot(
                            usage=Usage(input_tokens=1660, output_tokens=15)
                        ),
                    )

            roles = Roles(connection)
            conversations = Conversations(connection)
            role = roles.create("小岚", "温和")
            sink = RecordingTraceSink()
            ended = asyncio.Event()

            def notify(update: ChatUpdate) -> None:
                if update.outcome is not None:
                    ended.set()

            chat = Chat(
                roles,
                conversations,
                RoleMemories(connection),
                FailOnTurn2Model(),
                sink,
                notify,
                tools=(read_tool_stub,),
                pruning_policy=policy,
            )
            try:
                chat.start(role.id, text="读取两份日志")
                async with asyncio.timeout(5):
                    await ended.wait()

                ended.clear()
                chat.start(role.id, text="请总结")
                async with asyncio.timeout(5):
                    await ended.wait()

                self.assertEqual(chat.history(role.id).recovery, "retry")
                ended.clear()
                chat.start(role.id, recovery="retry")
                async with asyncio.timeout(5):
                    await ended.wait()
            finally:
                await chat.close()

            pruned_entries = [
                entry
                for entry in conversations.timeline_for_role(role.id)
                if isinstance(entry, ToolResultPrunedEntry)
            ]
            self.assertEqual(len(pruned_entries), 1)
            self.assertEqual(len(pruned_entries[0].target_message_ids), 1)

            retry_tools = [
                msg
                for msg in recorded_requests[3].messages
                if isinstance(msg, ToolResultMessage)
            ]
            self.assertEqual(len(retry_tools), 2)
            self.assertIn("历史工具输出已省略", message_text(retry_tools[0]))
            self.assertEqual(message_text(retry_tools[1]), payload_b)
            retry_budget = sink.traces[-1].context_budget
            assert retry_budget is not None
            self.assertEqual(retry_budget.pruned_tool_result_count, 1)

        # (b) Turn 2 prunes t1 and is stopped mid-stream (usage=None) -> chat.continue must not over-prune t2
        with (
            self.subTest(case="continue_after_midstream_stop"),
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "chat.sqlite3")) as connection,
        ):
            recorded_requests_b: list[ModelInput] = []
            turn2_streaming = asyncio.Event()
            hold_turn2 = asyncio.Event()

            class StopOnTurn2Model(StreamingProvider):
                async def _stream_provider_events(
                    self, request: ModelInput
                ) -> AsyncGenerator[ProviderEvent]:
                    recorded_requests_b.append(request)
                    idx = len(recorded_requests_b)
                    yield ProviderResponseStartEvent(model="fixture")
                    if idx == 1:
                        yield ProviderToolCallEvent(
                            tool_call=ToolCallContent(
                                tool_call_id="tc-a",
                                name="read",
                                arguments={"path": "logs/a.log"},
                            )
                        )
                        yield ProviderToolCallEvent(
                            tool_call=ToolCallContent(
                                tool_call_id="tc-b",
                                name="read",
                                arguments={"path": "logs/b.log"},
                            )
                        )
                        yield ProviderResponseEndEvent(
                            finish_reason="tool_calls",
                            message=AssistantSnapshot(
                                usage=Usage(input_tokens=120, output_tokens=20)
                            ),
                        )
                        return
                    if idx == 2:
                        yield ProviderTextDeltaEvent(delta="两份日志都已读完。")
                        yield ProviderResponseEndEvent(
                            finish_reason="stop",
                            message=AssistantSnapshot(
                                usage=Usage(input_tokens=2140, output_tokens=20)
                            ),
                        )
                        return
                    if idx == 3:
                        yield ProviderTextDeltaEvent(delta="部分总结")
                        turn2_streaming.set()
                        await hold_turn2.wait()
                        return
                    yield ProviderTextDeltaEvent(delta="继续完成总结。")
                    yield ProviderResponseEndEvent(
                        finish_reason="stop",
                        message=AssistantSnapshot(
                            usage=Usage(input_tokens=1670, output_tokens=15)
                        ),
                    )

            roles = Roles(connection)
            conversations = Conversations(connection)
            role = roles.create("小岚", "温和")
            sink = RecordingTraceSink()
            ended = asyncio.Event()

            def notify_b(update: ChatUpdate) -> None:
                if update.outcome is not None:
                    ended.set()

            chat = Chat(
                roles,
                conversations,
                RoleMemories(connection),
                StopOnTurn2Model(),
                sink,
                notify_b,
                tools=(read_tool_stub,),
                pruning_policy=policy,
            )
            try:
                chat.start(role.id, text="读取两份日志")
                async with asyncio.timeout(5):
                    await ended.wait()

                ended.clear()
                turn2_run_id = chat.start(role.id, text="请总结")
                async with asyncio.timeout(5):
                    await turn2_streaming.wait()
                chat.stop(turn2_run_id)
                hold_turn2.set()
                async with asyncio.timeout(5):
                    await ended.wait()

                self.assertEqual(chat.history(role.id).recovery, "continue")
                ended.clear()
                chat.start(role.id, recovery="continue")
                async with asyncio.timeout(5):
                    await ended.wait()
            finally:
                await chat.close()

            pruned_entries_b = [
                entry
                for entry in conversations.timeline_for_role(role.id)
                if isinstance(entry, ToolResultPrunedEntry)
            ]
            self.assertEqual(len(pruned_entries_b), 1)
            self.assertEqual(len(pruned_entries_b[0].target_message_ids), 1)

            continue_tools = [
                msg
                for msg in recorded_requests_b[3].messages
                if isinstance(msg, ToolResultMessage)
            ]
            self.assertEqual(len(continue_tools), 2)
            self.assertIn("历史工具输出已省略", message_text(continue_tools[0]))
            self.assertEqual(message_text(continue_tools[1]), payload_b)
            continue_budget = sink.traces[-1].context_budget
            assert continue_budget is not None
            self.assertEqual(continue_budget.pruned_tool_result_count, 1)

    async def test_failed_pruning_persistence_does_not_hijack_model_error_stop_reason(
        self,
    ) -> None:
        large_payload = "E" * 2400

        async def read_log(
            arguments: dict[str, JsonValue], _progress: object, _stop: object
        ) -> ToolResult:
            return ToolResult.from_text(
                large_payload, metadata={"path": "logs/err.log"}
            )

        read_tool_stub = Tool(
            definition=ToolDefinition(
                name="read",
                description="读取日志",
                parameters={"type": "object", "properties": {}},
            ),
            execute=read_log,
        )

        call_count = 0

        class FailTurn2Model(StreamingProvider):
            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                nonlocal call_count
                call_count += 1
                if call_count == 1:
                    yield ProviderResponseStartEvent(model="fixture")
                    yield ProviderToolCallEvent(
                        tool_call=ToolCallContent(
                            tool_call_id="tc-err",
                            name="read",
                            arguments={},
                        )
                    )
                    yield ProviderResponseEndEvent(
                        finish_reason="tool_calls", message=AssistantSnapshot()
                    )
                    return
                if call_count == 2:
                    yield ProviderResponseStartEvent(model="fixture")
                    yield ProviderTextDeltaEvent(delta="首轮完成")
                    yield ProviderResponseEndEvent(
                        finish_reason="stop", message=AssistantSnapshot()
                    )
                    return
                yield ProviderErrorEvent(message="upstream model failure")

        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "chat.sqlite3")) as connection,
        ):
            roles = Roles(connection)
            conversations = Conversations(connection)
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
                conversations,
                RoleMemories(connection),
                FailTurn2Model(),
                sink,
                notify,
                tools=(read_tool_stub,),
                pruning_policy=ToolResultPruningPolicy(
                    high_watermark_tokens=400,
                    low_watermark_tokens=200,
                    min_result_chars=500,
                ),
            )
            try:
                chat.start(role.id, text="第一轮读取")
                async with asyncio.timeout(5):
                    await ended.wait()

                connection.executescript("""
                    CREATE TRIGGER reject_pruned BEFORE INSERT ON conversation_entries
                    WHEN NEW.kind = 'tool_result_pruned'
                    BEGIN SELECT RAISE(ABORT, 'synthetic prune failure'); END;
                """)

                ended.clear()
                chat.start(role.id, text="第二轮触发裁剪并模型失败")
                async with asyncio.timeout(5):
                    await ended.wait()
            finally:
                await chat.close()

            outcome = outcomes[-1]
            self.assertEqual(outcome.status, "error")
            assert outcome.warning is not None
            self.assertIn("上下文裁剪记录保存失败", outcome.warning)

            trace = sink.traces[-1]
            self.assertEqual(trace.status, "error")
            self.assertEqual(trace.stop_reason, "model_error")
            self.assertEqual(trace.spans[0].error_type, "model_error")
            prune_error_spans = [
                span
                for span in trace.spans
                if span.operation == "persistence"
                and span.round_number is None
                and span.status == "error"
            ]
            self.assertEqual(len(prune_error_spans), 1)
            self.assertEqual(prune_error_spans[0].error_type, "storage_error")

    async def test_compaction_persists_replays_after_restart_and_isolates_stale_usage(
        self,
    ) -> None:
        """验证裁剪升级压缩、确定性文件轨迹、重启组合重放与陈旧 usage 锚点隔离。"""
        recorded_requests: list[ModelInput] = []

        async def handle_file(
            arguments: dict[str, JsonValue], _progress: object, _stop: object
        ) -> ToolResult:
            path_arg = str(arguments["path"])
            return ToolResult.from_text(
                f"CONTENT({path_arg}): " + ("F" * 1000),
                metadata={"path": path_arg},
            )

        read_tool = Tool(
            definition=ToolDefinition(
                name="read",
                description="读取文件",
                parameters={
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                },
            ),
            execute=handle_file,
        )
        write_tool = Tool(
            definition=ToolDefinition(
                name="write",
                description="写入文件",
                parameters={
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                },
            ),
            execute=handle_file,
        )

        class CompactionChatModel(StreamingProvider):
            def __init__(self) -> None:
                self._calls = 0

            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                recorded_requests.append(request)
                yield ProviderResponseStartEvent(model="fixture")
                if "长期记忆提取器" in request.instructions:
                    yield ProviderTextDeltaEvent(delta='{"operations": []}')
                    yield ProviderResponseEndEvent(
                        finish_reason="stop",
                        message=AssistantSnapshot(
                            usage=Usage(input_tokens=100, output_tokens=10)
                        ),
                    )
                    return
                if "纪要整理者" in request.instructions:
                    yield ProviderTextDeltaEvent(
                        delta="### 关键事实与用户决策\n- 确定使用端口 9000"
                    )
                    yield ProviderResponseEndEvent(
                        finish_reason="stop",
                        message=AssistantSnapshot(
                            usage=Usage(input_tokens=300, output_tokens=20)
                        ),
                    )
                    return
                self._calls += 1
                idx = self._calls
                if idx == 1:
                    yield ProviderToolCallEvent(
                        tool_call=ToolCallContent(
                            tool_call_id="tc-r",
                            name="read",
                            arguments={"path": "docs/spec.md"},
                        )
                    )
                    yield ProviderResponseEndEvent(
                        finish_reason="tool_calls",
                        message=AssistantSnapshot(
                            usage=Usage(input_tokens=990, output_tokens=10)
                        ),
                    )
                    return
                if idx == 3:
                    yield ProviderToolCallEvent(
                        tool_call=ToolCallContent(
                            tool_call_id="tc-w",
                            name="write",
                            arguments={"path": "src/main.py"},
                        )
                    )
                    yield ProviderResponseEndEvent(
                        finish_reason="tool_calls",
                        message=AssistantSnapshot(
                            usage=Usage(input_tokens=1340, output_tokens=10)
                        ),
                    )
                    return
                # Only turn 4's reply (idx == 6) sets a high usage within the 3x sanity window
                # so turn 5 compacts once; post-compaction replies return small usage.
                reply_usage = (
                    Usage(input_tokens=2_340, output_tokens=15)
                    if idx == 6
                    else Usage(input_tokens=1_140, output_tokens=15)
                )
                yield ProviderTextDeltaEvent(delta=f"回复-{idx}")
                yield ProviderResponseEndEvent(
                    finish_reason="stop",
                    message=AssistantSnapshot(usage=reply_usage),
                )

        pruning_policy = ToolResultPruningPolicy(
            high_watermark_tokens=100_000,
            low_watermark_tokens=50_000,
            min_result_chars=500,
        )
        compaction_policy = CompactionPolicy(
            trigger_tokens=2_040,
            keep_recent_tokens=10,
            min_keep_complete_turns=2,
            min_prefix_tokens=300,
            min_gain_ratio=0.10,
        )

        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "chat.sqlite3"
            sink = RecordingTraceSink()
            ended = asyncio.Event()
            seen_events: list[AgentEvent] = []

            def notify(update: ChatUpdate) -> None:
                if update.event is not None:
                    seen_events.append(update.event)
                if update.outcome is not None:
                    ended.set()

            model = CompactionChatModel()
            with closing(connect(db_path)) as connection:
                conversations = Conversations(connection)
                roles = Roles(connection)
                role = roles.create("小岚", "温和")
                chat = Chat(
                    roles,
                    conversations,
                    RoleMemories(connection),
                    model,
                    sink,
                    notify,
                    tools=(read_tool, write_tool),
                    pruning_policy=pruning_policy,
                    compaction_policy=compaction_policy,
                )
                try:
                    for prompt in (
                        "先读 docs/spec.md " + ("甲" * 180),
                        "再写 src/main.py " + ("乙" * 180),
                        "近况轮1",
                        "近况轮2",
                        "触发摘要压缩",
                    ):
                        ended.clear()
                        chat.start(role.id, text=prompt)
                        async with asyncio.timeout(5):
                            await ended.wait()
                finally:
                    await chat.close()

                comp_entries = [
                    entry
                    for entry in conversations.timeline_for_role(role.id)
                    if isinstance(entry, CompactionEntry)
                ]
                self.assertEqual(len(comp_entries), 1)
                self.assertEqual(comp_entries[0].read_files, ("docs/spec.md",))
                self.assertEqual(comp_entries[0].modified_files, ("src/main.py",))
                self.assertTrue(
                    any(isinstance(e, CompactionStartEvent) for e in seen_events)
                )
                self.assertTrue(
                    any(
                        isinstance(e, CompactionEndEvent) and e.status == "ok"
                        for e in seen_events
                    )
                )
                # UI history preserves all 5 user turns + tool calls/results + replies
                ui_texts = [
                    message_text(entry.message)
                    for entry in chat.history(role.id).entries
                ]
                self.assertTrue(any("先读 docs/spec.md" in t for t in ui_texts))
                self.assertTrue(any("CONTENT(docs/spec.md)" in t for t in ui_texts))

            # Restart: reopen DB and verify replay uses active slice + compaction_summary + no double compaction
            recorded_requests.clear()
            reopened_sink = RecordingTraceSink()
            ended.clear()
            with closing(connect(db_path)) as reopened_conn:
                reopened_chat = Chat(
                    Roles(reopened_conn),
                    Conversations(reopened_conn),
                    RoleMemories(reopened_conn),
                    model,
                    reopened_sink,
                    notify,
                    tools=(read_tool, write_tool),
                    pruning_policy=pruning_policy,
                    compaction_policy=compaction_policy,
                )
                try:
                    reopened_chat.start(role.id, text="重启后的新问题")
                    async with asyncio.timeout(5):
                        await ended.wait()
                finally:
                    await reopened_chat.close()

                # Only 1 model request (no redundant compaction caused by stale 99_000 usage)
                self.assertEqual(len(recorded_requests), 1)
                req = recorded_requests[0]
                self.assertIsNotNone(req.compaction_summary)
                assert req.compaction_summary is not None
                self.assertIn("确定使用端口 9000", req.compaction_summary)
                self.assertNotIn("确定使用端口 9000", req.instructions)
                self.assertEqual(
                    [message_text(m) for m in req.messages if m.role == "user"],
                    ["近况轮1", "近况轮2", "触发摘要压缩", "重启后的新问题"],
                )
                reopened_budget = reopened_sink.traces[0].context_budget
                assert reopened_budget is not None
                self.assertEqual(reopened_budget.compacted_message_count, 8)
                self.assertGreater(reopened_budget.summary_chars, 0)

    async def test_compaction_cancel_and_db_write_failure_and_fallback_warnings(
        self,
    ) -> None:
        """验证压缩中取消可重试、写库失败不阻断回复与主动降级保留告警。"""
        compaction_started = asyncio.Event()
        release_compaction = asyncio.Event()
        mode = "cancel"

        class ControlledCompactionModel(StreamingProvider):
            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                if "纪要整理者" in request.instructions:
                    if mode == "error":
                        yield ProviderErrorEvent(message="summary failed")
                        return
                    yield ProviderResponseStartEvent(model="fixture")
                    yield ProviderTextDeltaEvent(
                        delta="### 关键事实与用户决策\n- 压缩完成"
                    )
                    if mode == "cancel":
                        compaction_started.set()
                        await release_compaction.wait()
                    yield ProviderResponseEndEvent(
                        finish_reason="stop", message=AssistantSnapshot()
                    )
                    return
                yield ProviderResponseStartEvent(model="fixture")
                yield ProviderTextDeltaEvent(delta="主回复成功。")
                yield ProviderResponseEndEvent(
                    finish_reason="stop", message=AssistantSnapshot()
                )

        with (
            TemporaryDirectory() as directory,
            closing(connect(Path(directory) / "chat.sqlite3")) as connection,
        ):
            conversations = Conversations(connection)
            roles = Roles(connection)
            role = roles.create("小岚", "温和")
            conv = conversations.for_role(role.id)
            for idx in range(3):
                conversations.append(
                    conv.id,
                    UserMessage(
                        message_id=f"u-{idx}",
                        content=(TextContent(text=f"历史{idx} " + ("文" * 300)),),
                    ),
                )
                conversations.append(
                    conv.id,
                    AssistantMessage(
                        message_id=f"a-{idx}",
                        content=(TextContent(text=f"回答{idx} " + ("字" * 300)),),
                        finish_reason="stop",
                    ),
                )

            sink = RecordingTraceSink()
            ended = asyncio.Event()
            outcomes: list[ChatOutcome] = []

            def notify(update: ChatUpdate) -> None:
                if update.outcome is not None:
                    outcomes.append(update.outcome)
                    ended.set()

            chat = Chat(
                roles,
                conversations,
                RoleMemories(connection),
                ControlledCompactionModel(),
                sink,
                notify,
                pruning_policy=ToolResultPruningPolicy(
                    high_watermark_tokens=50_000, low_watermark_tokens=20_000
                ),
                compaction_policy=CompactionPolicy(
                    trigger_tokens=500,
                    keep_recent_tokens=10,
                    min_keep_complete_turns=2,
                    min_prefix_tokens=200,
                    min_gain_ratio=0.10,
                ),
            )
            try:
                # 1) Cancel mid-compaction -> zero CompactionEntry persisted, recovery="retry"
                run_id = chat.start(role.id, text="触发压缩并取消")
                async with asyncio.timeout(5):
                    await compaction_started.wait()
                chat.stop(run_id)
                release_compaction.set()
                async with asyncio.timeout(5):
                    await ended.wait()

                cancel_outcome = outcomes[-1]
                self.assertEqual(cancel_outcome.status, "cancelled")
                self.assertEqual(cancel_outcome.recovery, "retry")
                self.assertFalse(
                    any(
                        isinstance(e, CompactionEntry)
                        for e in conversations.timeline_for_role(role.id)
                    )
                )

                # 2) Compaction DB write failure -> warning emitted, reply still succeeds, stop_reason not hijacked
                mode = "ok"
                connection.executescript("""
                    CREATE TRIGGER reject_compaction BEFORE INSERT ON conversation_entries
                    WHEN NEW.kind = 'compaction'
                    BEGIN SELECT RAISE(ABORT, 'synthetic compaction write failure'); END;
                """)
                ended.clear()
                chat.start(role.id, recovery="retry")
                async with asyncio.timeout(5):
                    await ended.wait()

                db_fail_outcome = outcomes[-1]
                self.assertEqual(db_fail_outcome.status, "ok")
                assert db_fail_outcome.warning is not None
                self.assertIn("对话压缩记录保存失败", db_fail_outcome.warning)
                self.assertEqual(sink.traces[-1].stop_reason, "completed")
                self.assertTrue(
                    any(
                        span.operation == "persistence"
                        and span.status == "error"
                        and span.attributes.get("persistence_kind") == "compaction"
                        for span in sink.traces[-1].spans
                    )
                )

                # 3) Active fallback when compaction LLM errors -> non-fatal warning and reply succeeds
                mode = "error"
                ended.clear()
                chat.start(role.id, text="再发一轮触发降级")
                async with asyncio.timeout(5):
                    await ended.wait()

                fallback_outcome = outcomes[-1]
                self.assertEqual(fallback_outcome.status, "ok")
                assert fallback_outcome.warning is not None
                self.assertIn("摘要压缩失败", fallback_outcome.warning)
                last_trace = sink.traces[-1]
                assert last_trace.context_budget is not None
                self.assertGreater(last_trace.context_budget.dropped_message_count, 0)
            finally:
                await chat.close()

    async def test_persona_update_transition_anchor_lifecycle_stability_supersede_and_compaction(
        self,
    ) -> None:
        """验证人设修改过渡锚点触发条件、标签转义、跨轮稳定性、合并/覆盖、retry 与压缩清理。"""
        with TemporaryDirectory() as directory:
            db_path = Path(directory) / "virtualmate.sqlite3"
            connection = connect(db_path)

            roles = Roles(connection)
            conversations = Conversations(connection)
            memories = RoleMemories(connection)
            role = roles.create(
                "林夕",
                "温和书店主理人",
                summary="旧简介",
                relationship="熟识的朋友",
            )

            captured_requests: list[ModelInput] = []
            fail_next = False

            class InspectingModel(StreamingProvider):
                async def _stream_provider_events(
                    self, request: ModelInput
                ) -> AsyncGenerator[ProviderEvent]:
                    captured_requests.append(request)
                    if request.instructions.startswith("你是一位客观"):
                        yield ProviderResponseStartEvent(model="m")
                        yield ProviderTextDeltaEvent(
                            delta=(
                                "### 互动近况与约定\n无\n"
                                "### 关键事实与用户决策\n已讨论日常。\n"
                                "### 工作区与工具状态\n无\n"
                                "### 当前待续事项\n无"
                            )
                        )
                        yield ProviderResponseEndEvent(
                            finish_reason="stop",
                            message=AssistantSnapshot(
                                usage=Usage(input_tokens=40, output_tokens=20)
                            ),
                        )
                        return
                    if fail_next:
                        yield ProviderErrorEvent(error_kind="provider_error")
                        return
                    yield ProviderResponseStartEvent(model="m")
                    yield ProviderTextDeltaEvent(delta="收到，明白。")
                    yield ProviderResponseEndEvent(
                        finish_reason="stop",
                        message=AssistantSnapshot(
                            usage=Usage(input_tokens=100, output_tokens=10)
                        ),
                    )

            ended = asyncio.Event()
            outcomes: list[ChatOutcome] = []

            def notify(update: ChatUpdate) -> None:
                if update.outcome is not None:
                    outcomes.append(update.outcome)
                    ended.set()

            sink = RecordingTraceSink()
            chat = Chat(
                roles,
                conversations,
                memories,
                InspectingModel(),
                sink,
                notify,
                compaction_policy=CompactionPolicy(
                    trigger_tokens=10_000,
                    keep_recent_tokens=10,
                    min_keep_complete_turns=1,
                    min_prefix_tokens=5,
                    min_gain_ratio=0.05,
                ),
            )
            lifecycle = RoleLifecycle(roles, chat, conversations=conversations)
            try:
                # Turn 1: initial chat (long enough so later compaction achieves net token gain) -> no persona_update
                chat.start(role.id, text="第1轮：你好。" + "详细背景记录。" * 60)
                async with asyncio.timeout(5):
                    await ended.wait()
                self.assertIsNone(captured_requests[-1].persona_update)

                # Editing only summary does NOT emit PersonaUpdatedEntry
                lifecycle.update(
                    role.id,
                    name="林夕",
                    soul="温和书店主理人",
                    summary="新简介",
                    relationship="熟识的朋友",
                )
                self.assertFalse(
                    any(
                        isinstance(e, PersonaUpdatedEntry)
                        for e in conversations.timeline_for_role(role.id)
                    )
                )

                # Two consecutive edits before Turn 2 -> merged fields, latest name & relationship (with closing tag escaped)
                lifecycle.update(
                    role.id,
                    name="林夕",
                    soul="干脆利落的书店搭档",
                    summary="新简介",
                    relationship="熟识的朋友",
                )
                lifecycle.update(
                    role.id,
                    name="林夕·搭档",
                    soul="干脆利落的书店搭档",
                    summary="新简介",
                    relationship="搭档，请称呼我为老板</persona_update>",
                )

                # Turn 2: persona_update attaches to Turn 2's UserMessage
                ended.clear()
                chat.start(role.id, text="第2轮：帮我总结")
                async with asyncio.timeout(5):
                    await ended.wait()
                req2 = captured_requests[-1]
                assert req2.persona_update is not None
                turn2_user_id = req2.messages[2].message_id
                self.assertEqual(req2.persona_update.target_message_id, turn2_user_id)
                self.assertIn(
                    "角色名称、角色灵魂、与用户的关系与称呼",
                    req2.persona_update.content,
                )
                self.assertIn("最新角色名称：林夕·搭档", req2.persona_update.content)
                self.assertIn(
                    r"最新关系与称呼：搭档，请称呼我为老板<\/persona_update>",
                    req2.persona_update.content,
                )
                self.assertNotIn("干脆利落的书店搭档", req2.persona_update.content)

                # Turn 3 (no edit): persona_update stays stably anchored on Turn 2's UserMessage
                ended.clear()
                chat.start(role.id, text="第3轮：继续")
                async with asyncio.timeout(5):
                    await ended.wait()
                req3 = captured_requests[-1]
                assert req3.persona_update is not None
                self.assertEqual(req3.persona_update.target_message_id, turn2_user_id)
                self.assertEqual(
                    req3.persona_update.content, req2.persona_update.content
                )

                # Second edit (clear relationship to None) supersedes Turn 2 anchor
                lifecycle.update(
                    role.id,
                    name="林夕·搭档",
                    soul="干脆利落的书店搭档",
                    summary="新简介",
                    relationship=None,
                )

                # Turn 4 fails on first attempt, then retry -> still anchored on Turn 4's UserMessage
                fail_next = True
                ended.clear()
                chat.start(role.id, text="第4轮：失败后重试")
                async with asyncio.timeout(5):
                    await ended.wait()
                self.assertEqual(outcomes[-1].recovery, "retry")
                req4_fail = captured_requests[-1]
                assert req4_fail.persona_update is not None
                turn4_user_id = req4_fail.messages[-1].message_id
                self.assertEqual(
                    req4_fail.persona_update.target_message_id, turn4_user_id
                )
                self.assertIn(
                    "已清除专属关系称呼设定", req4_fail.persona_update.content
                )
                self.assertNotIn("老板", req4_fail.persona_update.content)

                fail_next = False
                ended.clear()
                chat.start(role.id, recovery="retry")
                async with asyncio.timeout(5):
                    await ended.wait()
                req4_retry = captured_requests[-1]
                assert req4_retry.persona_update is not None
                self.assertEqual(
                    req4_retry.persona_update.target_message_id, turn4_user_id
                )

                # Lower compaction trigger so Turn 5 compacts past Turn 4's edit -> persona_update cleared
                chat.compaction_policy = CompactionPolicy(
                    trigger_tokens=1,
                    keep_recent_tokens=1,
                    min_keep_complete_turns=1,
                    min_prefix_tokens=1,
                    min_gain_ratio=0.05,
                )
                ended.clear()
                chat.start(role.id, text="第5轮：触发压缩")
                async with asyncio.timeout(5):
                    await ended.wait()
                req5_final = captured_requests[-1]
                self.assertIsNone(req5_final.persona_update)
                self.assertTrue(
                    any(
                        isinstance(e, CompactionEntry)
                        for e in conversations.timeline_for_role(role.id)
                    )
                )

                # Turn 6 after compaction also has persona_update=None
                chat.compaction_policy = CompactionPolicy(
                    trigger_tokens=10_000,
                    keep_recent_tokens=10,
                    min_keep_complete_turns=1,
                    min_prefix_tokens=5,
                    min_gain_ratio=0.05,
                )
                ended.clear()
                chat.start(role.id, text="第6轮：压缩之后")
                async with asyncio.timeout(5):
                    await ended.wait()
                self.assertIsNone(captured_requests[-1].persona_update)

                # User-visible history still contains only messages
                history = chat.history(role.id)
                self.assertTrue(all(e.type == "message" for e in history.entries))
            finally:
                await chat.close()
                connection.close()
