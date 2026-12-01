"""单次工具调用生命周期：执行 Stage 1 策略校验、Stage 2 审批门控（或 fail-closed）与 Stage 3 脱敏/围栏执行。"""

import asyncio
import re
from collections.abc import AsyncGenerator, Mapping
from dataclasses import dataclass
from typing import overload

from pydantic import JsonValue, ValidationError

from virtualmate.messages import (
    TextContent,
    ToolCallContent,
    ToolResult,
    ToolResultMessage,
)

from ._redaction import scrub_text_blocks, scrub_tool_result
from .permission import (
    WORKSPACE_PATH_TOOLS,
    Allow,
    ApprovalDetails,
    ApprovalGate,
    ApprovalResolution,
    Deny,
    RequireApproval,
    RunPermissionPolicy,
    RunSecurityState,
    check_workspace_path,
    checked_arguments,
    evaluate_decision,
    extract_and_strip_intent,
    permits_tool,
)
from .permission.shell_guard import check_shell_command
from .tool import (
    INTERRUPTED,
    ContentTrust,
    Tool,
    ToolError,
    ToolProgress,
    failed_tool_result,
    tool_result,
)

_CLOSING_UNTRUSTED_TAG_RE = re.compile(r"</untrusted_content>", re.IGNORECASE)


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
    """对外部与工作区内容结果附加可信度元数据，并为 external 非错误输出包裹 <untrusted_content> 围栏。"""
    if content_trust == "trusted":
        return result
    updated_meta = {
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
    record_scrub_metadata: bool,
    apply_trust_metadata: bool,
) -> _ExecutionResult:
    """执行工具主体并完成终态脱敏与数据围栏，返回终态消息与输出产生标记。"""
    try:
        raw_result = await tool.execute(arguments, report, stop)
    except ValidationError:
        return _ExecutionResult(
            failed_tool_result(call, "工具参数无效。", error_type="invalid_args"),
            False,
        )
    except ToolError as error:
        error_type = (
            "interrupted"
            if stop.is_set() and str(error) == INTERRUPTED
            else "tool_error"
        )
        return _ExecutionResult(
            failed_tool_result(call, str(error), error_type=error_type), False
        )
    except Exception:
        return _ExecutionResult(
            failed_tool_result(call, "工具执行失败。", error_type="unexpected_error"),
            False,
        )

    scrubbed = scrub_tool_result(raw_result, record_metadata=record_scrub_metadata)
    if apply_trust_metadata:
        final_result = _fence_untrusted_result(
            call.name, scrubbed, tool.metadata.content_trust
        )
    elif tool.metadata.content_trust == "external":
        final_result = _fence_untrusted_result(call.name, scrubbed, "external")
    else:
        final_result = scrubbed
    produced_output = any(block.text for block in final_result.content)
    return _ExecutionResult(tool_result(call, final_result), produced_output)


async def _stream_coalesced_execution(
    call: ToolCallContent,
    tool: Tool,
    arguments: dict[str, JsonValue],
    stop: asyncio.Event,
    *,
    record_scrub_metadata: bool,
    apply_trust_metadata: bool,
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
                record_scrub_metadata=record_scrub_metadata,
                apply_trust_metadata=apply_trust_metadata,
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


async def _execute_tool_steps(
    call: ToolCallContent,
    tools: Mapping[str, Tool],
    stop: asyncio.Event,
    *,
    policy: RunPermissionPolicy,
    security: RunSecurityState,
    approval_gate: ApprovalGate | None,
) -> AsyncGenerator[ToolExecutionStep]:
    """执行完整三段单次工具调用生命周期并产出结构化 ToolExecutionStep。"""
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
        yield ToolExecutionStarted(intent=decision.intent)
        yield ToolCallOutcome(
            message=failed_tool_result(
                call, decision.reason, error_type=decision.error_type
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
        yield ToolApprovalPending(decision.details)
        try:
            resolution = await approval_gate.wait_decision(
                decision.details.approval_id, stop
            )
        finally:
            approval_gate.close_request(decision.details.approval_id)
        yield ToolApprovalFinished(decision.details, resolution)
        if resolution.decision != "approved" or stop.is_set():
            yield ToolExecutionStarted(intent=decision.intent)
            if resolution.decision == "interrupted" or stop.is_set():
                outcome_msg = failed_tool_result(
                    call, INTERRUPTED, error_type="interrupted"
                )
            else:
                reason_suffix = (
                    f"（用户说明：{resolution.reason}）" if resolution.reason else ""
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
        record_scrub_metadata=True,
        apply_trust_metadata=True,
    ):
        if isinstance(item, _ExecutionResult):
            outcome = item
        else:
            yield ToolProgressSnapshot(content=item)
    assert outcome is not None
    if tool.metadata.content_trust != "trusted" and outcome.produced_output:
        next_security = next_security.mark_tainted(call.name)
    yield ToolCallOutcome(message=outcome.message, security=next_security)


async def _execute_tool_legacy(
    call: ToolCallContent,
    tools: Mapping[str, Tool],
    stop: asyncio.Event,
) -> AsyncGenerator[tuple[TextContent, ...] | ToolResultMessage]:
    """Slice 1 过渡兼容路径（policy=None）：执行 Stage 1A/1B 基础护栏与 Stage 3 脱敏/围栏。"""
    if stop.is_set():
        yield failed_tool_result(call, INTERRUPTED, error_type="interrupted")
        return
    tool = tools.get(call.name)
    if tool is None or not permits_tool(call.name, tool):
        yield failed_tool_result(
            call, "当前运行不允许调用此工具。", error_type="denied"
        )
        return

    stripped_args, _, intent_valid = extract_and_strip_intent(call.arguments)
    if not intent_valid:
        yield failed_tool_result(call, "工具参数无效。", error_type="invalid_args")
        return

    if call.name in WORKSPACE_PATH_TOOLS and isinstance(stripped_args.get("path"), str):
        raw_path = stripped_args["path"]
        assert isinstance(raw_path, str)
        norm_path, path_err = check_workspace_path(
            raw_path, allow_dot=call.name in ("find_files", "search_files")
        )
        if path_err is not None or norm_path is None:
            yield failed_tool_result(
                call, path_err or "工作区路径未通过安全检查。", error_type="denied"
            )
            return
        stripped_args["path"] = norm_path

    try:
        checked_args = checked_arguments(call.name, tool, stripped_args)
    except ToolError as error:
        yield failed_tool_result(call, str(error), error_type="tool_error")
        return

    if call.name == "bash" and isinstance(checked_args.get("command"), str):
        raw_cmd = checked_args["command"]
        assert isinstance(raw_cmd, str)
        violation = check_shell_command(raw_cmd, tool.workspace)
        if violation is not None:
            yield failed_tool_result(call, violation.reason, error_type="denied")
            return

    async for item in _stream_coalesced_execution(
        call,
        tool,
        dict(checked_args),
        stop,
        record_scrub_metadata=False,
        apply_trust_metadata=False,
    ):
        if isinstance(item, _ExecutionResult):
            yield item.message
        else:
            yield item


@overload
def execute_tool(
    call: ToolCallContent,
    tools: Mapping[str, Tool],
    stop: asyncio.Event,
    *,
    policy: None = None,
) -> AsyncGenerator[tuple[TextContent, ...] | ToolResultMessage]:
    """过渡兼容模式（policy=None）：产出文本预览元组或终态 ToolResultMessage。"""
    ...


@overload
def execute_tool(
    call: ToolCallContent,
    tools: Mapping[str, Tool],
    stop: asyncio.Event,
    *,
    policy: RunPermissionPolicy,
    security: RunSecurityState = ...,
    approval_gate: ApprovalGate | None = None,
) -> AsyncGenerator[ToolExecutionStep]:
    """策略驱动模式：产出完整三段生命周期 ToolExecutionStep。"""
    ...


def execute_tool(
    call: ToolCallContent,
    tools: Mapping[str, Tool],
    stop: asyncio.Event,
    *,
    policy: RunPermissionPolicy | None = None,
    security: RunSecurityState = RunSecurityState(),
    approval_gate: ApprovalGate | None = None,
) -> (
    AsyncGenerator[tuple[TextContent, ...] | ToolResultMessage]
    | AsyncGenerator[ToolExecutionStep]
):
    """执行工具调用：传入 policy 时产出 ToolExecutionStep，未传时保持 Slice 1 过渡兼容。"""
    if policy is None:
        return _execute_tool_legacy(call, tools, stop)
    return _execute_tool_steps(
        call,
        tools,
        stop,
        policy=policy,
        security=security,
        approval_gate=approval_gate,
    )
