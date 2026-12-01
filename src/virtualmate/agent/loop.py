"""流式消费模型轮次，串行执行工具并发布一次运行终态。"""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import dataclass, replace
from uuid import uuid4

from virtualmate.adapters.provider import Model, ModelInput
from virtualmate.messages import (
    AssistantMessage,
    Message,
    ToolCallContent,
    ToolResult,
    ToolResultMessage,
)

from .compaction import ContextCompactor
from .context import CompactionTrigger
from .events import (
    AgentEndEvent,
    AgentEvent,
    AgentStartEvent,
    AgentToolResult,
    CompactionEndEvent,
    CompactionStartEvent,
    MessageEndEvent,
    MessageStartEvent,
    MessageUpdateEvent,
    RunStatus,
    ToolApprovalRequestedEvent,
    ToolApprovalResolvedEvent,
    ToolExecutionEndEvent,
    ToolExecutionStartEvent,
    ToolExecutionUpdateEvent,
    TurnEndEvent,
    TurnStartEvent,
)
from .permission import (
    ApprovalGate,
    RunPermissionPolicy,
    RunSecurityState,
    default_permission_policy,
    filter_permitted_tools,
)
from .provider_events import (
    AssistantDoneEvent,
    AssistantErrorEvent,
    AssistantMessageEvent,
    AssistantSnapshot,
    AssistantStartEvent,
    ProviderErrorKind,
)
from .tool import INTERRUPTED, Tool, failed_tool_result, tool_result, with_intent_schema
from .tool_execution import (
    ToolApprovalFinished,
    ToolApprovalPending,
    ToolCallOutcome,
    ToolExecutionStarted,
    ToolProgressSnapshot,
    execute_tool,
)

MAX_MODEL_REQUESTS = 8
REQUEST_LIMIT = "本次运行已达到 8 次模型请求上限。"
RUN_FAILURE = "本次运行失败，请重新查看聊天记录。"


@dataclass(frozen=True)
class _ModelRoundResult:
    """单轮模型流结束后向主循环回传的状态、错误摘要与供应商错误分类。"""

    status: RunStatus
    error: str | None
    error_kind: ProviderErrorKind | None = None


async def run_agent_loop(
    context: ModelInput,
    model: Model,
    run_id: str,
    stop: asyncio.Event,
    registered_tools: tuple[Tool, ...],
    *,
    compactor: ContextCompactor | None = None,
    policy: RunPermissionPolicy | None = None,
    approval_gate: ApprovalGate | None = None,
    initial_tainted: bool = False,
) -> AsyncGenerator[AgentEvent]:
    """发布完整运行事件，执行轮前/轮间/超限治理、审批映射与安全状态传递。"""
    messages_added: list[Message] = []

    def finish(status: RunStatus, error: str | None = None) -> AgentEndEvent:
        """使用本次运行累计的新增消息构造运行结束事件。"""
        return AgentEndEvent(
            run_id=run_id,
            messages=list(messages_added),
            status=status,
            error=error,
        )

    yield AgentStartEvent(run_id=run_id)
    try:
        resolved_policy = (
            policy
            if policy is not None
            else default_permission_policy(registered_tools)
        )
        tools = {tool.definition.name: tool for tool in registered_tools}
        permitted_tools = filter_permitted_tools(registered_tools, resolved_policy)
        request = replace(
            context,
            tools=tuple(
                with_intent_schema(tool.definition) for tool in permitted_tools
            ),
        )
        security = (
            RunSecurityState(
                tainted=True,
                taint_sources=("prior_untrusted_output",),
            )
            if initial_tainted
            else RunSecurityState()
        )
        wrap_up_only = False
        for number in range(1, MAX_MODEL_REQUESTS + 1):
            if stop.is_set():
                yield finish("cancelled")
                return
            if compactor is not None:
                request, should_compact = compactor.prepare_before_round(
                    request, round_number=number
                )
                if should_compact:
                    trigger: CompactionTrigger = (
                        "watermark" if number == 1 else "inter_round"
                    )
                    compaction_round = None if number == 1 else number
                    yield CompactionStartEvent(
                        run_id=run_id,
                        trigger=trigger,
                        round_number=compaction_round,
                    )
                    step = await compactor.compact_before_round(
                        request,
                        model=model,
                        stop=stop,
                        round_number=compaction_round,
                    )
                    yield CompactionEndEvent(
                        run_id=run_id,
                        trigger=trigger,
                        round_number=compaction_round,
                        status=step.event_status,
                        warning=step.warning,
                    )
                    if step.event_status == "cancelled" or stop.is_set():
                        yield finish("cancelled")
                        return
                    if step.event_status == "error":
                        yield finish("error", step.error or RUN_FAILURE)
                        return
                    request = step.request

            yield TurnStartEvent(run_id=run_id, round_number=number)
            assistant = None
            round_result: _ModelRoundResult | None = None
            async with aclosing(
                _stream_message(model.stream_response(request, stop), run_id)
            ) as stream:
                async for event in stream:
                    if isinstance(event, _ModelRoundResult):
                        round_result = event
                        continue
                    if isinstance(event, MessageEndEvent):
                        assert isinstance(event.message, AssistantMessage)
                        assistant = event.message
                        messages_added.append(event.message)
                    yield event

            assert round_result is not None
            status = round_result.status
            error = round_result.error
            error_kind = round_result.error_kind
            calls = (
                [
                    block
                    for block in assistant.content
                    if isinstance(block, ToolCallContent)
                ]
                if assistant is not None
                else []
            )
            if not calls:
                yield TurnEndEvent(
                    run_id=run_id,
                    round_number=number,
                    status=status,
                    message=assistant,
                    error_kind=error_kind,
                )
                if (
                    status == "error"
                    and error_kind == "context_overflow"
                    and assistant is None
                    and not stop.is_set()
                    and compactor is not None
                    and number < MAX_MODEL_REQUESTS
                    and compactor.can_recover_overflow(request, round_number=number)
                ):
                    yield CompactionStartEvent(
                        run_id=run_id,
                        trigger="overflow",
                        round_number=number,
                    )
                    step = await compactor.recover_overflow(
                        request,
                        model=model,
                        stop=stop,
                        round_number=number,
                    )
                    yield CompactionEndEvent(
                        run_id=run_id,
                        trigger="overflow",
                        round_number=number,
                        status=step.event_status,
                        warning=step.warning,
                    )
                    if step.event_status == "cancelled" or stop.is_set():
                        yield finish("cancelled")
                        return
                    if step.event_status == "error":
                        yield finish("error", step.error or error)
                        return
                    request = step.request
                    continue
                if status == "ok" and compactor is not None:
                    compactor.on_round_succeeded()
                yield finish(status, error)
                return

            assert assistant is not None
            history: list[Message] = [*request.messages, assistant]
            tool_results: list[ToolResultMessage] = []
            capped = number == MAX_MODEL_REQUESTS
            finalize_turn_triggered = False
            for call in calls:
                if stop.is_set() or status == "cancelled":
                    result = failed_tool_result(
                        call, INTERRUPTED, error_type="interrupted"
                    )
                elif status == "error" or assistant.finish_reason != "tool_calls":
                    result = failed_tool_result(
                        call, "模型未完成工具调用。", error_type="incomplete_call"
                    )
                elif wrap_up_only:
                    result = tool_result(
                        call,
                        ToolResult.from_text(
                            "工具循环已熔断，请直接根据已有结果生成最终回复。",
                            is_error=True,
                            metadata={
                                "error_type": "denied",
                                "veto_code": "loop_guard",
                                "loop_guard_triggered": True,
                            },
                        ),
                    )
                elif capped:
                    result = failed_tool_result(
                        call, REQUEST_LIMIT, error_type="request_limit"
                    )
                elif finalize_turn_triggered:
                    result = tool_result(
                        call,
                        ToolResult.from_text(
                            "工具循环已因连续重复调用被熔断，已跳过后续调用并进入收尾回复。",
                            is_error=True,
                            metadata={
                                "error_type": "denied",
                                "veto_code": "loop_guard",
                                "loop_guard_triggered": True,
                            },
                        ),
                    )
                else:
                    outcome: ToolCallOutcome | None = None
                    async with aclosing(
                        execute_tool(
                            call,
                            tools,
                            stop,
                            policy=resolved_policy,
                            security=security,
                            approval_gate=approval_gate,
                        )
                    ) as steps:
                        async for exec_step in steps:
                            match exec_step:
                                case ToolApprovalPending(details=details):
                                    yield ToolApprovalRequestedEvent(
                                        run_id=run_id,
                                        approval_id=details.approval_id,
                                        tool_call_id=details.tool_call_id,
                                        tool_name=details.tool_name,
                                        domain=details.domain,
                                        risk_level=details.risk_level,
                                        source=details.source,
                                        summary=details.summary,
                                        display=details.display,
                                        tainted=details.tainted,
                                        taint_warning=details.taint_warning,
                                        claimed_intent=details.claimed_intent,
                                    )
                                case ToolApprovalFinished(
                                    details=details, resolution=resolution
                                ):
                                    yield ToolApprovalResolvedEvent(
                                        run_id=run_id,
                                        approval_id=details.approval_id,
                                        tool_call_id=details.tool_call_id,
                                        tool_name=details.tool_name,
                                        decision=resolution.decision,
                                        reason=resolution.reason,
                                    )
                                case ToolExecutionStarted(intent=intent):
                                    yield ToolExecutionStartEvent(
                                        run_id=run_id,
                                        tool_call_id=call.tool_call_id,
                                        tool_name=call.name,
                                        args=call.arguments,
                                        intent=intent,
                                    )
                                case ToolProgressSnapshot(content=content):
                                    yield ToolExecutionUpdateEvent(
                                        run_id=run_id,
                                        tool_call_id=call.tool_call_id,
                                        tool_name=call.name,
                                        args=call.arguments,
                                        partial_result=AgentToolResult(content=content),
                                    )
                                case ToolCallOutcome():
                                    outcome = exec_step
                    assert outcome is not None
                    result = outcome.message
                    security = outcome.security
                    if outcome.finalize_turn:
                        finalize_turn_triggered = True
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
                messages_added.append(result)
                yield MessageStartEvent(
                    run_id=run_id, message_id=result.message_id, message=result
                )
                yield MessageEndEvent(
                    run_id=run_id, message_id=result.message_id, message=result
                )

            if status == "ok":
                if stop.is_set():
                    status = "cancelled"
                elif capped:
                    status, error = "error", REQUEST_LIMIT
                elif wrap_up_only:
                    status, error = "error", "工具循环已熔断，模型未生成最终回复。"
                elif assistant.finish_reason != "tool_calls":
                    status, error = "error", "模型未完成工具调用。"
            yield TurnEndEvent(
                run_id=run_id,
                round_number=number,
                status=status,
                message=assistant,
                tool_results=tool_results,
                error_kind=error_kind,
            )
            if status != "ok":
                yield finish(status, error)
                return
            if compactor is not None:
                compactor.on_round_succeeded()
            if finalize_turn_triggered:
                wrap_up_only = True
                request = replace(request, messages=tuple(history), tools=())
            else:
                request = replace(request, messages=tuple(history))
    except Exception:
        yield finish("error", RUN_FAILURE)


async def _stream_message(
    source: AsyncGenerator[AssistantMessageEvent],
    run_id: str,
) -> AsyncGenerator[AgentEvent | _ModelRoundResult]:
    """为助手流分配消息标识，并将供应商终态映射为消息和轮内状态。"""
    message_id = uuid4().hex
    model_name = None
    terminal: AssistantSnapshot | None = None
    error_kind: ProviderErrorKind | None = None
    async with aclosing(source) as stream:
        async for event in stream:
            match event:
                case AssistantStartEvent(partial=message):
                    model_name = message.model
                    yield MessageStartEvent(
                        run_id=run_id, message_id=message_id, message=message
                    )
                case AssistantDoneEvent(message=message):
                    terminal = message
                    break
                case AssistantErrorEvent(error=message, error_kind=kind):
                    terminal = message
                    error_kind = kind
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
        error_kind = None
    elif finish is None or finish == "error":
        status = "error"
        error = (
            "当前上下文已超出模型长度限制，请重试。"
            if error_kind == "context_overflow"
            else "模型回复失败，请检查模型配置或稍后重试。"
        )
    else:
        status = "ok"
        error_kind = None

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
    yield _ModelRoundResult(status, error, error_kind)
