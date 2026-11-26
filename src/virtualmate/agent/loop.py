"""流式消费模型轮次，串行执行工具并发布一次运行终态。"""

import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from dataclasses import dataclass, replace
from time import perf_counter
from uuid import uuid4

from virtualmate.adapters.provider import Model, ModelInput
from virtualmate.messages import (
    AssistantMessage,
    Message,
    ToolCallContent,
    Usage,
)

from .events import (
    AgentEndEvent,
    AgentEvent,
    AgentToolResult,
    MessageEndEvent,
    MessageStartEvent,
    MessageUpdateEvent,
    RunStatus,
    ToolExecutionEndEvent,
    ToolExecutionStartEvent,
    ToolExecutionUpdateEvent,
    TurnEndEvent,
    TurnStartEvent,
)
from .permission import permits_tool
from .provider_events import (
    AssistantDoneEvent,
    AssistantErrorEvent,
    AssistantMessageEvent,
    AssistantSnapshot,
    AssistantStartEvent,
)
from .tool import INTERRUPTED, Tool, failed_tool_result
from .tool_execution import execute_tool
from .trace import Stage

MAX_MODEL_REQUESTS = 8
REQUEST_LIMIT = "本次运行已达到 8 次模型请求上限。"


@dataclass(frozen=True)
class _ModelRoundResult:
    status: RunStatus
    error: str | None


async def run_agent_loop(
    context: ModelInput,
    model: Model,
    run_id: str,
    stop: asyncio.Event,
    registered_tools: tuple[Tool, ...],
    record_model: Callable[[Stage, str | None, Usage | None], None],
) -> AsyncGenerator[AgentEvent]:
    """逐轮回送配对的工具结果，执行停止、失败和模型请求上限的约定。"""
    tools = {tool.definition.name: tool for tool in registered_tools}
    request = replace(
        context,
        tools=tuple(
            tool.definition for name, tool in tools.items() if permits_tool(name, tool)
        ),
    )
    for number in range(1, MAX_MODEL_REQUESTS + 1):
        if stop.is_set():
            yield AgentEndEvent(run_id=run_id, status="cancelled")
            return
        yield TurnStartEvent(run_id=run_id, round_number=number)
        assistant = None
        ending = None
        async with aclosing(
            _stream_message(model.stream_response(request, stop), run_id, record_model)
        ) as stream:
            async for event in stream:
                if isinstance(event, _ModelRoundResult):
                    ending = AgentEndEvent(
                        run_id=run_id, status=event.status, error=event.error
                    )
                    continue
                if isinstance(event, MessageEndEvent):
                    assert isinstance(event.message, AssistantMessage)
                    assistant = event.message
                yield event

        assert ending is not None
        calls = (
            [block for block in assistant.content if isinstance(block, ToolCallContent)]
            if assistant is not None
            else []
        )
        if not calls:
            yield TurnEndEvent(
                run_id=run_id,
                round_number=number,
                status=ending.status,
                message=assistant,
            )
            yield ending
            return

        assert assistant is not None
        history: list[Message] = [*request.messages, assistant]
        tool_results = []
        capped = number == MAX_MODEL_REQUESTS
        for call in calls:
            if stop.is_set() or ending.status == "cancelled":
                result = failed_tool_result(call, INTERRUPTED)
            elif ending.status == "error" or assistant.finish_reason != "tool_calls":
                result = failed_tool_result(call, "模型未完成工具调用。")
            elif capped:
                result = failed_tool_result(call, REQUEST_LIMIT)
            else:
                yield ToolExecutionStartEvent(
                    run_id=run_id,
                    tool_call_id=call.tool_call_id,
                    tool_name=call.name,
                    args=call.arguments,
                )
                final_result = None
                async with aclosing(execute_tool(call, tools, stop)) as updates:
                    async for update in updates:
                        if isinstance(update, tuple):
                            yield ToolExecutionUpdateEvent(
                                run_id=run_id,
                                tool_call_id=call.tool_call_id,
                                tool_name=call.name,
                                args=call.arguments,
                                partial_result=AgentToolResult(content=update),
                            )
                        else:
                            final_result = update
                            break
                assert final_result is not None
                result = final_result
                yield ToolExecutionEndEvent(
                    run_id=run_id,
                    tool_call_id=call.tool_call_id,
                    tool_name=call.name,
                    result=AgentToolResult(
                        content=result.content, details=result.metadata
                    ),
                    is_error=result.is_error,
                )
            history.append(result)
            tool_results.append(result)
            yield MessageStartEvent(
                run_id=run_id, message_id=result.message_id, message=result
            )
            yield MessageEndEvent(
                run_id=run_id, message_id=result.message_id, message=result
            )

        if ending.status == "ok":
            if stop.is_set():
                ending = AgentEndEvent(run_id=run_id, status="cancelled")
            elif capped:
                ending = AgentEndEvent(
                    run_id=run_id, status="error", error=REQUEST_LIMIT
                )
            elif assistant.finish_reason != "tool_calls":
                ending = AgentEndEvent(
                    run_id=run_id, status="error", error="模型未完成工具调用。"
                )
        yield TurnEndEvent(
            run_id=run_id,
            round_number=number,
            status=ending.status,
            message=assistant,
            tool_results=tool_results,
        )
        if ending.status != "ok":
            yield ending
            return
        request = replace(request, messages=tuple(history))


async def _stream_message(
    source: AsyncGenerator[AssistantMessageEvent],
    run_id: str,
    record_model: Callable[[Stage, str | None, Usage | None], None],
) -> AsyncGenerator[AgentEvent | _ModelRoundResult]:
    """为助手流分配消息标识，并将供应商终态映射为消息和轮内状态。"""
    started = perf_counter()
    message_id = uuid4().hex
    model_name = None
    terminal: AssistantSnapshot | None = None
    async with aclosing(source) as stream:
        async for event in stream:
            match event:
                case AssistantStartEvent(partial=message):
                    model_name = message.model
                    yield MessageStartEvent(
                        run_id=run_id, message_id=message_id, message=message
                    )
                case (
                    AssistantDoneEvent(message=message)
                    | AssistantErrorEvent(error=message)
                ):
                    terminal = message
                    break
                case _:
                    yield MessageUpdateEvent(
                        run_id=run_id,
                        message_id=message_id,
                        message=event.partial,
                        assistant_message_event=event,
                    )

    status: RunStatus
    error = None
    finish = terminal.finish_reason if terminal is not None else None
    if finish == "interrupted":
        status = "cancelled"
    elif finish is None or finish == "error":
        status = "error"
        error = "模型回复失败，请检查模型配置或稍后重试。"
    else:
        status = "ok"

    usage = terminal.usage if terminal is not None else None
    if terminal is not None:
        model_name = terminal.model or model_name
        if terminal.content:
            reply = AssistantMessage(
                message_id=message_id,
                content=terminal.content,
                model=model_name,
                usage=usage,
                finish_reason=finish or "error",
            )
            yield MessageEndEvent(run_id=run_id, message_id=message_id, message=reply)
    record_model(
        Stage("model", status, (perf_counter() - started) * 1000), model_name, usage
    )
    yield _ModelRoundResult(status, error)
