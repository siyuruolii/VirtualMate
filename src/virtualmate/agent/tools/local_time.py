"""提供查询桌面所在机器本地时间的内置工具。"""

from collections.abc import Callable
from datetime import datetime

from pydantic import BaseModel, ConfigDict, JsonValue

from virtualmate.adapters.provider import ToolDefinition

from ..tool import StopSignal, Tool, ToolProgress

LOCAL_TIME_TOOL = "get_local_time"


class LocalTimeArguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


def local_time_tool(now: Callable[[], datetime] | None = None) -> Tool:
    """注册无参数时间查询，可注入时钟以便复现测试。"""

    async def execute(
        arguments: dict[str, JsonValue],
        _report: ToolProgress,
        _signal: StopSignal | None = None,
    ) -> str:
        """校验空参数对象，返回含 UTC 偏移的 ISO 8601 时间。"""
        LocalTimeArguments.model_validate(arguments)
        current = now() if now is not None else datetime.now().astimezone()
        return current.isoformat(timespec="seconds")

    return Tool(
        ToolDefinition(
            name=LOCAL_TIME_TOOL,
            description="查询用户桌面所在机器的当前本地时间，包含 UTC 偏移。",
            parameters={**LocalTimeArguments.model_json_schema(), "required": []},
        ),
        execute,
    )
