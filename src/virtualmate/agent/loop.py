import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from dataclasses import dataclass
from time import perf_counter
from typing import Protocol
from uuid import uuid4

from virtualmate.messages import (
    AssistantMessage,
    Message,
    TextContent,
    ToolCallContent,
    Usage,
)

from .events import (
    AgentEvent,
    CompletionReason,
    MessageEnded,
    MessageStarted,
    MessageUpdated,
    ModelCompleted,
    ModelDelta,
    ModelError,
    ModelEvent,
    ModelStarted,
    RunEnded,
    RunStatus,
)
from .trace import Stage


@dataclass(frozen=True)
class ModelInput:
    instructions: str
    messages: tuple[Message, ...]


class Model(Protocol):
    def stream(self, request: ModelInput) -> AsyncGenerator[ModelEvent]: ...


async def stream_until_stopped(
    context: ModelInput, model: Model, stop: asyncio.Event
) -> AsyncGenerator[ModelEvent]:
    if stop.is_set():
        return

    # Keep the provider context in one task and hand off one event at a time.
    events = asyncio.Queue[ModelEvent | Exception | None]()
    advance = asyncio.Event()

    async def pump() -> None:
        try:
            async with aclosing(model.stream(context)) as stream:
                async for event in stream:
                    if stop.is_set():
                        return
                    events.put_nowait(event)
                    await advance.wait()
                    advance.clear()
        except Exception as error:
            if not stop.is_set():
                events.put_nowait(error)
        finally:
            events.put_nowait(None)

    async def cancel_on_stop(producer: asyncio.Task[None]) -> None:
        await stop.wait()
        producer.cancel()

    producer = asyncio.create_task(pump())
    watcher = asyncio.create_task(cancel_on_stop(producer))
    try:
        while (event := await events.get()) is not None:
            if isinstance(event, Exception):
                raise event
            yield event
            advance.set()
    finally:
        watcher.cancel()
        if not producer.cancelling():
            producer.cancel()
        await asyncio.gather(producer, watcher, return_exceptions=True)


async def run_model(
    context: ModelInput,
    model: Model,
    run_id: str,
    stop: asyncio.Event,
    record_model: Callable[[Stage, str | None, Usage | None], None],
) -> AsyncGenerator[AgentEvent]:
    started = perf_counter()
    message_id = uuid4().hex
    model_name = None
    usage: Usage | None = None
    finish: CompletionReason | None = None
    blocks: list[TextContent | ToolCallContent] = []
    text_parts: list[str] = []
    model_failed = False
    try:
        async with aclosing(stream_until_stopped(context, model, stop)) as stream:
            async for event in stream:
                match event:
                    case ModelStarted(model=name):
                        if model_name is not None:
                            raise ValueError("Duplicate model start")
                        model_name = name
                        yield MessageStarted(run_id=run_id, message_id=message_id)
                    case ModelDelta(delta=delta):
                        if model_name is None:
                            raise ValueError("Model delta before start")
                        if isinstance(delta, TextContent):
                            if not delta.text:
                                continue
                            text_parts.append(delta.text)
                        else:
                            if text_parts:
                                blocks.append(TextContent(text="".join(text_parts)))
                                text_parts.clear()
                            blocks.append(delta)
                        yield MessageUpdated(
                            run_id=run_id, message_id=message_id, delta=delta
                        )
                    case ModelCompleted(finish_reason=reason, usage=tokens):
                        finish, usage = reason, tokens
                        break
                    case ModelError():
                        model_failed = True
                        break
    except Exception:
        model_failed = True

    if text_parts:
        blocks.append(TextContent(text="".join(text_parts)))
    status: RunStatus = "ok"
    error = None
    if finish is not None and blocks:
        status = "ok"
    elif finish is None and not model_failed and stop.is_set():
        status = "cancelled"
    else:
        status = "error"
        error = "模型回复失败，请检查模型配置或稍后重试。"

    model_stage = Stage("model", status, (perf_counter() - started) * 1000)
    if blocks:
        reply = AssistantMessage(
            message_id=message_id,
            content=tuple(blocks),
            model=model_name,
            usage=usage,
            finish_reason="interrupted"
            if status == "cancelled"
            else "error"
            if status == "error"
            else (finish or "stop"),
        )
        yield MessageEnded(run_id=run_id, message_id=message_id, message=reply)
    record_model(model_stage, model_name, usage)
    yield RunEnded(run_id=run_id, status=status, error=error)
