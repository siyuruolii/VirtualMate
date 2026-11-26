"""从调用方提供的角色设定、历史和记忆组装单次运行上下文，并可选通过订阅者采集轨迹。"""

import asyncio
import json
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
    UserMessage,
    message_text,
)

from .events import AgentEndEvent, AgentEvent, RunStatus
from .instructions import RoleProfile, build_instructions
from .loop import run_agent_loop
from .memory import Memory
from .permission import permits_tool
from .tool import INTERRUPTED, Tool, failed_tool_result
from .trace import (
    ContextPrepared,
    RunTrace,
    RunTrigger,
    TraceCaptureConfig,
    TraceObserver,
    advance_utc_iso,
    build_context_budget,
    utc_now_iso,
)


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
            failed_tool_result(call, INTERRUPTED, error_type="interrupted")
            for call in pending.values()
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
        failed_tool_result(call, INTERRUPTED, error_type="interrupted")
        for call in pending.values()
    )
    return tuple(history)


def _latest_user_text(messages: Sequence[Message]) -> str | None:
    """提取历史末尾最近一条用户消息的纯文本，无用户消息时返回 None。"""
    for message in reversed(messages):
        if isinstance(message, UserMessage):
            return message_text(message)
    return None


async def run_turn(
    role: RoleProfile,
    messages: Sequence[Message],
    *,
    model: Model,
    memories: Sequence[Memory] = (),
    stop: asyncio.Event | None = None,
    run_id: str | None = None,
    tools: tuple[Tool, ...] = (),
    on_context: Callable[[ContextPrepared], None] | None = None,
) -> AsyncGenerator[AgentEvent]:
    """组装模型请求，可选发出只读上下文事实，并透传循环事件。"""
    run_id = run_id or uuid4().hex
    stop = stop if stop is not None else asyncio.Event()
    started_at = utc_now_iso()
    started_perf = perf_counter()
    memories = tuple(memories)
    instructions = build_instructions(role, memories=memories, has_tools=bool(tools))
    history = model_history(messages)
    context = ModelInput(instructions=instructions, messages=history)

    if on_context is not None:
        permitted_definitions = tuple(
            tool.definition
            for tool in tools
            if permits_tool(tool.definition.name, tool)
        )
        tool_definitions_chars = sum(
            len(definition.name)
            + len(definition.description)
            + len(json.dumps(definition.parameters, ensure_ascii=False))
            for definition in permitted_definitions
        )
        budget = build_context_budget(
            instructions_chars=len(instructions),
            memory_count=len(memories),
            memory_chars=sum(len(memory.text) for memory in memories),
            messages=context.messages,
            tool_definition_count=len(permitted_definitions),
            tool_definitions_chars=tool_definitions_chars,
        )
        elapsed_ms = max(0.0, (perf_counter() - started_perf) * 1000.0)
        on_context(
            ContextPrepared(
                run_id=run_id,
                started_at=started_at,
                ended_at=advance_utc_iso(started_at, elapsed_ms),
                elapsed_ms=elapsed_ms,
                message_ids=tuple(message.message_id for message in context.messages),
                memory_ids=tuple(memory.id for memory in memories),
                context_budget=budget,
                instructions=instructions,
                latest_user_text=_latest_user_text(messages),
            )
        )

    async with aclosing(run_agent_loop(context, model, run_id, stop, tools)) as events:
        async for event in events:
            yield event


async def run_observed_turn(
    role: RoleProfile,
    messages: Sequence[Message],
    *,
    model: Model,
    memories: Sequence[Memory] = (),
    stop: asyncio.Event | None = None,
    run_id: str | None = None,
    tools: tuple[Tool, ...] = (),
    role_id: str | None = None,
    conversation_id: str | None = None,
    trigger: RunTrigger = "direct",
    capture: TraceCaptureConfig | None = None,
    on_event: Callable[[AgentEvent], None] | None = None,
) -> RunTrace:
    """装配 TraceObserver 执行单次运行，透传事件回调并返回完整 RunTrace。"""
    resolved_run_id = run_id or uuid4().hex
    observer = TraceObserver(
        resolved_run_id,
        role_id=role_id,
        conversation_id=conversation_id,
        trigger=trigger,
        capture=capture,
    )
    terminal: AgentEndEvent | None = None
    async with aclosing(
        run_turn(
            role,
            messages,
            model=model,
            memories=memories,
            stop=stop,
            run_id=resolved_run_id,
            tools=tools,
            on_context=observer.on_context,
        )
    ) as events:
        async for event in events:
            observer.on_event(event)
            if on_event is not None:
                on_event(event)
            if isinstance(event, AgentEndEvent):
                terminal = event

    status: RunStatus = terminal.status if terminal is not None else "error"
    return observer.finalize(status)
