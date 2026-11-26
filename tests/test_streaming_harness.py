import asyncio
import unittest
from collections.abc import AsyncGenerator

from virtualmate.adapters._provider_events import (
    ProviderErrorEvent,
    ProviderEvent,
    ProviderResponseEndEvent,
    ProviderResponseStartEvent,
    ProviderTextDeltaEvent,
)
from virtualmate.adapters.provider import ModelInput
from virtualmate.adapters.provider_stream import StreamingProvider
from virtualmate.agent import (
    AgentEndEvent,
    AgentEvent,
    MessageEndEvent,
    RoleProfile,
    run_observed_turn,
    run_turn,
)
from virtualmate.agent.provider_events import (
    AssistantDoneEvent,
    AssistantErrorEvent,
    AssistantSnapshot,
    TextDeltaEvent,
)
from virtualmate.messages import AssistantMessage, TextContent, message_text


class StreamingHarnessTest(unittest.IsolatedAsyncioTestCase):
    async def test_provider_distinguishes_user_stop_from_missing_terminal(self) -> None:
        class Model(StreamingProvider):
            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                yield ProviderResponseStartEvent(model="fixture")
                yield ProviderTextDeltaEvent(delta="partial")

        request = ModelInput("soul", ())
        stop = asyncio.Event()
        finished = [event async for event in Model().stream_response(request, stop)]
        self.assertIsInstance(finished[-1], AssistantErrorEvent)
        self.assertEqual(
            finished[-1],
            AssistantErrorEvent(
                reason="error",
                error=AssistantSnapshot(
                    content=(TextContent(text="partial"),),
                    model="fixture",
                    finish_reason="error",
                ),
            ),
        )

        stopped = []
        async for event in Model().stream_response(request, stop):
            stopped.append(event)
            if isinstance(event, TextDeltaEvent):
                stop.set()
        self.assertEqual(
            stopped[-1],
            AssistantDoneEvent(
                reason="interrupted",
                message=AssistantSnapshot(
                    content=(TextContent(text="partial"),),
                    model="fixture",
                    finish_reason="interrupted",
                ),
            ),
        )

    async def test_stop_before_handoff_discards_queued_model_completion(self) -> None:
        stop = asyncio.Event()

        class Model(StreamingProvider):
            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                yield ProviderResponseStartEvent(model="fixture")
                yield ProviderTextDeltaEvent(delta="partial")
                asyncio.get_running_loop().call_soon(stop.set)
                yield ProviderResponseEndEvent(
                    finish_reason="stop", message=AssistantSnapshot()
                )

        async with asyncio.timeout(5):
            events = [
                event
                async for event in run_turn(
                    RoleProfile(name="test", soul="soul"),
                    (),
                    model=Model(),
                    stop=stop,
                )
            ]

        messages = [
            event.message for event in events if isinstance(event, MessageEndEvent)
        ]
        self.assertEqual(len(messages), 1)
        message = messages[0]
        assert isinstance(message, AssistantMessage)
        self.assertEqual(message_text(message), "partial")
        self.assertEqual(message.finish_reason, "interrupted")
        end = events[-1]
        assert isinstance(end, AgentEndEvent)
        self.assertEqual(end.status, "cancelled")

    async def test_stop_during_cleanup_preserves_accepted_model_completion(
        self,
    ) -> None:
        stop = asyncio.Event()
        cleaning = asyncio.Event()
        release = asyncio.Event()

        class Model(StreamingProvider):
            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                try:
                    yield ProviderResponseStartEvent(model="fixture")
                    yield ProviderTextDeltaEvent(delta="完整内容")
                    yield ProviderResponseEndEvent(
                        finish_reason="stop", message=AssistantSnapshot()
                    )
                finally:
                    cleaning.set()
                    await release.wait()

        async def stop_when_cleaning() -> None:
            await cleaning.wait()
            stop.set()
            release.set()

        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            group.create_task(stop_when_cleaning())
            events = [
                event
                async for event in run_turn(
                    RoleProfile(name="test", soul="soul"),
                    (),
                    model=Model(),
                    stop=stop,
                )
            ]
        message = next(
            event.message for event in events if isinstance(event, MessageEndEvent)
        )
        assert isinstance(message, AssistantMessage)
        self.assertEqual(message.finish_reason, "stop")
        end = events[-1]
        assert isinstance(end, AgentEndEvent)
        self.assertEqual(end.status, "ok")

    async def test_stop_interrupts_model_wait_and_discards_late_content(self) -> None:
        waiting = asyncio.Event()
        stop = asyncio.Event()
        closed = asyncio.Event()
        events: list[AgentEvent] = []
        model_tasks: list[asyncio.Task[object] | None] = []

        class Model(StreamingProvider):
            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                try:
                    model_tasks.append(asyncio.current_task())
                    yield ProviderResponseStartEvent(model="fixture")
                    yield ProviderTextDeltaEvent(delta=" partial ")
                    model_tasks.append(asyncio.current_task())
                    waiting.set()
                    try:
                        await asyncio.Future[None]()
                    except asyncio.CancelledError:
                        yield ProviderTextDeltaEvent(delta="late")
                finally:
                    model_tasks.append(asyncio.current_task())
                    closed.set()

        async def cancel_when_waiting() -> None:
            await waiting.wait()
            stop.set()

        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            group.create_task(cancel_when_waiting())
            trace = await run_observed_turn(
                RoleProfile(name="test", soul="soul"),
                (),
                model=Model(),
                stop=stop,
                on_event=events.append,
            )

        self.assertTrue(closed.is_set())
        self.assertEqual(len(set(model_tasks)), 1)
        message = next(
            event.message for event in events if isinstance(event, MessageEndEvent)
        )
        self.assertEqual(message_text(message), " partial ")
        assert isinstance(message, AssistantMessage)
        self.assertEqual(message.finish_reason, "interrupted")
        self.assertEqual(
            {event.message_id for event in events if hasattr(event, "message_id")},
            {message.message_id},
        )
        self.assertEqual(
            [event.type for event in events],
            [
                "agent_start",
                "turn_start",
                "message_start",
                "message_update",
                "message_update",
                "message_update",
                "message_end",
                "turn_end",
                "agent_end",
            ],
        )
        end = events[-1]
        self.assertIsInstance(end, AgentEndEvent)
        assert isinstance(end, AgentEndEvent)
        self.assertEqual(end.status, "cancelled")
        self.assertEqual(trace.status, "cancelled")
        self.assertEqual(trace.stop_reason, "cancelled")
        chat_span = next(s for s in trace.spans if s.operation == "chat")
        self.assertEqual(chat_span.status, "cancelled")
        self.assertEqual(chat_span.finish_reason, "interrupted")
        self.assertIsNotNone(chat_span.ttft_ms)

    async def test_model_error_keeps_content_received_before_failure(self) -> None:
        class Model(StreamingProvider):
            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                yield ProviderResponseStartEvent(model="fixture")
                yield ProviderTextDeltaEvent(delta="可保留")
                yield ProviderErrorEvent()
                yield ProviderTextDeltaEvent(delta="不应出现")

        events: list[AgentEvent] = []
        trace = await run_observed_turn(
            RoleProfile(name="test", soul="soul"),
            (),
            model=Model(),
            on_event=events.append,
        )
        message = next(
            event.message for event in events if isinstance(event, MessageEndEvent)
        )
        self.assertEqual(message_text(message), "可保留")
        assert isinstance(message, AssistantMessage)
        self.assertEqual(message.finish_reason, "error")
        end = events[-1]
        assert isinstance(end, AgentEndEvent)
        self.assertEqual(end.status, "error")
        self.assertEqual(trace.status, "error")
        self.assertEqual(trace.stop_reason, "model_error")
        chat_span = next(s for s in trace.spans if s.operation == "chat")
        self.assertEqual(chat_span.status, "error")
        self.assertEqual(chat_span.error_type, "model_error")

    async def test_adapter_exception_preserves_partial_message(self) -> None:
        class FailingModel(StreamingProvider):
            async def _stream_provider_events(
                self, request: ModelInput
            ) -> AsyncGenerator[ProviderEvent]:
                yield ProviderResponseStartEvent(model="fixture")
                yield ProviderTextDeltaEvent(delta="部分回复")
                raise OSError("simulated transport failure")

        events = [
            event
            async for event in run_turn(
                RoleProfile(name="test", soul="soul"),
                (),
                model=FailingModel(),
            )
        ]
        message = next(
            event.message for event in events if isinstance(event, MessageEndEvent)
        )
        assert isinstance(message, AssistantMessage)
        self.assertEqual(message_text(message), "部分回复")
        self.assertEqual(message.finish_reason, "error")
        end = events[-1]
        assert isinstance(end, AgentEndEvent)
        self.assertEqual(end.status, "error")
