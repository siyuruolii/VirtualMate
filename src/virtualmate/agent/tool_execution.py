"""单次工具调用生命周期：执行 Stage 1 策略校验、Stage 2 顺序异步审批与 Stage 3 脱敏/围栏执行。"""

import asyncio
import re
from collections.abc import AsyncGenerator, Mapping
from dataclasses import dataclass

from pydantic import JsonValue, ValidationError

from virtualmate.messages import (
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
    evaluate_decision,
)
from .tool import (
    INTERRUPTED,
    ContentTrust,
    Tool,
    ToolError,
    ToolProgress,
    failed_tool_result,
    format_validation_error,
    run_tainted_scope,
    tool_result,
)

_CLOSING_UNTRUSTED_TAG_RE = re.compile(
    r"</untrusted_content(?:\s[^>]*)?>", re.IGNORECASE
)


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
    """交付单次工具调用的终态消息、更新后的安全状态及循环熔断标志。"""

    message: ToolResultMessage
    security: RunSecurityState
    finalize_turn: bool = False


type ToolExecutionStep = (
    ToolApprovalPending
    | ToolApprovalFinished
    | ToolExecutionStarted
    | ToolProgressSnapshot
    | ToolCallOutcome
)


@dataclass(frozen=True)
class _ExecutionResult:
    """内部承载 Stage 3 终态消息与是否产出内容的标记。"""

    message: ToolResultMessage
    produced_output: bool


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


async def _run_tool_body(
    call: ToolCallContent,
    tool: Tool,
    arguments: dict[str, JsonValue],
    stop: asyncio.Event,
    report: ToolProgress,
    *,
    tainted: bool = False,
) -> _ExecutionResult:
    """执行工具主体并完成终态脱敏与数据围栏，返回终态消息与输出产生标记。"""
    try:
        with run_tainted_scope(tainted):
            raw_result = await tool.execute(arguments, report, stop)
    except ValidationError as exc:
        return _ExecutionResult(
            failed_tool_result(
                call,
                format_validation_error(exc, arguments),
                error_type="invalid_args",
            ),
            False,
        )
    except ToolError as error:
        raw_message = str(error)
        if stop.is_set() and raw_message == INTERRUPTED:
            return _ExecutionResult(
                failed_tool_result(call, raw_message, error_type="interrupted"),
                False,
            )
        return _ExecutionResult(
            failed_tool_result(call, scrub_text(raw_message), error_type="tool_error"),
            False,
        )
    except Exception:
        return _ExecutionResult(
            failed_tool_result(call, "工具执行失败。", error_type="unexpected_error"),
            False,
        )

    scrubbed = scrub_tool_result(raw_result, record_metadata=True)
    final_result = _fence_untrusted_result(
        call.name, scrubbed, tool.metadata.content_trust
    )
    produced_output = any(block.text for block in final_result.content)
    return _ExecutionResult(tool_result(call, final_result), produced_output)


async def _stream_coalesced_execution(
    call: ToolCallContent,
    tool: Tool,
    arguments: dict[str, JsonValue],
    stop: asyncio.Event,
    *,
    tainted: bool = False,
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
        call.name, call.tool_call_id, call.arguments, tools, policy, security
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

    tool = tools[call.name]
    yield ToolExecutionStarted(intent=intent)
    outcome: _ExecutionResult | None = None
    async for item in _stream_coalesced_execution(
        call,
        tool,
        dict(normalized_args),
        stop,
        tainted=next_security.tainted,
    ):
        if isinstance(item, _ExecutionResult):
            outcome = item
        else:
            yield ToolProgressSnapshot(content=item)
    assert outcome is not None
    if tool.metadata.content_trust != "trusted" and outcome.produced_output:
        next_security = next_security.mark_tainted(call.name)
    yield ToolCallOutcome(message=outcome.message, security=next_security)
