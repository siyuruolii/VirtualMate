"""运行同步或后台异步非交互宿主命令，返回有界输出或后台任务标识。"""

from collections.abc import Mapping
from pathlib import Path
from time import monotonic
from typing import Annotated

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    FiniteFloat,
    JsonValue,
    ValidationInfo,
    field_validator,
)

from virtualmate.adapters.provider import ToolDefinition
from virtualmate.messages import ToolResult

from ..tasks import BackgroundBashLaunchRequest, BackgroundTaskPort
from ..tool import (
    INTERRUPTED,
    StopSignal,
    Tool,
    ToolError,
    ToolMetadata,
    ToolProgress,
    build_tool_parameters,
    current_tool_call_id,
)
from ._bash_process import _SHELL, CommandTermination, spawn_shell_process

COMMAND_TOOL_NAME = "bash"
MAX_TIMEOUT_SECONDS = 600.0
MAX_BACKGROUND_TIMEOUT_SECONDS = 1800.0


class _CommandInput(BaseModel):
    """校验模型参数结构；cwd 由执行前的权限层解析。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    cwd: str = Field(
        min_length=1,
        description="命令启动目录（工作区相对目录，用 '.' 表示工作区根目录）。",
    )
    command: str = Field(
        min_length=1,
        description=f"单条非交互 {_SHELL} 命令（禁止需要人工交互输入的命令）。",
    )
    background: bool = Field(
        default=False,
        description="是否转入后台异步运行（true 时立即返回 task_id，最长 1800 秒）。",
    )
    timeout: Annotated[
        FiniteFloat | None,
        Field(
            default=None,
            validate_default=True,
            gt=0,
            le=MAX_BACKGROUND_TIMEOUT_SECONDS,
            description="超时秒数（同步须提供且不超过 600 秒；background=true 默认 1800 秒）。",
        ),
    ] = None

    @field_validator("timeout")
    @classmethod
    def _validate_mode_timeout(
        cls, value: FiniteFloat | None, info: ValidationInfo
    ) -> FiniteFloat:
        """校验同步模式必须提供 <= 600 秒的 timeout，后台模式默认 1800 秒。"""
        raw_bg = info.data.get("background")
        if raw_bg is None:
            return MAX_TIMEOUT_SECONDS if value is None else value
        is_background = bool(raw_bg)
        if not is_background:
            if value is None:
                raise ValueError(
                    "同步执行命令必须提供 timeout（0 < timeout <= 600 秒）。"
                )
            if value > MAX_TIMEOUT_SECONDS:
                raise ValueError(
                    "同步执行命令 timeout 不能超过 600 秒；耗时任务请显式设置 background=true。"
                )
            return value
        return MAX_BACKGROUND_TIMEOUT_SECONDS if value is None else value


def bash_tool(
    workspace: Path,
    *,
    background_port: BackgroundTaskPort | None = None,
) -> Tool:
    """声明平台命令语法，并绑定同步或可选后台异步工作区命令的执行入口。"""

    def check_availability(arguments: Mapping[str, JsonValue]) -> str | None:
        """在审批前校验后台异步启动端口与当前角色并发上限。"""
        if arguments.get("background") is not True:
            return None
        if background_port is None:
            return "当前运行环境不支持后台异步命令执行，请改用同步模式（background=false）。"
        return background_port.check_bash_launch_available()

    async def execute(
        arguments: dict[str, JsonValue], report: ToolProgress, stop: StopSignal | None
    ) -> ToolResult:
        """按显式模式同步等待结果，或派生受托管的后台异步命令任务。"""
        request = _CommandInput.model_validate(arguments)
        if not request.command.strip() or "\0" in request.command:
            raise ToolError("工具参数无效。")

        if request.background:
            if stop is not None and stop.is_set():
                raise ToolError(INTERRUPTED)
            if background_port is None:
                raise ToolError(
                    "当前运行环境不支持后台异步命令执行，请改用同步模式（background=false）。"
                )
            availability_error = background_port.check_bash_launch_available()
            if availability_error is not None:
                raise ToolError(availability_error)
            timeout_seconds = float(
                request.timeout
                if request.timeout is not None
                else MAX_BACKGROUND_TIMEOUT_SECONDS
            )
            snapshot = await background_port.launch_bash(
                BackgroundBashLaunchRequest(
                    command=request.command,
                    cwd=request.cwd,
                    timeout_seconds=timeout_seconds,
                    origin_tool_call_id=current_tool_call_id(),
                )
            )
            return ToolResult.from_text(
                (
                    f"后台任务已启动（task_id: {snapshot.task_id}，状态: {snapshot.status}，"
                    f"最长运行 {timeout_seconds:g} 秒）。请先自然回复用户；"
                    "后续可用 task_output 查询进度或用 task_stop 停止，任务结束后系统也会自动唤醒你。"
                ),
                is_error=False,
                metadata={
                    "content_trust": "trusted",
                    "task_id": snapshot.task_id,
                    "background": True,
                    "status": snapshot.status,
                    "timeout_seconds": timeout_seconds,
                },
            )

        assert request.timeout is not None
        sync_timeout = float(request.timeout)
        started = monotonic()
        exit_code: int | None = None
        termination: CommandTermination | str = "process_error"
        cleanup_timed_out = False
        text = ""
        truncated = False
        if stop is not None and stop.is_set():
            termination = "cancelled"
        else:
            try:
                handle = await spawn_shell_process(
                    request.command, request.cwd, report=report, stop=stop
                )
            except OSError:
                termination = "process_error"
            else:
                if handle.aborted_before_start:
                    termination = "cancelled"
                else:
                    try:
                        termination = await handle.wait_exit(
                            timeout=sync_timeout, stop=stop
                        )
                    finally:
                        cleanup_timed_out = await handle.terminate_and_wait(
                            grace_seconds=2.0
                        )
                    if termination == "exited":
                        exit_code = handle.returncode
                text, truncated = handle.output.snapshot()

        status = {
            "exited": f"命令退出码 {exit_code}。",
            "cancelled": INTERRUPTED,
            "timeout": f"命令运行超过 {sync_timeout:g} 秒。",
            "process_error": "无法启动或清理本机命令进程。",
        }[termination]
        if cleanup_timed_out:
            status += "未能在清理期限内确认输出管道已关闭。"
        return ToolResult.from_text(
            "\n".join(part for part in (text, status) if part),
            is_error=termination != "exited" or exit_code != 0 or cleanup_timed_out,
            metadata={
                "exit_code": exit_code,
                "termination": termination,
                "elapsed_ms": round((monotonic() - started) * 1000, 3),
                "truncated": truncated,
                "cleanup_timed_out": cleanup_timed_out,
            },
        )

    return Tool(
        ToolDefinition(
            name=COMMAND_TOOL_NAME,
            description=f"使用 {_SHELL} 语法运行非交互本机命令（需人工审批，输出保留末尾 50 KiB）；支持 background=true 后台运行。",
            parameters=build_tool_parameters(_CommandInput),
        ),
        execute,
        ToolMetadata(
            domain="host_command",
            risk_level="L3",
            source="builtin",
            requires_approval_always=True,
            content_trust="workspace",
            mutates_workspace=True,
            idempotency="non_idempotent",
        ),
        workspace=workspace,
        input_model=_CommandInput,
        check_availability=check_availability,
    )
