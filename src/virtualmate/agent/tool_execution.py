"""单次工具调用生命周期：执行 Stage 1 策略校验、Stage 2 顺序异步审批与 Stage 3 脱敏/围栏执行。"""

import asyncio
import math
import re
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass

from pydantic import JsonValue, ValidationError

from virtualmate.messages import (
    ImageAttachment,
    TextContent,
    ToolCallContent,
    ToolResult,
    ToolResultMessage,
)

from ._redaction import scrub_text, scrub_text_blocks, scrub_tool_result
from .permission import (
    Allow,
    ApprovalDetails,
    ApprovalGate,
    ApprovalResolution,
    Deny,
    RequireApproval,
    RunPermissionPolicy,
    RunSecurityState,
    check_url_ssrf_precheck,
    evaluate_decision,
)
from .tool import (
    INTERRUPTED,
    ContentTrust,
    Tool,
    ToolError,
    ToolIdempotency,
    ToolProgress,
    TransientToolError,
    failed_tool_result,
    format_validation_error,
    max_content_trust,
    tool_execution_scope,
    tool_result,
)
from .tools.explore import EXPLORE_TOOL
from .tools.web_search import WEB_SEARCH_TOOL

_CLOSING_UNTRUSTED_TAG_RE = re.compile(
    r"</untrusted_content(?:\s[^>]*)?>", re.IGNORECASE
)
_READ_ONLY_RETRY_DELAYS: tuple[float, ...] = (0.5, 1.0)
_IDEMPOTENT_WRITE_RETRY_DELAYS: tuple[float, ...] = (0.15, 0.3)
_MAX_RETRY_AFTER_SECONDS = 10.0
_UNCERTAIN_SIDE_EFFECT_GUIDANCE = (
    "操作结果不确定，可能已部分或全部生效；请先核实当前状态，确认后再决定是否重试。"
)

type RetrySleep = Callable[[float], Awaitable[None]]


@dataclass(frozen=True)
class ToolApprovalPending:
    """通知编排层工具调用即将挂起等待人工审批。"""

    details: ApprovalDetails


@dataclass(frozen=True)
class ToolApprovalFinished:
    """通知编排层人工审批已收口（批准、拒绝或中断）。"""

    details: ApprovalDetails
    resolution: ApprovalResolution


@dataclass(frozen=True)
class ToolExecutionStarted:
    """通知编排层工具进入执行或结果构造阶段，携带经脱敏的展示意图。"""

    intent: str | None = None


@dataclass(frozen=True)
class ToolProgressSnapshot:
    """通知编排层工具执行过程中经过流式脱敏的最新文本预览。"""

    content: tuple[TextContent, ...]


@dataclass(frozen=True)
class ToolCallOutcome:
    """交付单次工具调用的终态消息、更新后的安全状态、循环熔断标志与瞬态图片载荷。"""

    message: ToolResultMessage
    security: RunSecurityState
    finalize_turn: bool = False
    ephemeral_images: tuple[ImageAttachment, ...] = ()


type ToolExecutionStep = (
    ToolApprovalPending
    | ToolApprovalFinished
    | ToolExecutionStarted
    | ToolProgressSnapshot
    | ToolCallOutcome
)


@dataclass(frozen=True)
class _ExecutionResult:
    """内部承载 Stage 3 终态消息、有效可信度、是否产出内容标记与瞬态图片载荷。"""

    message: ToolResultMessage
    produced_output: bool
    effective_trust: ContentTrust = "trusted"
    ephemeral_images: tuple[ImageAttachment, ...] = ()


def _resolve_effective_content_trust(
    static_trust: ContentTrust,
    metadata: Mapping[str, JsonValue],
) -> ContentTrust:
    """结合工具返回元数据声明的动态可信度与静态保底值，仅允许单调提升。"""
    raw = metadata.get("content_trust")
    if raw == "trusted":
        return max_content_trust(static_trust, "trusted")
    if raw == "workspace":
        return max_content_trust(static_trust, "workspace")
    if raw == "external":
        return max_content_trust(static_trust, "external")
    return static_trust


def _fence_untrusted_result(
    tool_name: str,
    result: ToolResult,
    content_trust: ContentTrust,
) -> ToolResult:
    """附加内容可信度元数据，并为 external 非错误输出包裹 <untrusted_content> 数据围栏。"""
    if content_trust == "trusted":
        return result.model_copy(
            update={"metadata": {**result.metadata, "content_trust": "trusted"}}
        )
    updated_meta: dict[str, JsonValue] = {
        **result.metadata,
        "content_trust": content_trust,
        "untrusted": True,
    }
    if content_trust == "workspace" or result.is_error:
        return result.model_copy(update={"metadata": updated_meta})

    fenced_blocks = tuple(
        block.model_copy(
            update={
                "text": (
                    f'<untrusted_content source="{tool_name}">\n'
                    f"{_CLOSING_UNTRUSTED_TAG_RE.sub(r'<\\/untrusted_content>', block.text)}\n"
                    "</untrusted_content>"
                )
            }
        )
        for block in result.content
    )
    return result.model_copy(
        update={"content": fenced_blocks, "metadata": updated_meta}
    )


def _retry_delays_for(idempotency: ToolIdempotency) -> tuple[float, ...]:
    """根据工具幂等性等级返回 Stage 3 瞬时错误的退避延迟序列。"""
    if idempotency == "read_only":
        return _READ_ONLY_RETRY_DELAYS
    if idempotency == "idempotent_write":
        return _IDEMPOTENT_WRITE_RETRY_DELAYS
    return ()


def _resolve_retry_delay(base_delay: float, retry_after: float | None) -> float:
    """结合基础退避与钳位至 10 秒的 retry_after 计算实际等待秒数。"""
    if retry_after is None or not math.isfinite(retry_after):
        return base_delay
    clamped = min(max(0.0, retry_after), _MAX_RETRY_AFTER_SECONDS)
    return max(base_delay, clamped)


def _can_retry_transient(
    error: TransientToolError,
    idempotency: ToolIdempotency,
    retries_used: int,
    max_retries: int,
    stop: asyncio.Event,
) -> bool:
    """判定瞬时错误在当前幂等性、副作用提交状态与重试额度下是否允许自动重试。"""
    return (
        max_retries > 0
        and (idempotency == "read_only" or error.side_effect_state == "not_committed")
        and retries_used < max_retries
        and not stop.is_set()
    )


def _format_tool_error_message(
    error: ToolError,
    idempotency: ToolIdempotency,
) -> str:
    """脱敏工具异常文案，并在非只读不确定副作用场景附带状态核实提示。"""
    cleaned = scrub_text(str(error)).strip()
    if (
        isinstance(error, TransientToolError)
        and error.side_effect_state == "uncertain"
        and idempotency != "read_only"
    ):
        if "不确定" in cleaned and "核实" in cleaned:
            return cleaned
        return (
            f"{cleaned}（{_UNCERTAIN_SIDE_EFFECT_GUIDANCE}）"
            if cleaned
            else _UNCERTAIN_SIDE_EFFECT_GUIDANCE
        )
    return cleaned


def _with_retry_count(
    message: ToolResultMessage, retries_used: int
) -> ToolResultMessage:
    """在发生过瞬时重试时向工具结果消息元数据记录 retry_count。"""
    if retries_used <= 0:
        return message
    return message.model_copy(
        update={"metadata": {**message.metadata, "retry_count": retries_used}}
    )


async def _sleep_retry_backoff(
    stop: asyncio.Event,
    delay: float,
    retry_sleep: RetrySleep | None = None,
) -> bool:
    """在瞬时错误退避期间可中断地等待；收到停止信号返回 False，否则返回 True。"""
    if stop.is_set():
        return False
    if retry_sleep is not None:

        async def _invoke_sleep() -> None:
            """包装可注入的退避等待对象为协程以便与停止信号竞争。"""
            await retry_sleep(delay)

        sleep_task = asyncio.create_task(_invoke_sleep())
        stop_task = asyncio.create_task(stop.wait())
        try:
            await asyncio.wait(
                (sleep_task, stop_task), return_when=asyncio.FIRST_COMPLETED
            )
            if stop.is_set():
                return False
            await sleep_task
            return not stop.is_set()
        finally:
            for task in (sleep_task, stop_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(sleep_task, stop_task, return_exceptions=True)
    if delay <= 0:
        return True
    try:
        await asyncio.wait_for(stop.wait(), timeout=delay)
        return False
    except TimeoutError:
        return not stop.is_set()


async def _run_tool_body(
    call: ToolCallContent,
    tool: Tool,
    arguments: dict[str, JsonValue],
    stop: asyncio.Event,
    report: ToolProgress,
    *,
    tainted: bool = False,
    local_tainted: bool = False,
    search_result_urls: frozenset[str] = frozenset(),
    retry_sleep: RetrySleep | None = None,
) -> _ExecutionResult:
    """执行工具主体（含幂等门控的瞬时重试）并完成终态脱敏与数据围栏。"""
    idempotency = tool.metadata.idempotency
    delays = _retry_delays_for(idempotency)
    max_retries = len(delays)
    retries_used = 0

    while True:
        try:
            with tool_execution_scope(
                tainted,
                call.tool_call_id,
                local_tainted=local_tainted,
                search_result_urls=search_result_urls,
            ):
                raw_result = await tool.execute(dict(arguments), report, stop)
            break
        except ValidationError as exc:
            return _ExecutionResult(
                _with_retry_count(
                    failed_tool_result(
                        call,
                        format_validation_error(exc, arguments),
                        error_type="invalid_args",
                    ),
                    retries_used,
                ),
                False,
            )
        except ToolError as error:
            raw_message = str(error)
            if stop.is_set() and raw_message == INTERRUPTED:
                return _ExecutionResult(
                    _with_retry_count(
                        failed_tool_result(call, raw_message, error_type="interrupted"),
                        retries_used,
                    ),
                    False,
                )
            if isinstance(error, TransientToolError) and _can_retry_transient(
                error, idempotency, retries_used, max_retries, stop
            ):
                delay = _resolve_retry_delay(delays[retries_used], error.retry_after)
                attempt = retries_used + 1
                report(
                    (
                        TextContent(
                            text=f"工具暂遇瞬时错误，正在重试（第 {attempt}/{max_retries} 次）…"
                        ),
                    )
                )
                continued = await _sleep_retry_backoff(
                    stop, delay, retry_sleep=retry_sleep
                )
                if not continued:
                    return _ExecutionResult(
                        _with_retry_count(
                            failed_tool_result(
                                call, INTERRUPTED, error_type="interrupted"
                            ),
                            retries_used,
                        ),
                        False,
                    )
                retries_used += 1
                continue
            return _ExecutionResult(
                _with_retry_count(
                    failed_tool_result(
                        call,
                        _format_tool_error_message(error, idempotency),
                        error_type="tool_error",
                    ),
                    retries_used,
                ),
                False,
            )
        except Exception:
            return _ExecutionResult(
                _with_retry_count(
                    failed_tool_result(
                        call, "工具执行失败。", error_type="unexpected_error"
                    ),
                    retries_used,
                ),
                False,
            )

    scrubbed = scrub_tool_result(raw_result, record_metadata=True)
    effective_trust = _resolve_effective_content_trust(
        tool.metadata.content_trust, scrubbed.metadata
    )
    final_result = _fence_untrusted_result(call.name, scrubbed, effective_trust)
    produced_output = any(block.text for block in final_result.content)
    return _ExecutionResult(
        _with_retry_count(tool_result(call, final_result), retries_used),
        produced_output,
        effective_trust,
        ephemeral_images=() if final_result.is_error else final_result.ephemeral_images,
    )


async def _stream_coalesced_execution(
    call: ToolCallContent,
    tool: Tool,
    arguments: dict[str, JsonValue],
    stop: asyncio.Event,
    *,
    tainted: bool = False,
    local_tainted: bool = False,
    search_result_urls: frozenset[str] = frozenset(),
    retry_sleep: RetrySleep | None = None,
) -> AsyncGenerator[tuple[TextContent, ...] | _ExecutionResult]:
    """复用 latest 合并通道流式脱敏预览快照，并在终态交付 _ExecutionResult。"""
    changed = asyncio.Event()
    latest: tuple[TextContent, ...] | None = None

    def report(snapshot: tuple[TextContent, ...]) -> None:
        """对工具进度快照执行流式凭据脱敏并暂存最新预览，避免队列堆积。"""
        nonlocal latest
        if not stop.is_set():
            scrubbed_snapshot, _ = scrub_text_blocks(snapshot)
            latest = scrubbed_snapshot
            changed.set()

    async def run() -> _ExecutionResult:
        """执行工具并在终态唤醒正在等待进度的调用方。"""
        try:
            return await _run_tool_body(
                call,
                tool,
                arguments,
                stop,
                report,
                tainted=tainted,
                local_tainted=local_tainted,
                search_result_urls=search_result_urls,
                retry_sleep=retry_sleep,
            )
        finally:
            changed.set()

    execution = asyncio.create_task(run())
    try:
        while True:
            await changed.wait()
            changed.clear()
            if latest is not None and not stop.is_set():
                snapshot, latest = latest, None
                yield snapshot
            if execution.done() and (latest is None or stop.is_set()):
                yield execution.result()
                return
    finally:
        await asyncio.gather(execution, return_exceptions=True)


async def execute_tool(
    call: ToolCallContent,
    tools: Mapping[str, Tool],
    stop: asyncio.Event,
    *,
    policy: RunPermissionPolicy,
    security: RunSecurityState = RunSecurityState(),
    approval_gate: ApprovalGate | None = None,
    retry_sleep: RetrySleep | None = None,
    loaded_tool_names: AbstractSet[str] | None = None,
) -> AsyncGenerator[ToolExecutionStep]:
    """执行完整三段单次工具调用生命周期（策略校验 -> 顺序异步审批 -> 脱敏/围栏执行）。"""
    if stop.is_set():
        yield ToolExecutionStarted(intent=None)
        yield ToolCallOutcome(
            message=failed_tool_result(call, INTERRUPTED, error_type="interrupted"),
            security=security,
        )
        return

    decision, next_security = evaluate_decision(
        call.name,
        call.tool_call_id,
        call.arguments,
        tools,
        policy,
        security,
        loaded_tool_names=loaded_tool_names,
    )
    if isinstance(decision, Deny):
        deny_metadata: dict[str, JsonValue] = {
            "error_type": decision.error_type,
            "veto_code": decision.code,
        }
        if decision.code == "loop_guard":
            deny_metadata["loop_guard_triggered"] = True
        yield ToolExecutionStarted(intent=decision.intent)
        yield ToolCallOutcome(
            message=tool_result(
                call,
                ToolResult.from_text(
                    decision.reason,
                    is_error=True,
                    metadata=deny_metadata,
                ),
            ),
            security=next_security,
            finalize_turn=decision.finalize_turn,
        )
        return

    tool = tools[call.name]
    if tool.check_availability is not None:
        availability_error = tool.check_availability(decision.normalized_args)
        if availability_error is not None:
            yield ToolExecutionStarted(intent=decision.intent)
            yield ToolCallOutcome(
                message=failed_tool_result(
                    call,
                    availability_error,
                    error_type="denied",
                ),
                security=next_security,
            )
            return

    if isinstance(decision, RequireApproval):
        if approval_gate is None:
            yield ToolExecutionStarted(intent=decision.intent)
            yield ToolCallOutcome(
                message=failed_tool_result(
                    call,
                    f"工具 {call.name} 需要人工审批，但当前运行环境未提供审批通道，已按安全默认拒绝。",
                    error_type="denied",
                ),
                security=next_security,
            )
            return
        approval_gate.open_request(decision.details)
        try:
            yield ToolApprovalPending(decision.details)
            resolution = await approval_gate.wait_decision(
                decision.details.approval_id, stop
            )
        finally:
            approval_gate.close_request(decision.details.approval_id)
        effective_resolution = (
            ApprovalResolution(decision="interrupted")
            if stop.is_set() and resolution.decision == "approved"
            else resolution
        )
        yield ToolApprovalFinished(decision.details, effective_resolution)
        if effective_resolution.decision != "approved" or stop.is_set():
            yield ToolExecutionStarted(intent=decision.intent)
            if effective_resolution.decision == "interrupted" or stop.is_set():
                outcome_msg = failed_tool_result(
                    call, INTERRUPTED, error_type="interrupted"
                )
            else:
                reason_suffix = (
                    f"（用户说明：{effective_resolution.reason}）"
                    if effective_resolution.reason
                    else ""
                )
                outcome_msg = tool_result(
                    call,
                    ToolResult.from_text(
                        f"用户已拒绝执行 {call.name}{reason_suffix}。",
                        is_error=True,
                        metadata={
                            "error_type": "denied",
                            "approval_decision": "rejected",
                        },
                    ),
                )
            yield ToolCallOutcome(message=outcome_msg, security=next_security)
            return
        normalized_args = decision.normalized_args
        intent = decision.intent
    else:
        assert isinstance(decision, Allow)
        normalized_args = decision.normalized_args
        intent = decision.intent

    yield ToolExecutionStarted(intent=intent)
    outcome: _ExecutionResult | None = None
    async for item in _stream_coalesced_execution(
        call,
        tool,
        dict(normalized_args),
        stop,
        tainted=next_security.tainted,
        local_tainted=next_security.local_tainted,
        search_result_urls=next_security.search_result_urls,
        retry_sleep=retry_sleep,
    ):
        if isinstance(item, _ExecutionResult):
            outcome = item
        else:
            yield ToolProgressSnapshot(content=item)
    assert outcome is not None
    if outcome.effective_trust != "trusted" and outcome.produced_output:
        raw_sources = outcome.message.metadata.get("taint_sources")
        taint_sources = (
            [src for src in raw_sources if isinstance(src, str) and src]
            if isinstance(raw_sources, list)
            else []
        )
        is_local = (
            outcome.effective_trust == "workspace"
            or outcome.message.metadata.get("local_tainted") is True
        )
        if taint_sources:
            for source in taint_sources:
                next_security = next_security.mark_tainted(source, local=is_local)
        else:
            next_security = next_security.mark_tainted(call.name, local=is_local)
    if not outcome.message.is_error and call.name in (WEB_SEARCH_TOOL, EXPLORE_TOOL):
        raw_urls = outcome.message.metadata.get("result_urls")
        if isinstance(raw_urls, list):
            valid_urls: list[str] = []
            for raw_url in raw_urls:
                if isinstance(raw_url, str):
                    normalized_url, ssrf_error = check_url_ssrf_precheck(raw_url)
                    if ssrf_error is None and normalized_url is not None:
                        valid_urls.append(normalized_url)
            if valid_urls:
                next_security = next_security.add_search_result_urls(valid_urls)
    yield ToolCallOutcome(
        message=outcome.message,
        security=next_security,
        ephemeral_images=outcome.ephemeral_images,
    )
