"""提供查询桌面所在机器本地时间的内置工具。"""

from collections.abc import Callable
from datetime import datetime

from pydantic import BaseModel, ConfigDict, JsonValue

from virtualmate.adapters.provider import ToolDefinition
from virtualmate.messages import ToolResult

from ..tool import (
    StopSignal,
    Tool,
    ToolMetadata,
    ToolProgress,
    build_tool_parameters,
)

LOCAL_TIME_TOOL = "get_local_time"


class _LocalTimeInput(BaseModel):
    """校验无参数时间查询的空对象输入。"""

    model_config = ConfigDict(extra="forbid", strict=True)


def local_time_tool(now: Callable[[], datetime] | None = None) -> Tool:
    """注册无参数时间查询，可注入时钟以便复现测试。"""

    async def execute(
        arguments: dict[str, JsonValue],
        _report: ToolProgress,
        _signal: StopSignal | None = None,
    ) -> ToolResult:
        """校验空参数对象，返回含 UTC 偏移的 ISO 8601 时间。"""
        _LocalTimeInput.model_validate(arguments)
        current = now() if now is not None else datetime.now().astimezone()
        value = current.isoformat(timespec="seconds")
        return ToolResult.from_text(value, metadata={"iso_time": value})

    return Tool(
        ToolDefinition(
            name=LOCAL_TIME_TOOL,
            description="获取本机当前本地时间（含 UTC 偏移），涉及今天、星期几或日期换算时调用。",
            parameters=build_tool_parameters(_LocalTimeInput),
        ),
        execute,
        ToolMetadata(
            domain="core",
            risk_level="L0",
            source="builtin",
            requires_approval_always=False,
            content_trust="trusted",
            mutates_workspace=False,
            idempotency="read_only",
        ),
        input_model=_LocalTimeInput,
    )
