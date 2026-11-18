import asyncio
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import aclosing
from time import perf_counter
from uuid import uuid4

from virtualmate.messages import AssistantMessage, Message, TextContent, Usage

from .events import AgentEvent, RunStarted
from .loop import Model, ModelInput, run_model
from .memory import Memory, instructions_with_memories
from .trace import RunTrace, Stage


def model_history(messages: Sequence[Message]) -> tuple[Message, ...]:
    return tuple(
        message.model_copy(
            update={
                "content": (
                    *message.content,
                    TextContent(text="\n[这条助手回复在此中断。]"),
                )
            }
        )
        if isinstance(message, AssistantMessage)
        and message.finish_reason == "interrupted"
        else message
        for message in messages
    )


async def run_turn(
    soul: str,
    messages: Sequence[Message],
    *,
    model: Model,
    record_trace: Callable[[RunTrace], None],
    memories: Sequence[Memory] = (),
    stop: asyncio.Event | None = None,
    run_id: str | None = None,
) -> AsyncGenerator[AgentEvent]:
    run_id = run_id or uuid4().hex
    stop = stop if stop is not None else asyncio.Event()
    yield RunStarted(run_id=run_id)
    started = perf_counter()
    memories = tuple(memories)
    context = ModelInput(
        instructions_with_memories(soul, memories), model_history(messages)
    )
    context_stage = Stage("context", "ok", (perf_counter() - started) * 1000)

    def record_model(stage: Stage, model_name: str | None, usage: Usage | None) -> None:
        record_trace(
            RunTrace(
                run_id,
                tuple(message.message_id for message in context.messages),
                (context_stage, stage),
                model_name,
                usage.input_tokens if usage else None,
                usage.output_tokens if usage else None,
                tuple(memory.id for memory in memories),
            )
        )

    async with aclosing(
        run_model(context, model, run_id, stop, record_model)
    ) as events:
        async for event in events:
            yield event
