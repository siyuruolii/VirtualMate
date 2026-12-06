"""提供支持多 profile 与可选后台异步启动的上下文隔离子代理工具声明与执行协议。"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Annotated, Literal, Protocol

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

from ..tool import (
    INTERRUPTED,
    ContentTrust,
    StopSignal,
    Tool,
    ToolError,
    ToolMetadata,
    ToolProgress,
    build_tool_parameters,
)

SPAWN_TOOL = "spawn"
type SubagentProfile = Literal["research", "scripting", "general"]
SPAWN_SYNC_MAX_MODEL_REQUESTS = 12
SPAWN_BACKGROUND_MAX_MODEL_REQUESTS = 24
SPAWN_SYNC_MAX_TIMEOUT_SECONDS = 600.0
SPAWN_BACKGROUND_MAX_TIMEOUT_SECONDS = 1800.0

_UNSUPPORTED_BACKGROUND_MSG = (
    "当前运行环境不支持后台异步子代理，请改用同步模式（background=false）。"
)


class _SpawnInput(BaseModel):
    """校验 spawn 工具的任务目标、上下文线索、能力 profile、执行模式与超时参数。"""

    model_config = ConfigDict(extra="forbid", strict=True)

    task: str = Field(
        min_length=1,
        max_length=2000,
        description="需要委派子代理执行的具体任务目标（写清检索/处理对象、约束条件与期望产出）。",
    )
    context: str | None = Field(
        default=None,
        max_length=4000,
        description="可选的精简线索（如目录名、文件名、关键词或目标 URL；无需粘贴整段对话）。",
    )
    profile: SubagentProfile = Field(
        default="research",
        description=(
            "子代理能力配置：research（纯只读工作区/网页/记忆调研，默认）；"
            "scripting（工作区读写与同步命令，禁用网页）；"
            "general（工作区读写、同步命令与受限网页，涉及命令时需启动前审批）。"
        ),
    )
    background: bool = Field(
        default=False,
        description="是否转入后台异步运行（true 时立即返回 task_id，最长 1800 秒；默认 false 同步等待）。",
    )
    timeout: Annotated[
        FiniteFloat | None,
        Field(
            default=None,
            validate_default=True,
            gt=0,
            le=SPAWN_BACKGROUND_MAX_TIMEOUT_SECONDS,
            description="可选超时秒数（同步模式不超过 600 秒，默认不设硬超时；background=true 默认 1800 秒）。",
        ),
    ] = None

    @field_validator("timeout")
    @classmethod
    def _validate_mode_timeout(
        cls, value: FiniteFloat | None, info: ValidationInfo
    ) -> FiniteFloat | None:
        """校验同步模式 timeout <= 600 秒，后台模式省略 timeout 时默认补齐 1800 秒。"""
        raw_bg = info.data.get("background")
        if raw_bg is None:
            return value
        is_background = bool(raw_bg)
        if not is_background:
            if value is not None and value > SPAWN_SYNC_MAX_TIMEOUT_SECONDS:
                raise ValueError(
                    "同步模式子代理 timeout 不能超过 600 秒；耗时任务请显式设置 background=true。"
                )
            return value
        return SPAWN_BACKGROUND_MAX_TIMEOUT_SECONDS if value is None else value


@dataclass(frozen=True)
class SubagentOutcome:
    """封装单次子代理执行后的精炼文本、错误/超时标记、有效可信度与脱敏统计元数据。"""

    text: str
    is_error: bool
    effective_content_trust: ContentTrust
    taint_sources: tuple[str, ...] = ()
    local_tainted: bool = False
    result_urls: tuple[str, ...] = ()
    timed_out: bool = False
    metadata: dict[str, JsonValue] = field(default_factory=dict)


class SubagentRunner(Protocol):
    """由 agent.subagent 注入给 spawn 工具的同步子代理执行协议。"""

    async def __call__(
        self,
        *,
        task: str,
        context: str | None,
        profile: SubagentProfile,
        timeout_seconds: float | None,
        progress: ToolProgress,
        stop: StopSignal | None,
    ) -> SubagentOutcome:
        """按指定 profile 与可选超时执行单次同步子代理并返回精炼结论与动态污点元数据。"""
        ...


class BackgroundSubagentLauncher(Protocol):
    """由上层运行时按需注入给 spawn 工具的后台异步子代理启动协议。"""

    async def __call__(
        self,
        *,
        task: str,
        context: str | None,
        profile: SubagentProfile,
        timeout_seconds: float,
    ) -> ToolResult:
        """派生受托管的后台异步子代理任务并立即返回包含 task_id 的结果。"""
        ...


def spawn_tool(
    runner: SubagentRunner,
    *,
    check_availability: Callable[[Mapping[str, JsonValue]], str | None] | None = None,
    launch_background: BackgroundSubagentLauncher | None = None,
) -> Tool:
    """构造支持多 profile 能力隔离与可选后台异步启动的通用子代理工具 spawn。"""

    def _combined_check_availability(
        arguments: Mapping[str, JsonValue],
    ) -> str | None:
        """在审批前校验运行环境能力开关与后台异步支持状态。"""
        if check_availability is not None:
            err = check_availability(arguments)
            if err is not None:
                return err
        if arguments.get("background") is True and launch_background is None:
            return _UNSUPPORTED_BACKGROUND_MSG
        return None

    async def execute(
        arguments: dict[str, JsonValue],
        report: ToolProgress,
        signal: StopSignal | None = None,
    ) -> ToolResult:
        """校验参数后委托同步或后台子代理执行，并将有效可信度与污点来源写入结果元数据。"""
        parsed = _SpawnInput.model_validate(arguments)
        if parsed.background:
            if signal is not None and signal.is_set():
                raise ToolError(INTERRUPTED)
            if launch_background is None:
                raise ToolError(_UNSUPPORTED_BACKGROUND_MSG)
            timeout_seconds = float(
                parsed.timeout
                if parsed.timeout is not None
                else SPAWN_BACKGROUND_MAX_TIMEOUT_SECONDS
            )
            return await launch_background(
                task=parsed.task,
                context=parsed.context,
                profile=parsed.profile,
                timeout_seconds=timeout_seconds,
            )

        outcome = await runner(
            task=parsed.task,
            context=parsed.context,
            profile=parsed.profile,
            timeout_seconds=(
                float(parsed.timeout) if parsed.timeout is not None else None
            ),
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
        if outcome.timed_out:
            metadata["timed_out"] = True
        return ToolResult.from_text(
            outcome.text,
            is_error=outcome.is_error,
            metadata=metadata,
        )

    return Tool(
        ToolDefinition(
            name=SPAWN_TOOL,
            description=(
                "需要跨多个目录盘点大量文件/日志、消化长网页或把隔离上下文中的脚本批处理/文件编辑/复合子任务委派给子代理时调用："
                "支持 profile='research'（默认纯只读调研）、'scripting'（工作区读写与同步命令，无联网）与"
                "'general'（读写、同步命令与受限网页；涉及本机命令时需先一次性审批）；"
                "单一已知路径文件、少量简短文件、查单个配置或查时间勿用。"
            ),
            parameters=build_tool_parameters(_SpawnInput),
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
        input_model=_SpawnInput,
        check_availability=_combined_check_availability,
    )
