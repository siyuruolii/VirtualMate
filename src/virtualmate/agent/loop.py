"""流式消费模型轮次，串行执行工具并发布一次运行终态。"""

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from contextlib import aclosing, nullcontext
from dataclasses import dataclass, replace
from typing import Literal
from uuid import uuid4

from virtualmate.adapters.provider import Model, ModelInput
from virtualmate.messages import (
    AssistantMessage,
    ContextMessage,
    ImageAttachment,
    Message,
    TextContent,
    ToolCallContent,
    ToolResult,
    ToolResultMessage,
    UserMessage,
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
    ModelRetryEvent,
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
    extract_user_urls,
    filter_permitted_tools,
    should_expose_tool_search,
)
from .permission.evaluator import should_trip_consecutive_failures
from .provider_events import (
    AssistantDoneEvent,
    AssistantErrorEvent,
    AssistantMessageEvent,
    AssistantRetryEvent,
    AssistantSnapshot,
    AssistantStartEvent,
    ProviderErrorKind,
)
from .tool import (
    INTERRUPTED,
    Tool,
    ToolError,
    failed_tool_result,
    tool_result,
    with_intent_schema,
)
from .tool_execution import (
    ToolApprovalFinished,
    ToolApprovalPending,
    ToolCallOutcome,
    ToolExecutionStarted,
    ToolProgressSnapshot,
    execute_tool,
)
from .tools._tool_catalog import tool_search_visibility_scope
from .tools.tool_search import TOOL_SEARCH_TOOL, tool_search_tool

MAX_MODEL_REQUESTS = 8
REQUEST_LIMIT = "本次运行已达到 8 次模型请求上限。"
RUN_FAILURE = "本次运行失败，请重新查看聊天记录。"
_LOOP_GUARD_WRAP_UP_TEXT = "工具循环已熔断，请直接根据已有结果生成最终回复。"
_REPEAT_LOOP_GUARD_SKIPPED_TEXT = (
    "工具循环已因连续重复调用被熔断，已跳过后续调用并进入收尾回复。"
)
_FAILURE_LOOP_GUARD_SKIPPED_TEXT = (
    "连续多次工具调用失败，已暂停继续调用工具，请基于现有结果直接向用户说明情况。"
)


def _request_limit_message(limit: int) -> str:
    """生成反映当前模型请求上限的中文错误提示，默认 8 轮沿用既有常量文案。"""
    if limit == MAX_MODEL_REQUESTS:
        return REQUEST_LIMIT
    return f"本次运行已达到 {limit} 次模型请求上限。"


def _loop_guard_tool_result(call: ToolCallContent, text: str) -> ToolResultMessage:
    """构造带 loop_guard 熔断元数据的错误工具结果消息。"""
    return tool_result(
        call,
        ToolResult.from_text(
            text,
            is_error=True,
            metadata={
                "error_type": "denied",
                "veto_code": "loop_guard",
                "loop_guard_triggered": True,
            },
        ),
    )


def _steered_tool_result(call: ToolCallContent) -> ToolResultMessage:
    """构造因用户发送转向消息而跳过后续待执行工具调用的结果消息。"""
    return tool_result(
        call,
        ToolResult.from_text(
            "用户已发送转向消息，已跳过该待执行工具调用。",
            is_error=True,
            metadata={"error_type": "interrupted", "steered": True},
        ),
    )


def _extract_tool_error_type(result: ToolResultMessage) -> str | None:
    """从工具终态消息元数据中提取受控错误分类（含命令取消映射）。"""
    raw_error_type = result.metadata.get("error_type")
    if isinstance(raw_error_type, str):
        return raw_error_type
    if result.is_error and result.metadata.get("termination") == "cancelled":
        return "interrupted"
    return None


@dataclass(frozen=True)
class _ModelRoundResult:
    """单轮模型流结束后向主循环回传的状态、错误摘要、供应商错误分类与状态码。"""

    status: RunStatus
    error: str | None
    error_kind: ProviderErrorKind | None = None
    status_code: int | None = None


def _format_model_error_message(
    error_kind: ProviderErrorKind | None,
    status_code: int | None,
    retry_attempts: int,
) -> str:
    """将受控的供应商错误分类、状态码与重试次数映射为可操作的中文提示，不透传原始异常正文。"""
    if error_kind == "config_error":
        return "尚未配置模型 API 密钥或服务地址，请先检查环境配置后重试。"
    if error_kind == "auth_error":
        if status_code is not None:
            return f"模型服务鉴权失败（HTTP {status_code}），请检查 API 密钥或访问权限后重试。"
        return "模型服务鉴权失败，请检查 API 密钥或访问权限后重试。"
    if error_kind == "content_safety":
        return "请求或生成内容未通过模型服务安全审核，请调整表述后重试。"
    if error_kind == "not_found":
        if status_code is not None:
            return f"请求的模型或服务地址不存在（HTTP {status_code}），请检查模型名称与服务地址配置。"
        return "请求的模型或服务地址不存在，请检查模型名称与服务地址配置。"
    if error_kind == "bad_request":
        if status_code is not None:
            return f"模型请求参数被服务端拒绝（HTTP {status_code}），请检查模型配置或输入后重试。"
        return "模型请求参数被服务端拒绝，请检查模型配置或输入后重试。"
    if error_kind == "context_overflow":
        return "当前上下文已超出模型长度限制，请重试。"
    if error_kind == "rate_limit":
        if retry_attempts > 0:
            return f"模型服务当前请求过于频繁（限流，已重试 {retry_attempts} 次），请稍后再试。"
        return "模型服务当前请求过于频繁（限流），请稍后再试。"
    if error_kind == "server_error":
        details: list[str] = []
        if status_code is not None:
            details.append(f"HTTP {status_code}")
        if retry_attempts > 0:
            details.append(f"已重试 {retry_attempts} 次")
        if details:
            return f"模型服务暂时不可用（{'，'.join(details)}），请稍后重试。"
        return "模型服务暂时不可用，请稍后重试。"
    if error_kind == "timeout":
        if retry_attempts > 0:
            return f"等待模型响应超时（已重试 {retry_attempts} 次），请检查网络或稍后重试。"
        return "等待模型响应超时，请稍后重试。"
    if error_kind == "network_error":
        if retry_attempts > 0:
            return f"连接模型服务失败（已重试 {retry_attempts} 次），请检查网络连接或服务地址后重试。"
        return "连接模型服务失败，请检查网络连接或服务地址后重试。"
    if error_kind == "empty_response":
        return "模型本次未返回任何有效内容，请重试。"
    return "模型回复失败，请检查模型配置或稍后重试。"


def _select_ephemeral_tool_images(
    messages: Sequence[ContextMessage],
    run_ephemeral_images: Mapping[str, tuple[ImageAttachment, ...]],
) -> tuple[tuple[str, tuple[ImageAttachment, ...]], ...]:
    """按消息序列中仍存在的 ToolResultMessage 筛选当前轮次有效的瞬态图片旁路。"""
    if not run_ephemeral_images:
        return ()
    selected: list[tuple[str, tuple[ImageAttachment, ...]]] = []
    for msg in messages:
        if isinstance(msg, ToolResultMessage) and not msg.is_error:
            images = run_ephemeral_images.get(msg.tool_call_id)
            if images:
                selected.append((msg.tool_call_id, images))
    return tuple(selected)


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
    initial_local_tainted: bool = False,
    initial_search_result_urls: frozenset[str] = frozenset(),
    max_model_requests: int | None = None,
    final_round_wrap_up: bool = False,
    prepare_context: Callable[[ModelInput, asyncio.Event], Awaitable[ModelInput]]
    | None = None,
    has_steering: Callable[[], bool] | None = None,
    consume_steering: Callable[[], Sequence[UserMessage]] | None = None,
) -> AsyncGenerator[AgentEvent]:
    """发布完整运行事件，执行轮前/轮间/超限治理、审批映射、运行中转向与安全状态传递。"""
    if max_model_requests is not None and max_model_requests < 1:
        raise ValueError("max_model_requests 必须大于或等于 1。")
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
        has_deferred = should_expose_tool_search(permitted_tools)
        if has_deferred:
            if (
                TOOL_SEARCH_TOOL not in tools
                and "core" in resolved_policy.enabled_domains
            ):
                search_tool = tool_search_tool()
                tools[TOOL_SEARCH_TOOL] = search_tool
                permitted_tools = filter_permitted_tools(
                    (*registered_tools, search_tool), resolved_policy
                )
            visible_tools: list[Tool] = [
                tool for tool in permitted_tools if tool.metadata.always_on
            ]
            if (
                TOOL_SEARCH_TOOL in tools
                and "core" in resolved_policy.enabled_domains
                and not any(
                    tool.definition.name == TOOL_SEARCH_TOOL for tool in visible_tools
                )
            ):
                visible_tools.append(tools[TOOL_SEARCH_TOOL])
        else:
            tools.pop(TOOL_SEARCH_TOOL, None)
            visible_tools = [
                tool
                for tool in permitted_tools
                if tool.definition.name != TOOL_SEARCH_TOOL
            ]
        visible_name_set: set[str] = {tool.definition.name for tool in visible_tools}
        permitted_by_name = {tool.definition.name: tool for tool in permitted_tools}
        request = replace(
            context,
            tools=tuple(with_intent_schema(tool.definition) for tool in visible_tools),
        )
        if stop.is_set():
            yield finish("cancelled")
            return
        if prepare_context is not None:
            try:
                request = await prepare_context(request, stop)
            except ToolError as exc:
                if stop.is_set() or str(exc) == INTERRUPTED:
                    yield finish("cancelled")
                else:
                    yield finish("error", str(exc))
                return
            if stop.is_set():
                yield finish("cancelled")
                return
        effective_initial_tainted = initial_tainted or initial_local_tainted
        security = RunSecurityState(
            tainted=effective_initial_tainted,
            local_tainted=initial_local_tainted,
            taint_sources=("prior_untrusted_output",)
            if effective_initial_tainted
            else (),
            search_result_urls=initial_search_result_urls,
        )
        wrap_up_only = False
        run_ephemeral_images: dict[str, tuple[ImageAttachment, ...]] = dict(
            context.ephemeral_tool_images
        )
        number = 0
        initial_limit = max_model_requests
        round_limit = max_model_requests
        while True:
            number += 1
            if round_limit is not None and number > round_limit:
                break
            if stop.is_set():
                yield finish("cancelled")
                return
            if compactor is not None:
                request, should_compact = compactor.prepare_before_round(
                    request, round_number=number
                )
                run_ephemeral_images = dict(request.ephemeral_tool_images)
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
                    run_ephemeral_images = dict(request.ephemeral_tool_images)

            if (
                final_round_wrap_up
                and round_limit is not None
                and number == round_limit
                and round_limit > 1
                and request.tools
            ):
                request = replace(request, tools=())

            yield TurnStartEvent(run_id=run_id, round_number=number)
            assistant = None
            round_result: _ModelRoundResult | None = None
            async with aclosing(
                _stream_message(
                    model.stream_response(request, stop),
                    run_id,
                    round_number=number,
                )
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
            status_code = round_result.status_code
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
                    status_code=status_code,
                )
                if (
                    status == "error"
                    and error_kind == "context_overflow"
                    and assistant is None
                    and not stop.is_set()
                    and compactor is not None
                    and (round_limit is None or number < round_limit)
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
                    run_ephemeral_images = dict(request.ephemeral_tool_images)
                    continue
                if status == "ok" and compactor is not None:
                    compactor.on_round_succeeded()
                yield finish(status, error)
                return

            assert assistant is not None
            history: list[ContextMessage] = [*request.messages, assistant]
            tool_results: list[ToolResultMessage] = []
            capped = round_limit is not None and number >= round_limit
            finalize_reason: Literal["repeat", "consecutive_failures"] | None = None
            tools_updated = False
            steered = False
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
                    result = _loop_guard_tool_result(call, _LOOP_GUARD_WRAP_UP_TEXT)
                elif capped:
                    assert round_limit is not None
                    result = failed_tool_result(
                        call,
                        _request_limit_message(round_limit),
                        error_type="request_limit",
                    )
                elif finalize_reason == "repeat":
                    result = _loop_guard_tool_result(
                        call, _REPEAT_LOOP_GUARD_SKIPPED_TEXT
                    )
                elif finalize_reason == "consecutive_failures":
                    result = _loop_guard_tool_result(
                        call, _FAILURE_LOOP_GUARD_SKIPPED_TEXT
                    )
                elif steered or (has_steering is not None and has_steering()):
                    steered = True
                    result = _steered_tool_result(call)
                else:
                    outcome: ToolCallOutcome | None = None
                    loaded_names = frozenset(visible_name_set) if has_deferred else None
                    visibility_scope = (
                        tool_search_visibility_scope(
                            catalog=permitted_tools,
                            visible_names=loaded_names or frozenset(),
                        )
                        if has_deferred and call.name == TOOL_SEARCH_TOOL
                        else nullcontext()
                    )
                    with visibility_scope:
                        async with aclosing(
                            execute_tool(
                                call,
                                tools,
                                stop,
                                policy=resolved_policy,
                                security=security,
                                approval_gate=approval_gate,
                                loaded_tool_names=loaded_names,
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
                                            partial_result=AgentToolResult(
                                                content=content
                                            ),
                                        )
                                    case ToolCallOutcome():
                                        outcome = exec_step
                    assert outcome is not None
                    result = outcome.message
                    if (
                        has_deferred
                        and call.name == TOOL_SEARCH_TOOL
                        and not result.is_error
                    ):
                        raw_unlocked = result.metadata.get("unlocked_tools")
                        if isinstance(raw_unlocked, list):
                            for unlocked_name in raw_unlocked:
                                if (
                                    isinstance(unlocked_name, str)
                                    and unlocked_name in permitted_by_name
                                    and unlocked_name not in visible_name_set
                                ):
                                    visible_tools.append(
                                        permitted_by_name[unlocked_name]
                                    )
                                    visible_name_set.add(unlocked_name)
                                    tools_updated = True
                    if outcome.ephemeral_images and not result.is_error:
                        run_ephemeral_images[call.tool_call_id] = (
                            outcome.ephemeral_images
                        )
                    security = outcome.security.record_tool_outcome(
                        is_error=result.is_error,
                        error_type=_extract_tool_error_type(result),
                    )
                    if outcome.finalize_turn:
                        finalize_reason = "repeat"
                    elif (
                        should_trip_consecutive_failures(security) and not stop.is_set()
                    ):
                        finalize_reason = "consecutive_failures"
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
                    assert round_limit is not None
                    status, error = "error", _request_limit_message(round_limit)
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
                status_code=status_code,
            )
            if stop.is_set() and status == "ok":
                status = "cancelled"
            if status != "ok":
                yield finish(status, error)
                return
            if compactor is not None:
                compactor.on_round_succeeded()
            steered_messages = (
                tuple(consume_steering()) if consume_steering is not None else ()
            )
            if steered_messages:
                history.extend(steered_messages)
                messages_added.extend(steered_messages)
                new_urls: set[str] = set()
                for msg in steered_messages:
                    for block in msg.content:
                        if isinstance(block, TextContent):
                            new_urls.update(extract_user_urls(block.text))
                if new_urls and not (new_urls <= resolved_policy.user_provided_urls):
                    resolved_policy = replace(
                        resolved_policy,
                        user_provided_urls=resolved_policy.user_provided_urls
                        | frozenset(new_urls),
                    )
                security = security.reset_loop_guard()
                wrap_up_only = False
                finalize_reason = None
                if (
                    round_limit is not None
                    and initial_limit is not None
                    and (round_limit - number) < 4
                ):
                    round_limit = min(
                        max(round_limit, number + 4),
                        max(initial_limit * 2, 16),
                    )
            selected_images = _select_ephemeral_tool_images(
                history, run_ephemeral_images
            )
            if finalize_reason is not None:
                wrap_up_only = True
                request = replace(
                    request,
                    messages=tuple(history),
                    tools=(),
                    ephemeral_tool_images=selected_images,
                )
            elif tools_updated:
                request = replace(
                    request,
                    messages=tuple(history),
                    tools=tuple(
                        with_intent_schema(tool.definition) for tool in visible_tools
                    ),
                    ephemeral_tool_images=selected_images,
                )
            else:
                request = replace(
                    request,
                    messages=tuple(history),
                    ephemeral_tool_images=selected_images,
                )
    except Exception:
        yield finish("error", RUN_FAILURE)


async def _stream_message(
    source: AsyncGenerator[AssistantMessageEvent],
    run_id: str,
    *,
    round_number: int,
) -> AsyncGenerator[AgentEvent | _ModelRoundResult]:
    """为助手流分配消息标识，转发模型重试事件，并将供应商终态映射为消息和轮内状态。"""
    message_id = uuid4().hex
    model_name = None
    terminal: AssistantSnapshot | None = None
    error_kind: ProviderErrorKind | None = None
    status_code: int | None = None
    retry_attempts = 0
    async with aclosing(source) as stream:
        async for event in stream:
            match event:
                case AssistantStartEvent(partial=message):
                    model_name = message.model
                    yield MessageStartEvent(
                        run_id=run_id, message_id=message_id, message=message
                    )
                case AssistantRetryEvent(
                    attempt=attempt,
                    max_attempts=max_attempts,
                    delay_seconds=delay_seconds,
                    error_kind=retry_error_kind,
                    status_code=retry_status_code,
                ):
                    yield ModelRetryEvent(
                        run_id=run_id,
                        round_number=round_number,
                        attempt=attempt,
                        max_attempts=max_attempts,
                        delay_seconds=delay_seconds,
                        error_kind=retry_error_kind,
                        status_code=retry_status_code,
                    )
                case AssistantDoneEvent(message=message):
                    terminal = message
                    break
                case AssistantErrorEvent(
                    error=message,
                    error_kind=kind,
                    status_code=code,
                    retry_attempts=attempts,
                ):
                    terminal = message
                    error_kind = kind
                    status_code = code
                    retry_attempts = attempts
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
        status_code = None
    elif finish is None or finish == "error":
        status = "error"
        error = _format_model_error_message(error_kind, status_code, retry_attempts)
    else:
        status = "ok"
        error_kind = None
        status_code = None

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
    yield _ModelRoundResult(status, error, error_kind, status_code)
