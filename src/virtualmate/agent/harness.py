"""从调用方提供的角色灵魂、历史和记忆组装单次运行上下文，并关联轨迹。"""

import asyncio
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import aclosing
from time import perf_counter
from uuid import uuid4

from virtualmate.adapters.provider import Model, ModelInput
from virtualmate.messages import (
    AssistantMessage,
    Message,
    TextContent,
    ToolCallContent,
    ToolResultMessage,
    Usage,
)

from .events import AgentEndEvent, AgentEvent, AgentStartEvent, MessageEndEvent
from .loop import run_agent_loop
from .memory import Memory, instructions_with_memories
from .tool import INTERRUPTED, Tool, tool_result
from .trace import RunTrace, Stage


def model_history(messages: Sequence[Message]) -> tuple[Message, ...]:
    """标注中断回复，并在模型输入副本中补齐早期历史的悬空工具调用。"""
    history: list[Message] = []
    pending: dict[str, ToolCallContent] = {}
    for message in messages:
        if isinstance(message, ToolResultMessage):
            if pending.pop(message.tool_call_id, None) is not None:
                history.append(message)
            continue
        history.extend(
            tool_result(call, INTERRUPTED, is_error=True) for call in pending.values()
        )
        pending.clear()
        if isinstance(message, AssistantMessage):
            pending.update(
                (block.tool_call_id, block)
                for block in message.content
                if isinstance(block, ToolCallContent)
            )
            if message.finish_reason == "interrupted":
                message = message.model_copy(
                    update={
                        "content": (
                            *message.content,
                            TextContent(text="\n[这条助手回复在此中断。]"),
                        )
                    }
                )
        history.append(message)
    history.extend(
        tool_result(call, INTERRUPTED, is_error=True) for call in pending.values()
    )
    return tuple(history)


async def run_turn(
    soul: str,
    messages: Sequence[Message],
    *,
    model: Model,
    record_trace: Callable[[RunTrace], None],
    memories: Sequence[Memory] = (),
    stop: asyncio.Event | None = None,
    run_id: str | None = None,
    tools: tuple[Tool, ...] = (),
) -> AsyncGenerator[AgentEvent]:
    """发布运行开始事件，组装模型请求，再把模型运行产生的事件交给调用方。"""
    run_id = run_id or uuid4().hex
    stop = stop if stop is not None else asyncio.Event()
    yield AgentStartEvent(run_id=run_id)
    started = perf_counter()
    memories = tuple(memories)
    context = ModelInput(
        instructions=instructions_with_memories(soul=soul, memories=memories),
        messages=model_history(messages),
    )
    context_stage = Stage("context", "ok", (perf_counter() - started) * 1000)

    rounds: list[tuple[Stage, str | None, Usage | None]] = []

    def record_model(stage: Stage, model_name: str | None, usage: Usage | None) -> None:
        """收集每次模型请求的终态、耗时和可用的用量。"""
        rounds.append((stage, model_name, usage))

    messages_added: list[Message] = []
    async with aclosing(
        run_agent_loop(context, model, run_id, stop, tools, record_model)
    ) as events:
        async for event in events:
            if isinstance(event, MessageEndEvent):
                messages_added.append(event.message)
            if isinstance(event, AgentEndEvent):
                event = event.model_copy(update={"messages": messages_added})
                usage = [tokens for _, _, tokens in rounds if tokens is not None]
                record_trace(
                    RunTrace(
                        run_id,
                        tuple(message.message_id for message in context.messages),
                        (context_stage, *(stage for stage, _, _ in rounds)),
                        next((name for _, name, _ in reversed(rounds) if name), None),
                        sum(tokens.input_tokens for tokens in usage) if usage else None,
                        sum(tokens.output_tokens for tokens in usage)
                        if usage
                        else None,
                        tuple(memory.id for memory in memories),
                    )
                )
            yield event
