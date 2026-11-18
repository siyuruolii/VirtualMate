from collections.abc import Callable, Sequence
from time import perf_counter
from uuid import uuid4

from virtualmate.messages import AssistantMessage, Message

from . import loop
from .loop import Model, ModelInput
from .memory import Memory, instructions_with_memories
from .trace import RunTrace, Stage


def run_turn(
    soul: str,
    messages: Sequence[Message],
    *,
    model: Model,
    record_trace: Callable[[RunTrace], None],
    memories: Sequence[Memory] = (),
) -> AssistantMessage:
    run_id = uuid4().hex
    message_ids: tuple[str, ...] = ()
    memory_ids: tuple[str, ...] = ()
    stages: list[Stage] = []
    reply = None
    stage = "context"
    started = perf_counter()
    try:
        memories = tuple(memories)
        context = ModelInput(
            instructions_with_memories(soul, memories), tuple(messages)
        )
        message_ids = tuple(message.message_id for message in context.messages)
        memory_ids = tuple(memory.id for memory in memories)
        stages.append(Stage(stage, "ok", (perf_counter() - started) * 1000))

        stage = "model"
        started = perf_counter()
        reply = loop.run(context, model)
        stages.append(Stage(stage, "ok", (perf_counter() - started) * 1000))
        return reply
    except Exception:
        stages.append(Stage(stage, "error", (perf_counter() - started) * 1000))
        raise
    finally:
        record_trace(
            RunTrace(
                run_id,
                message_ids,
                tuple(stages),
                reply.model if reply else None,
                reply.usage.input_tokens if reply and reply.usage else None,
                reply.usage.output_tokens if reply and reply.usage else None,
                memory_ids,
            )
        )
