import asyncio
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
from virtualmate.agent.provider_events import AssistantSnapshot, TextEndEvent
from virtualmate.application import Chat, ChatUpdate
from virtualmate.conversations import Conversations
from virtualmate.messages import (
    AssistantMessage,
    ToolCallContent,
    ToolResultMessage,
    message_text,
)
from virtualmate.role_memory import RoleMemories
from virtualmate.roles import Roles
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
                terminals: list[AgentEndEvent] = []

                def notify(update: ChatUpdate) -> None:
                    event = update.event
                    if isinstance(event, MessageUpdateEvent) and isinstance(
                        event.assistant_message_event, TextEndEvent
                    ):
                        stops.append(event.run_id)
                        chat.stop(event.run_id)
                    if isinstance(event, AgentEndEvent):
                        terminals.append(event)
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
                    [(item.run_id, item.status) for item in terminals],
                    [(run_id, "error" if reject_save else "ok")],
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
                if isinstance(update.event, AgentEndEvent):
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
            terminal = updates[-1].event
            assert isinstance(terminal, AgentEndEvent)
            self.assertEqual(terminal.status, "error")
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
            terminal_updates: list[AgentEndEvent] = []
            failed_notifications: list[str] = []

            def notify(update: ChatUpdate) -> None:
                if (
                    isinstance(update.event, MessageUpdateEvent)
                    and not failed_notifications
                ):
                    failed_notifications.append(update.event.run_id)
                    raise RuntimeError("notification receiver detached")
                if isinstance(update.event, AgentEndEvent):
                    terminal_updates.append(update.event)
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
