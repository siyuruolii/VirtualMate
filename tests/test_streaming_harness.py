import asyncio
import unittest
from collections.abc import AsyncGenerator

from virtualmate.agent import (
    MessageEnded,
    ModelCompleted,
    ModelDelta,
    ModelError,
    ModelEvent,
    ModelInput,
    ModelStarted,
    RunEnded,
    RunTrace,
    run_turn,
)
from virtualmate.messages import TextContent, message_text


class StreamingHarnessTest(unittest.IsolatedAsyncioTestCase):
    async def test_stop_during_cleanup_preserves_accepted_model_completion(
        self,
    ) -> None:
        stop = asyncio.Event()
        cleaning = asyncio.Event()
        release = asyncio.Event()

        class Model:
            async def stream(self, request: ModelInput) -> AsyncGenerator[ModelEvent]:
                try:
                    yield ModelStarted(model="fixture")
                    yield ModelDelta(delta=TextContent(text="完整内容"))
                    yield ModelCompleted(finish_reason="stop")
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
                    "soul", (), model=Model(), stop=stop, record_trace=lambda _: None
                )
            ]
        message = next(
            event.message for event in events if isinstance(event, MessageEnded)
        )
        self.assertEqual(message.finish_reason, "stop")
        end = events[-1]
        assert isinstance(end, RunEnded)
        self.assertEqual(end.status, "ok")

    async def test_stop_interrupts_model_wait_and_discards_late_content(self) -> None:
        waiting = asyncio.Event()
        stop = asyncio.Event()
        closed = asyncio.Event()
        traces: list[RunTrace] = []
        model_tasks: list[asyncio.Task[object] | None] = []

        class Model:
            async def stream(self, request: ModelInput) -> AsyncGenerator[ModelEvent]:
                try:
                    model_tasks.append(asyncio.current_task())
                    yield ModelStarted(model="fixture")
                    yield ModelDelta(delta=TextContent(text=" partial "))
                    model_tasks.append(asyncio.current_task())
                    waiting.set()
                    try:
                        await asyncio.Future[None]()
                    except asyncio.CancelledError:
                        yield ModelDelta(delta=TextContent(text="late"))
                finally:
                    model_tasks.append(asyncio.current_task())
                    closed.set()

        async def cancel_when_waiting() -> None:
            await waiting.wait()
            stop.set()

        async with asyncio.timeout(5), asyncio.TaskGroup() as group:
            group.create_task(cancel_when_waiting())
            events = [
                event
                async for event in run_turn(
                    "soul", (), model=Model(), stop=stop, record_trace=traces.append
                )
            ]

        self.assertTrue(closed.is_set())
        self.assertEqual(len(set(model_tasks)), 1)
        message = next(
            event.message for event in events if isinstance(event, MessageEnded)
        )
        self.assertEqual(message_text(message), " partial ")
        self.assertEqual(message.finish_reason, "interrupted")
        self.assertEqual(
            {event.message_id for event in events if hasattr(event, "message_id")},
            {message.message_id},
        )
        self.assertEqual(
            [event.type for event in events],
            [
                "run_started",
                "message_started",
                "message_updated",
                "message_ended",
                "run_ended",
            ],
        )
        end = events[-1]
        self.assertIsInstance(end, RunEnded)
        assert isinstance(end, RunEnded)
        self.assertEqual(end.status, "cancelled")
        self.assertEqual(traces[0].stages[-1].status, "cancelled")

    async def test_model_error_keeps_content_received_before_failure(self) -> None:
        class Model:
            async def stream(self, request: ModelInput) -> AsyncGenerator[ModelEvent]:
                yield ModelStarted(model="fixture")
                yield ModelDelta(delta=TextContent(text="可保留"))
                yield ModelError()
                yield ModelDelta(delta=TextContent(text="不应出现"))

        traces: list[RunTrace] = []
        events = [
            event
            async for event in run_turn(
                "soul", (), model=Model(), record_trace=traces.append
            )
        ]
        message = next(
            event.message for event in events if isinstance(event, MessageEnded)
        )
        self.assertEqual(message_text(message), "可保留")
        self.assertEqual(message.finish_reason, "error")
        end = events[-1]
        assert isinstance(end, RunEnded)
        self.assertEqual(end.status, "error")
        self.assertEqual(traces[0].stages[-1].status, "error")
