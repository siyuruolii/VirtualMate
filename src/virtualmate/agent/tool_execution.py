"""执行已注册的工具，将权限拒绝、参数错误和停止信号转换为关联结果。"""

import asyncio
from collections.abc import AsyncGenerator, Mapping

from pydantic import ValidationError

from virtualmate.messages import TextContent, ToolCallContent, ToolResultMessage

from .permission import checked_arguments, permits_tool
from .tool import (
    INTERRUPTED,
    Tool,
    ToolError,
    ToolProgress,
    failed_tool_result,
    tool_result,
)


async def _execute_tool(
    call: ToolCallContent,
    tools: Mapping[str, Tool],
    stop: asyncio.Event,
    report: ToolProgress,
) -> ToolResultMessage:
    """检查停止与权限，交给工具执行并生成附带错误分类的关联结果。"""
    if stop.is_set():
        return failed_tool_result(call, INTERRUPTED, error_type="interrupted")
    tool = tools.get(call.name)
    if tool is None or not permits_tool(call.name, tool):
        return failed_tool_result(
            call, "当前运行不允许调用此工具。", error_type="denied"
        )

    try:
        arguments = checked_arguments(call.name, tool, call.arguments)
        result = await tool.execute(arguments, report, stop)
        return tool_result(call, result)
    except ValidationError:
        return failed_tool_result(call, "工具参数无效。", error_type="invalid_args")
    except ToolError as error:
        error_type = (
            "interrupted"
            if stop.is_set() and str(error) == INTERRUPTED
            else "tool_error"
        )
        return failed_tool_result(call, str(error), error_type=error_type)
    except Exception:
        return failed_tool_result(call, "工具执行失败。", error_type="unexpected_error")


async def execute_tool(
    call: ToolCallContent, tools: Mapping[str, Tool], stop: asyncio.Event
) -> AsyncGenerator[tuple[TextContent, ...] | ToolResultMessage]:
    """转发执行中的最新预览，结束时交付一条最终结果并忽略迟到进度。"""
    changed = asyncio.Event()
    latest: tuple[TextContent, ...] | None = None

    def report(snapshot: tuple[TextContent, ...]) -> None:
        """暂存最新快照，避免慢消费端积累预览队列。"""
        nonlocal latest
        if not stop.is_set():
            latest = snapshot
            changed.set()

    async def run() -> ToolResultMessage:
        """执行工具并在终态唤醒正在等待进度的调用方。"""
        try:
            return await _execute_tool(call, tools, stop, report)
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
