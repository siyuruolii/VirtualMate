from collections.abc import Callable, Sequence
from time import perf_counter
from uuid import uuid4

from . import loop
from .loop import Message, Model, ModelInput, ModelReply
from .memory import Memory, instructions_with_memories
from .trace import RunTrace, Stage


def run_turn(
    role_instructions: str,
    messages: Sequence[Message],
    *,
    model: Model,
    record_trace: Callable[[RunTrace], None],
    memories: Sequence[Memory] = (),
) -> ModelReply:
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
            instructions_with_memories(role_instructions, memories), tuple(messages)
        )
        message_ids = tuple(message.id for message in context.messages)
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
                reply.input_tokens if reply else None,
                reply.output_tokens if reply else None,
                memory_ids,
            )
        )
