"""提供专职上下文隔离的同步只读调研叶工具声明与执行协议，不直接耦合运行循环或轨迹模块。"""

from dataclasses import dataclass, field
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from virtualmate.adapters.provider import ToolDefinition
from virtualmate.messages import ToolResult

from ..tool import (
    ContentTrust,
    StopSignal,
    Tool,
    ToolMetadata,
    ToolProgress,
    build_tool_parameters,
)

EXPLORE_TOOL = "explore"


class _ExploreInput(BaseModel):
    """校验 explore 工具的任务目标与可选上下文线索输入。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    task: str = Field(
        min_length=1,
        max_length=2000,
        description="需要只读调研的具体问题或目标（写清检索对象、关注维度与期望结论要点）。",
    )
    context: str | None = Field(
        default=None,
        max_length=4000,
        description="可选的精简线索（如目录名、关键词或目标 URL；无需粘贴整段对话）。",
    )


@dataclass(frozen=True)
class SubagentOutcome:
    """封装单次只读子代理执行后的精炼文本、错误标记、有效可信度与脱敏统计元数据。"""

    text: str
    is_error: bool
    effective_content_trust: ContentTrust
    taint_sources: tuple[str, ...] = ()
    local_tainted: bool = False
    result_urls: tuple[str, ...] = ()
    metadata: dict[str, JsonValue] = field(default_factory=dict)


class SubagentRunner(Protocol):
    """由 agent.subagent 注入给 explore 工具的只读子代理执行协议。"""

    async def __call__(
        self,
        *,
        task: str,
        context: str | None,
        progress: ToolProgress,
        stop: StopSignal | None,
    ) -> SubagentOutcome:
        """执行单次只读调研并返回精炼结论与动态污点元数据。"""
        ...


def explore_tool(runner: SubagentRunner) -> Tool:
    """构造同步只读探索工具 explore。"""

    async def execute(
        arguments: dict[str, JsonValue],
        report: ToolProgress,
        signal: StopSignal | None = None,
    ) -> ToolResult:
        """校验参数后委托只读子代理执行调研，并将有效可信度与脱敏来源写入结果元数据。"""
        parsed = _ExploreInput.model_validate(arguments)
        outcome = await runner(
            task=parsed.task,
            context=parsed.context,
            progress=report,
            stop=signal,
        )
        metadata: dict[str, JsonValue] = {
            **outcome.metadata,
            "content_trust": outcome.effective_content_trust,
            "taint_sources": list(outcome.taint_sources),
        }
        if outcome.local_tainted:
            metadata["local_tainted"] = True
        if outcome.result_urls:
            metadata["result_urls"] = list(outcome.result_urls)
        return ToolResult.from_text(
            outcome.text,
            is_error=outcome.is_error,
            metadata=metadata,
        )

    return Tool(
        ToolDefinition(
            name=EXPLORE_TOOL,
            description=(
                "需要跨多个目录、翻阅较多文件或较长文档/日志做整体盘点、消化长网页或跨源核对资料时优先直接调用："
                "委派内部只读子代理隔离检索噪音并返回精炼结论与依据（纯只读且不修改文件/记忆、不执行本机命令；"
                "单一已知路径文件、少量简短文件、查单个配置或查时间勿用）。"
            ),
            parameters=build_tool_parameters(_ExploreInput),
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
            idempotency="non_idempotent",
        ),
        input_model=_ExploreInput,
    )
