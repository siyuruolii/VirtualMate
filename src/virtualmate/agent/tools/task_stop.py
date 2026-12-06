"""按当前角色幂等停止运行中的后台任务进程树并回收句柄。"""

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator

from virtualmate.adapters.provider import ToolDefinition
from virtualmate.messages import ToolResult

from ..tasks import BackgroundTaskPort
from ..tool import (
    StopSignal,
    Tool,
    ToolMetadata,
    ToolProgress,
    build_tool_parameters,
)

TASK_STOP_TOOL = "task_stop"


class _TaskStopInput(BaseModel):
    """校验后台任务停止工具的参数，要求非空任务标识。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    task_id: str = Field(
        min_length=1,
        description="要停止的后台任务 ID。",
    )

    @field_validator("task_id")
    @classmethod
    def _validate_non_blank_task_id(cls, value: str) -> str:
        """校验任务标识非空白并去除首尾空白。"""
        stripped = value.strip()
        if not stripped:
            raise ValueError("task_id 不能为空。")
        return stripped


def task_stop_tool(port: BackgroundTaskPort) -> Tool:
    """构造绑定当前角色后台任务端口的 task_stop 幂等停止工具。"""

    async def execute(
        arguments: dict[str, JsonValue], report: ToolProgress, stop: StopSignal | None
    ) -> ToolResult:
        """按角色范围幂等停止指定后台任务，不触发二次审批或收件箱唤醒。"""
        del report, stop
        request = _TaskStopInput.model_validate(arguments)
        result = await port.stop_task(request.task_id)
        if not result.found:
            return ToolResult.from_text(
                result.message or f"未找到属于当前角色的后台任务：{request.task_id}。",
                is_error=True,
                metadata={
                    "content_trust": "trusted",
                    "error_type": "not_found",
                    "task_id": result.task_id,
                },
            )
        return ToolResult.from_text(
            result.message,
            is_error=False,
            metadata={
                "content_trust": "trusted",
                "task_id": result.task_id,
                "stopped": result.stopped,
                "status": result.status,
            },
        )

    return Tool(
        ToolDefinition(
            name=TASK_STOP_TOOL,
            description="幂等停止当前角色正在运行的指定后台任务进程树并回收资源。",
            parameters=build_tool_parameters(_TaskStopInput),
        ),
        execute,
        ToolMetadata(
            domain="core",
            risk_level="L1",
            source="builtin",
            requires_approval_always=False,
            content_trust="trusted",
            mutates_workspace=True,
            always_on=True,
            idempotency="idempotent_write",
        ),
        input_model=_TaskStopInput,
    )
