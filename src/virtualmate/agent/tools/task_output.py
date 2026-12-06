"""按当前角色查询后台任务列表或读取指定任务的实时/落盘有界尾部输出。"""

from typing import Annotated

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

TASK_OUTPUT_TOOL = "task_output"
DEFAULT_TASK_OUTPUT_MAX_CHARS = 12_000


class _TaskOutputInput(BaseModel):
    """校验后台任务查询工具的参数：可选 task_id 与尾部字符上限。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    task_id: str | None = Field(
        default=None,
        description="后台任务 ID；留空时列出当前角色的活动及最近任务。",
    )
    max_chars: Annotated[
        int,
        Field(
            default=DEFAULT_TASK_OUTPUT_MAX_CHARS,
            ge=200,
            le=50_000,
            description="返回输出尾部的最大字符数（200 至 50000，默认 12000）。",
        ),
    ] = DEFAULT_TASK_OUTPUT_MAX_CHARS

    @field_validator("task_id")
    @classmethod
    def _validate_optional_task_id(cls, value: str | None) -> str | None:
        """校验提供 task_id 时不得为空白字符串并去除首尾空白。"""
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("task_id 不能为空白字符串。")
        return stripped


def task_output_tool(port: BackgroundTaskPort) -> Tool:
    """构造绑定当前角色后台任务端口的 task_output 只读工具。"""

    async def execute(
        arguments: dict[str, JsonValue], report: ToolProgress, stop: StopSignal | None
    ) -> ToolResult:
        """无 task_id 时列出任务摘要，有 task_id 时返回状态与动态污点尾部输出。"""
        del report, stop
        request = _TaskOutputInput.model_validate(arguments)
        if request.task_id is None:
            tasks = port.list_tasks()
            if not tasks:
                return ToolResult.from_text(
                    "当前角色暂无后台任务记录。",
                    metadata={"content_trust": "trusted", "task_count": 0},
                )
            lines: list[str] = []
            for item in tasks:
                parts = [
                    f"- {item.task_id} [{item.kind}] {item.status}：{item.summary}"
                ]
                if item.elapsed_seconds is not None:
                    parts.append(f"耗时 {item.elapsed_seconds:.1f}s")
                if item.exit_code is not None:
                    parts.append(f"退出码 {item.exit_code}")
                lines.append("，".join(parts))
            return ToolResult.from_text(
                "\n".join(lines),
                metadata={"content_trust": "trusted", "task_count": len(tasks)},
            )

        snapshot = port.get_task_output(request.task_id, max_chars=request.max_chars)
        if snapshot is None:
            return ToolResult.from_text(
                f"未找到属于当前角色的后台任务：{request.task_id}。",
                is_error=True,
                metadata={
                    "content_trust": "trusted",
                    "error_type": "not_found",
                    "task_id": request.task_id,
                },
            )

        header_parts = [
            f"任务 {snapshot.task_id}（{snapshot.kind}）状态：{snapshot.status}"
        ]
        if snapshot.exit_code is not None:
            header_parts.append(f"退出码：{snapshot.exit_code}")
        if snapshot.elapsed_seconds is not None:
            header_parts.append(f"耗时：{snapshot.elapsed_seconds:.1f} 秒")
        sections = ["，".join(header_parts) + f"\n摘要：{snapshot.summary}"]
        if snapshot.error_message:
            sections.append(f"说明：{snapshot.error_message}")
        if snapshot.output_tail:
            body = (
                f"[输出已截断，仅保留尾部]\n{snapshot.output_tail}"
                if snapshot.output_truncated
                else snapshot.output_tail
            )
            sections.append(body)
        else:
            sections.append("（暂无输出）")

        local_tainted = snapshot.content_trust == "workspace"
        return ToolResult.from_text(
            "\n".join(sections),
            is_error=False,
            metadata={
                "content_trust": snapshot.content_trust,
                "local_tainted": local_tainted,
                "task_id": snapshot.task_id,
                "status": snapshot.status,
                "exit_code": snapshot.exit_code,
                "truncated": snapshot.output_truncated,
                "elapsed_seconds": snapshot.elapsed_seconds,
            },
        )

    return Tool(
        ToolDefinition(
            name=TASK_OUTPUT_TOOL,
            description="查看当前角色的后台任务列表，或按 task_id 读取任务状态与有界尾部输出。",
            parameters=build_tool_parameters(_TaskOutputInput),
        ),
        execute,
        ToolMetadata(
            domain="core",
            risk_level="L0",
            source="builtin",
            requires_approval_always=False,
            content_trust="trusted",
            mutates_workspace=False,
            always_on=True,
            idempotency="read_only",
        ),
        input_model=_TaskOutputInput,
    )
